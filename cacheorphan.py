#!/usr/bin/env python3
"""cacheorphan: find GitHub Actions cache saves that no later run can restore.

GitHub Actions caches are ref scoped. A cache saved by a pull_request run lives
on refs/pull/N/merge and only reruns of that PR can restore it. A cache saved on
a feature branch is invisible to sibling branches and to the default branch.
Those orphans still count against the repo quota and can evict the default
branch cache every PR actually reads.

Commands:
  scan   static check of workflow files (offline, read-only)
  audit  check a `gh api /repos/O/R/actions/caches` export (offline, read-only)

Python standard library only. Output is deterministic and sorted.
"""

import argparse
import json
import os
import re
import sys

__version__ = "0.1.0"

# ---------------------------------------------------------------------------
# YAML subset parser
#
# Supported: block maps and sequences (including a sequence at the same indent
# as its parent key), "- key: value" items, nested "- - x", plain / single /
# double quoted scalars, flow [a, b] and {a: b} (multi-line too), block scalars
# (| and >), comments, anchors/tags (ignored), "<<" merge of a plain alias map
# is NOT resolved. Scalars stay strings; only empty / ~ / null become None.
# Line numbers are kept on Map.lines and Seq.lines (1 based).
# ---------------------------------------------------------------------------


class YamlError(Exception):
    pass


class Map(dict):
    def __init__(self):
        dict.__init__(self)
        self.lines = {}


class Seq(list):
    def __init__(self):
        list.__init__(self)
        self.lines = []


def strip_comment(s):
    """Cut a trailing ' # comment', respecting quotes."""
    quote = None
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if quote:
            if quote == '"' and ch == "\\":
                i += 2
                continue
            if ch == quote:
                if quote == "'" and i + 1 < n and s[i + 1] == "'":
                    i += 2
                    continue
                quote = None
        else:
            if ch in "'\"" and (i == 0 or s[i - 1] in " \t[{,("):
                quote = ch
            elif ch == "#" and (i == 0 or s[i - 1] in " \t"):
                return s[:i].rstrip()
        i += 1
    return s.rstrip()


_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", '"': '"', "\\": "\\", "/": "/", "0": "\0", " ": " "}


def unquote(s):
    """Decode a fully quoted scalar; return s unchanged if it is not one."""
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        inner = s[1:-1]
        return re.sub(r"\\(.)", lambda m: _ESCAPES.get(m.group(1), m.group(1)), inner)
    if len(s) >= 2 and s[0] == "'" and s[-1] == "'":
        return s[1:-1].replace("''", "'")
    return s


_PROPS = re.compile(r"^(?:&[^\s]+|![^\s]*)\s*")


def strip_props(s):
    while True:
        m = _PROPS.match(s)
        if not m:
            return s
        s = s[m.end():]


def parse_scalar(s):
    s = strip_props(s.strip())
    if s[:1] in ("'", '"'):
        return unquote(s)
    if s in ("", "~", "null", "Null", "NULL"):
        return None
    return s


def split_key(c):
    """Split 'key: rest' into (key, rest), or None if c is not a map entry."""
    if not c or c[0] in "[{":
        return None
    if c[0] in "'\"":
        q = c[0]
        i = 1
        while i < len(c):
            if c[i] == "\\" and q == '"':
                i += 2
                continue
            if c[i] == q:
                if q == "'" and c[i + 1:i + 2] == "'":
                    i += 2
                    continue
                break
            i += 1
        else:
            return None
        rest = c[i + 1:]
        if rest.startswith(":") and (len(rest) == 1 or rest[1] in " \t"):
            return unquote(c[:i + 1]), rest[1:].strip()
        return None
    m = re.search(r":(?:\s|$)", c)
    if not m:
        return None
    key = c[:m.start()].strip()
    if not key:
        return None
    return key, c[m.end():].strip()


def flow_balance(text):
    """Net open-bracket depth of a flow collection, ignoring quotes and ${{ }}."""
    depth = 0
    quote = None
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if quote:
            if quote == '"' and ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = None
        elif text.startswith("${{", i):
            end = text.find("}}", i)
            i = n if end < 0 else end + 2
            continue
        elif ch in "'\"":
            quote = ch
        elif ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
        i += 1
    return depth


class Flow(object):
    def __init__(self, text):
        self.s = text
        self.i = 0

    def ws(self):
        while self.i < len(self.s) and self.s[self.i] in " \t\r\n":
            self.i += 1

    def peek(self):
        return self.s[self.i] if self.i < len(self.s) else ""

    def value(self, in_key=False):
        self.ws()
        c = self.peek()
        if c == "":
            raise YamlError("unexpected end of flow collection")
        if c == "[":
            return self.seq()
        if c == "{":
            return self.map()
        if c in "'\"":
            return self.quoted()
        return self.plain(in_key)

    def quoted(self):
        q = self.s[self.i]
        j = self.i + 1
        while j < len(self.s):
            if self.s[j] == "\\" and q == '"':
                j += 2
                continue
            if self.s[j] == q:
                if q == "'" and self.s[j + 1:j + 2] == "'":
                    j += 2
                    continue
                break
            j += 1
        else:
            raise YamlError("unterminated quoted string in flow collection")
        text = self.s[self.i:j + 1]
        self.i = j + 1
        return unquote(text)

    def plain(self, in_key):
        start = self.i
        s = self.s
        while self.i < len(s):
            if s.startswith("${{", self.i):
                end = s.find("}}", self.i)
                self.i = len(s) if end < 0 else end + 2
                continue
            ch = s[self.i]
            if ch in ",]}":
                break
            if in_key and ch == ":" and (self.i + 1 >= len(s) or s[self.i + 1] in " \t,]}"):
                break
            self.i += 1
        return parse_scalar(s[start:self.i])

    def seq(self):
        self.i += 1
        out = Seq()
        while True:
            self.ws()
            c = self.peek()
            if c == "":
                raise YamlError("unterminated flow sequence")
            if c == "]":
                self.i += 1
                return out
            out.append(self.value())
            out.lines.append(0)
            self.ws()
            if self.peek() == ",":
                self.i += 1

    def map(self):
        self.i += 1
        out = Map()
        while True:
            self.ws()
            c = self.peek()
            if c == "":
                raise YamlError("unterminated flow mapping")
            if c == "}":
                self.i += 1
                return out
            key = self.value(in_key=True)
            self.ws()
            val = None
            if self.peek() == ":":
                self.i += 1
                self.ws()
                if self.peek() not in (",", "}"):
                    val = self.value()
            out[str(key)] = val
            out.lines[str(key)] = 0
            self.ws()
            if self.peek() == ",":
                self.i += 1


class Parser(object):
    def __init__(self, text):
        raw = []
        seen = False
        for line in text.splitlines():
            if line.startswith("---"):
                if seen:
                    break
                raw.append("")
                continue
            if line.startswith("..."):
                break
            if line.startswith("%") and not seen:
                raw.append("")
                continue
            line = re.sub(r"^\t+", lambda m: "  " * len(m.group()), line)
            if line.strip() and not line.strip().startswith("#"):
                seen = True
            raw.append(line)
        self.raw = raw
        self.i = 0

    def next_content(self):
        j = self.i
        while j < len(self.raw):
            t = self.raw[j].strip()
            if t and not t.startswith("#"):
                return j
            j += 1
        return None

    def line(self, j):
        raw = self.raw[j]
        ind = len(raw) - len(raw.lstrip(" "))
        return ind, strip_comment(raw[ind:]).strip()

    def parse_document(self):
        j = self.next_content()
        if j is None:
            return Map()
        ind, _ = self.line(j)
        return self.parse_block(ind)

    def parse_block(self, ind):
        j = self.next_content()
        _, c = self.line(j)
        if c == "-" or c.startswith("- "):
            return self.parse_seq(ind)
        if split_key(c) is None:
            return self.parse_value(c, ind - 1, False, j)
        return self.parse_map(ind)

    def parse_map(self, ind):
        m = Map()
        while True:
            j = self.next_content()
            if j is None:
                break
            lind, c = self.line(j)
            if lind < ind:
                break
            if lind > ind:
                raise YamlError("line %d: unexpected indentation" % (j + 1))
            if c == "-" or c.startswith("- "):
                break
            kv = split_key(c)
            if kv is None:
                raise YamlError("line %d: expected 'key: value'" % (j + 1))
            key, rest = kv
            self.i = j + 1
            value = self.parse_value(rest, ind, True, j)
            if key == "<<":
                if isinstance(value, Map):
                    for k, v in value.items():
                        if k not in m:
                            m[k] = v
                            m.lines[k] = j + 1
                continue
            m[key] = value
            m.lines[key] = j + 1
        return m

    def parse_seq(self, ind):
        s = Seq()
        while True:
            j = self.next_content()
            if j is None:
                break
            lind, c = self.line(j)
            if lind != ind or not (c == "-" or c.startswith("- ")):
                if lind > ind:
                    raise YamlError("line %d: unexpected indentation" % (j + 1))
                break
            after = c[1:]
            rest = after.lstrip()
            col = ind + 1 + (len(after) - len(rest))
            s.lines.append(j + 1)
            if rest and (rest.startswith("- ") or rest == "-" or
                         (split_key(rest) is not None and strip_props(rest) == rest)):
                self.raw[j] = " " * col + rest
                self.i = j
                s.append(self.parse_block(col))
                continue
            self.i = j + 1
            s.append(self.parse_value(rest, ind, False, j))
        return s

    def parse_value(self, rest, pind, in_map, j):
        rest = strip_props(rest.strip())
        if rest == "":
            k = self.next_content()
            if k is None:
                return None
            nind, nc = self.line(k)
            if nind > pind:
                return self.parse_block(nind)
            if in_map and nind == pind and (nc == "-" or nc.startswith("- ")):
                return self.parse_seq(pind)
            return None
        if re.match(r"^[|>][0-9+-]*$", rest):
            return self.block_scalar(rest, pind)
        if rest[0] in "[{":
            text = rest
            while flow_balance(text) > 0:
                k = self.next_content()
                if k is None:
                    raise YamlError("line %d: unterminated flow collection" % (j + 1))
                _, nc = self.line(k)
                text += " " + nc
                self.i = k + 1
            return Flow(text).value()
        if rest[0] in "'\"":
            text = rest
            while not self.quote_closed(text):
                k = self.next_content()
                if k is None:
                    raise YamlError("line %d: unterminated quoted string" % (j + 1))
                _, nc = self.line(k)
                text += " " + nc
                self.i = k + 1
            return unquote(text)
        text = rest
        while True:
            k = self.next_content()
            if k is None:
                break
            nind, nc = self.line(k)
            if nind <= pind:
                break
            text += " " + nc
            self.i = k + 1
        return parse_scalar(text)

    @staticmethod
    def quote_closed(text):
        q = text[0]
        i = 1
        while i < len(text):
            if text[i] == "\\" and q == '"':
                i += 2
                continue
            if text[i] == q:
                if q == "'" and text[i + 1:i + 2] == "'":
                    i += 2
                    continue
                return True
            i += 1
        return False

    def block_scalar(self, header, pind):
        lines = []
        bind = None
        j = self.i
        while j < len(self.raw):
            raw = self.raw[j]
            if raw.strip() == "":
                lines.append("")
                j += 1
                continue
            ind = len(raw) - len(raw.lstrip(" "))
            if bind is None:
                if ind <= pind:
                    break
                bind = ind
            if ind < bind:
                break
            lines.append(raw[bind:])
            j += 1
        while lines and lines[-1] == "":
            lines.pop()
            j -= 1
        self.i = j
        text = "\n".join(lines) if header[0] == "|" else " ".join(lines)
        if lines and "-" not in header:
            text += "\n"
        return text


def parse_yaml(text):
    try:
        return Parser(text).parse_document()
    except YamlError:
        raise
    except (IndexError, ValueError) as exc:
        raise YamlError("malformed yaml (%s)" % exc)


# ---------------------------------------------------------------------------
# Expression helpers
# ---------------------------------------------------------------------------

def sval(v):
    if v is None:
        return ""
    if isinstance(v, (Map, Seq)):
        return ""
    return str(v)


def strip_expr(s):
    s = s.strip()
    m = re.match(r"^\$\{\{(.*)\}\}$", s, re.S)
    if m and "${{" not in m.group(1):
        return m.group(1).strip()
    return s


def split_top(e, op):
    """Split on op (|| or &&) at bracket depth 0, outside quotes."""
    parts = []
    depth = 0
    quote = None
    start = 0
    i = 0
    n = len(e)
    while i < n:
        ch = e[i]
        if quote:
            if ch == quote:
                quote = None
        elif ch in "'\"":
            quote = ch
        elif ch in "([":
            depth += 1
        elif ch in ")]":
            depth -= 1
        elif depth == 0 and e.startswith(op, i):
            parts.append(e[start:i])
            i += len(op)
            start = i
            continue
        i += 1
    parts.append(e[start:])
    return parts


def wrapped_in_parens(e):
    if not (e.startswith("(") and e.endswith(")")):
        return False
    depth = 0
    quote = None
    for i, ch in enumerate(e):
        if quote:
            if ch == quote:
                quote = None
        elif ch in "'\"":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0 and i != len(e) - 1:
                return False
    return True


def atom_gated(e, default):
    d = re.escape(default)
    ref = r"""['"]refs/heads/%s['"]""" % d
    nm = r"""['"]%s['"]""" % d
    dbr = r"github\.event\.repository\.default_branch"
    pats = [
        r"github\.ref\s*==\s*" + ref,
        ref + r"\s*==\s*github\.ref\b",
        r"github\.ref_name\s*==\s*" + nm,
        nm + r"\s*==\s*github\.ref_name\b",
        r"github\.ref_name\s*==\s*" + dbr,
        dbr + r"\s*==\s*github\.ref_name\b",
        r"github\.ref\s*==\s*format\(\s*['\"]refs/heads/\{0\}['\"]\s*,\s*" + dbr + r"\s*\)",
        r"github\.event_name\s*==\s*['\"]schedule['\"]",
        r"['\"]schedule['\"]\s*==\s*github\.event_name\b",
    ]
    return any(re.search(p, e) for p in pats)


def expr_gated(e, default):
    """True when expression e only lets the step run on the default branch."""
    e = strip_expr(e)
    alts = split_top(e, "||")
    if len(alts) > 1:
        return all(expr_gated(a, default) for a in alts)
    parts = split_top(e, "&&")
    if len(parts) > 1:
        return any(expr_gated(p, default) for p in parts)
    e = e.strip()
    if wrapped_in_parens(e):
        return expr_gated(e[1:-1], default)
    if e.startswith("!"):
        return False
    return atom_gated(e, default)


# ---------------------------------------------------------------------------
# Trigger analysis
# ---------------------------------------------------------------------------

def branch_pattern_regex(p):
    out = []
    i = 0
    while i < len(p):
        if p.startswith("**", i):
            out.append(".*")
            i += 2
            continue
        ch = p[i]
        if ch == "*":
            out.append("[^/]*")
        elif ch in "?+":
            out.append(ch)
        elif ch == "[":
            end = p.find("]", i)
            if end < 0:
                out.append(re.escape(ch))
            else:
                out.append(p[i:end + 1])
                i = end
        else:
            out.append(re.escape(ch))
        i += 1
    return "".join(out)


def pattern_matches(p, name):
    try:
        return re.fullmatch(branch_pattern_regex(p), name) is not None
    except re.error:
        return p == name


def as_list(v):
    if v is None:
        return []
    if isinstance(v, Seq):
        return [sval(x) for x in v if sval(x)]
    t = sval(v)
    return [t] if t else []


def push_reach(cfg, default):
    """Return (reaches_default, reaches_other_branches) for a push trigger."""
    if not isinstance(cfg, Map):
        return True, True
    has_b = "branches" in cfg
    has_bi = "branches-ignore" in cfg
    has_t = "tags" in cfg or "tags-ignore" in cfg
    if has_t and not has_b and not has_bi:
        return False, False
    if has_b:
        pats = as_list(cfg.get("branches"))
        result = False
        for p in pats:
            neg = p.startswith("!")
            core = p[1:] if neg else p
            if pattern_matches(core, default):
                result = not neg
        other = any(not p.startswith("!") and p != default for p in pats)
        return result, other
    if has_bi:
        pats = as_list(cfg.get("branches-ignore"))
        return not any(pattern_matches(p, default) for p in pats), True
    return True, True


def parse_triggers(on, default):
    t = {"events": [], "push_default": False, "push_other": False}
    if on is None:
        return t
    events = []
    cfgs = {}
    if isinstance(on, Map):
        events = list(on.keys())
        cfgs = on
    elif isinstance(on, Seq):
        events = [sval(x) for x in on if sval(x)]
    else:
        events = [sval(on)] if sval(on) else []
    t["events"] = sorted(set(events))
    if "push" in events:
        t["push_default"], t["push_other"] = push_reach(cfgs.get("push"), default)
    return t


# ---------------------------------------------------------------------------
# Cache-saving step detection
# ---------------------------------------------------------------------------

SETUP_CACHE = ("actions/setup-node", "actions/setup-python", "actions/setup-java",
               "actions/setup-ruby", "ruby/setup-ruby")

SEVERITY = {
    "ORPHAN-PR-SAVE": "high",
    "ORPHAN-BRANCH-SAVE": "medium",
    "NO-DEFAULT-WARM": "high",
    "VOLATILE-KEY": "high",
    "BRANCH-IN-KEY": "medium",
    "STATIC-KEY": "medium",
    "NO-RESTORE-KEYS": "low",
    "COMPOSITE-UNKNOWN": "low",
}


def action_name(uses):
    u = uses.strip().strip("'\"")
    if u.startswith("./") or u.startswith("docker://") or not u:
        return ""
    return u.split("@", 1)[0].lower()


def lower_with(w):
    out = {}
    if isinstance(w, Map):
        for k, v in w.items():
            out[str(k).lower()] = v
    return out


def is_off(v):
    return sval(v).strip().lower() in ("", "false", "none", "null", "no", "0")


def is_true(v):
    return sval(v).strip().lower() in ("true", "yes", "1")


def saving_info(step, default):
    """Return None if the step does not save a cache, else a dict:
    {"name", "key", "kind", "save_if_gated"}."""
    uses = sval(step.get("uses"))
    name = action_name(uses)
    if not name:
        return None
    w = lower_with(step.get("with"))
    if name == "actions/cache":
        if is_true(w.get("lookup-only")):
            return None
        return {"name": name, "key": sval(w.get("key")), "kind": "cache", "save_if_gated": False,
                "restore_keys": sval(w.get("restore-keys"))}
    if name == "actions/cache/save":
        return {"name": name, "key": sval(w.get("key")), "kind": "cache", "save_if_gated": False,
                "restore_keys": ""}
    if name == "actions/setup-go":
        if "cache" in w and is_off(w["cache"]):
            return None
        return {"name": name, "key": "", "kind": "setup", "save_if_gated": False, "restore_keys": ""}
    if name in SETUP_CACHE:
        on = "cache" in w and not is_off(w["cache"])
        if name.endswith("setup-ruby") and is_true(w.get("bundler-cache")):
            on = True
        if not on:
            return None
        return {"name": name, "key": "", "kind": "setup", "save_if_gated": False, "restore_keys": ""}
    if name == "swatinem/rust-cache":
        gated = False
        if "save-if" in w:
            expr = strip_expr(sval(w["save-if"])).strip().lower()
            if expr in ("false", "'false'"):
                return None
            gated = expr_gated(sval(w["save-if"]), default)
        key = sval(w.get("key")) or sval(w.get("shared-key"))
        return {"name": name, "key": key, "kind": "rust", "save_if_gated": gated, "restore_keys": ""}
    return None


# ---------------------------------------------------------------------------
# Findings
# ---------------------------------------------------------------------------

VOLATILE_RE = re.compile(r"github\.(sha|run_id|run_number|run_attempt)\b")
BRANCH_RE = re.compile(r"github\.(ref_name|ref|head_ref|base_ref)\b")


def make_finding(path, line, rule, job, step_no, uses, message):
    return {
        "path": path,
        "line": line,
        "rule": rule,
        "severity": SEVERITY[rule],
        "job": job,
        "step": step_no,
        "uses": uses,
        "message": message,
    }


def key_findings(path, line, job, step_no, uses, info):
    out = []
    key = info["key"]
    if not key:
        return out
    vol = sorted(set("github." + m.group(1) for m in VOLATILE_RE.finditer(key)))
    if vol:
        out.append(make_finding(path, line, "VOLATILE-KEY", job, step_no, uses,
                                "key contains %s; a new entry is saved on every run" % ", ".join(vol)))
    br = sorted(set("github." + m.group(1) for m in BRANCH_RE.finditer(key)))
    if br:
        out.append(make_finding(path, line, "BRANCH-IN-KEY", job, step_no, uses,
                                "key contains %s; every ref saves its own copy" % ", ".join(br)))
    if info["name"] in ("actions/cache", "actions/cache/save") and "${{" not in key:
        out.append(make_finding(path, line, "STATIC-KEY", job, step_no, uses,
                                "key has no expression; the entry is immutable and can never be updated"))
    if (info["name"] == "actions/cache" and "hashfiles(" in key.lower()
            and not info["restore_keys"].strip()):
        out.append(make_finding(path, line, "NO-RESTORE-KEYS", job, step_no, uses,
                                "key uses hashFiles but there is no restore-keys; any change to the "
                                "hashed files is a full miss"))
    return out


def mode_blocks_save(v):
    return sval(v).strip().lower() in ("read", "none")


def analyze_steps(path, steps, job_id, job_gated, triggers, composite, default, saving_log):
    findings = []
    if not isinstance(steps, Seq):
        return findings
    for idx, step in enumerate(steps):
        if not isinstance(step, Map):
            continue
        info = saving_info(step, default)
        if info is None:
            continue
        line = steps.lines[idx] if idx < len(steps.lines) else 0
        step_no = idx + 1
        uses = sval(step.get("uses"))
        gated = (job_gated or info["save_if_gated"] or
                 ("if" in step and expr_gated(sval(step.get("if")), default)))
        saving_log.append((path, line, job_id, step_no))
        findings.extend(key_findings(path, line, job_id, step_no, uses, info))
        if gated:
            continue
        if composite:
            findings.append(make_finding(
                path, line, "COMPOSITE-UNKNOWN", job_id, step_no, uses,
                "saving step in a composite action with no default-branch gate; the caller's ref "
                "decides the scope"))
            continue
        events = triggers["events"]
        if "pull_request" in events:
            findings.append(make_finding(
                path, line, "ORPHAN-PR-SAVE", job_id, step_no, uses,
                "saves on pull_request; the entry lands on refs/pull/N/merge and only reruns of "
                "that PR can restore it"))
        if triggers["push_other"]:
            findings.append(make_finding(
                path, line, "ORPHAN-BRANCH-SAVE", job_id, step_no, uses,
                "saves on push to non-default branches; sibling branches and %s cannot restore it"
                % default))
    return findings


def analyze_workflow(path, doc, default):
    findings = []
    saving = []
    on = doc.get("on")
    on_line = doc.lines.get("on", 1)
    triggers = parse_triggers(on, default)
    wf_blocked = mode_blocks_save(doc.get("cache-mode"))
    jobs = doc.get("jobs")
    if isinstance(jobs, Map) and not wf_blocked:
        for job_id in sorted(jobs):
            job = jobs[job_id]
            if not isinstance(job, Map):
                continue
            if mode_blocks_save(job.get("cache-mode")):
                continue
            job_gated = "if" in job and expr_gated(sval(job.get("if")), default)
            findings.extend(analyze_steps(path, job.get("steps"), str(job_id), job_gated,
                                          triggers, False, default, saving))
    events = triggers["events"]
    if saving and events and "workflow_call" not in events:
        warm = triggers["push_default"] or "schedule" in events or "workflow_dispatch" in events
        if not warm:
            findings.append(make_finding(
                path, on_line, "NO-DEFAULT-WARM", "", 0, "",
                "workflow saves cache but no trigger can run it on %s (no push including it, "
                "no schedule, no workflow_dispatch); the shared cache is never warmed by it" % default))
    return findings, len(saving)


def analyze_composite(path, doc, default):
    runs = doc.get("runs")
    saving = []
    findings = []
    if isinstance(runs, Map) and sval(runs.get("using")).strip().lower() == "composite":
        findings = analyze_steps(path, runs.get("steps"), "", False,
                                 {"events": [], "push_default": False, "push_other": False},
                                 True, default, saving)
    return findings, len(saving)


# ---------------------------------------------------------------------------
# scan command
# ---------------------------------------------------------------------------

def yaml_files(directory):
    try:
        names = sorted(os.listdir(directory))
    except OSError:
        return []
    return [os.path.join(directory, n) for n in names
            if n.lower().endswith((".yml", ".yaml")) and os.path.isfile(os.path.join(directory, n))]


def discover(path):
    """Return a sorted list of (relpath, fullpath)."""
    found = []
    if os.path.isfile(path):
        return [(os.path.basename(path), path)]
    wf_dir = os.path.join(path, ".github", "workflows")
    act_root = os.path.join(path, ".github", "actions")
    if not os.path.isdir(wf_dir) and os.path.basename(os.path.normpath(path)) == ".github":
        wf_dir = os.path.join(path, "workflows")
        act_root = os.path.join(path, "actions")
    if os.path.isdir(wf_dir):
        files = yaml_files(wf_dir)
    elif os.path.isdir(os.path.join(path, ".github")):
        files = []
    else:
        files = yaml_files(path)
    for f in files:
        found.append(f)
    if os.path.isdir(act_root):
        for name in sorted(os.listdir(act_root)):
            sub = os.path.join(act_root, name)
            for fn in ("action.yml", "action.yaml"):
                cand = os.path.join(sub, fn)
                if os.path.isfile(cand):
                    found.append(cand)
    out = []
    for f in found:
        rel = os.path.relpath(f, path).replace(os.sep, "/")
        out.append((rel, f))
    return sorted(out)


def finding_sort_key(f):
    return (f["path"], f["line"], f["rule"], f["job"], f["step"])


def run_scan(path, default):
    files = discover(path)
    findings = []
    skipped = []
    n_wf = 0
    n_comp = 0
    n_saving = 0
    for rel, full in files:
        try:
            with open(full, "r", encoding="utf-8", errors="replace") as fh:
                doc = parse_yaml(fh.read())
        except (OSError, YamlError) as exc:
            skipped.append({"path": rel, "reason": str(exc)})
            continue
        if not isinstance(doc, Map):
            skipped.append({"path": rel, "reason": "top level is not a mapping"})
            continue
        if "jobs" in doc:
            f, n = analyze_workflow(rel, doc, default)
            n_wf += 1
        elif "runs" in doc:
            f, n = analyze_composite(rel, doc, default)
            n_comp += 1
        else:
            skipped.append({"path": rel, "reason": "no jobs or runs key"})
            continue
        findings.extend(f)
        n_saving += n
    findings.sort(key=finding_sort_key)
    skipped.sort(key=lambda s: s["path"])
    counts = {"high": 0, "medium": 0, "low": 0}
    for f in findings:
        counts[f["severity"]] += 1
    if counts["high"]:
        verdict = "BLOCK"
    elif counts["medium"] or counts["low"]:
        verdict = "WARN"
    else:
        verdict = "OK"
    return {
        "default_branch": default,
        "verdict": verdict,
        "counts": counts,
        "workflows": n_wf,
        "composite_actions": n_comp,
        "saving_steps": n_saving,
        "findings": findings,
        "skipped": skipped,
    }


def scan_text(result, quiet):
    c = result["counts"]
    summary = "verdict: %s (%d high, %d medium, %d low)" % (
        result["verdict"], c["high"], c["medium"], c["low"])
    if quiet:
        return summary
    lines = [
        "cacheorphan scan",
        "default branch: %s" % result["default_branch"],
        "workflows: %d, composite actions: %d, cache saving steps: %d" % (
            result["workflows"], result["composite_actions"], result["saving_steps"]),
    ]
    current = None
    for f in result["findings"]:
        if f["path"] != current:
            current = f["path"]
            lines.append("")
            lines.append(current)
        where = []
        if f["job"]:
            where.append("job %s" % f["job"])
        if f["step"]:
            where.append("step %d" % f["step"])
        if f["uses"]:
            where.append("(%s)" % f["uses"])
        lines.append("  line %d  %-6s %s  %s" % (f["line"], f["severity"], f["rule"], " ".join(where)))
        lines.append("      %s" % f["message"])
    for s in result["skipped"]:
        lines.append("")
        lines.append("skipped %s: %s" % (s["path"], s["reason"]))
    lines.append("")
    lines.append(summary)
    return "\n".join(lines)


def cmd_scan(args):
    if not os.path.exists(args.path):
        sys.stderr.write("cacheorphan: path not found: %s\n" % args.path)
        return 2
    result = run_scan(args.path, args.default_branch)
    if result["workflows"] + result["composite_actions"] == 0:
        sys.stderr.write("cacheorphan: no workflow files found under %s\n" % args.path)
        return 2
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(scan_text(result, args.quiet))
    if result["verdict"] == "BLOCK":
        return 1
    if result["verdict"] == "WARN" and args.strict:
        return 1
    return 0


# ---------------------------------------------------------------------------
# audit command
# ---------------------------------------------------------------------------

CLASSES = ("default", "pull_merge", "other_branch", "tag", "unknown")
CLASS_LABEL = {
    "default": "default branch",
    "pull_merge": "pull merge",
    "other_branch": "other branch",
    "tag": "tag",
    "unknown": "unknown ref",
}


def classify_ref(ref, default):
    if ref == "refs/heads/" + default:
        return "default"
    if ref.startswith("refs/pull/"):
        return "pull_merge"
    if ref.startswith("refs/heads/"):
        return "other_branch"
    if ref.startswith("refs/tags/"):
        return "tag"
    return "unknown"


def human(n):
    if n < 1024:
        return "%d B" % n
    size = float(n)
    for unit in ("KiB", "MiB", "GiB", "TiB"):
        size /= 1024.0
        if size < 1024.0 or unit == "TiB":
            return "%.2f %s" % (size, unit)


def load_entries(path):
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        data = json.load(fh)
    if isinstance(data, dict):
        data = data.get("actions_caches")
    if not isinstance(data, list):
        raise ValueError("expected a list or an object with an actions_caches list")
    entries = []
    ignored = 0
    for e in data:
        if not isinstance(e, dict):
            ignored += 1
            continue
        try:
            size = int(e.get("size_in_bytes") or 0)
        except (TypeError, ValueError):
            size = 0
        entries.append({
            "key": str(e.get("key") if e.get("key") is not None else ""),
            "ref": str(e.get("ref") if e.get("ref") is not None else ""),
            "size": max(size, 0),
            "last_accessed_at": str(e.get("last_accessed_at") or ""),
        })
    return entries, ignored


def run_audit(entries, default, quota_bytes):
    classes = {c: {"count": 0, "bytes": 0} for c in CLASSES}
    for e in entries:
        cl = classify_ref(e["ref"], default)
        e["class"] = cl
        classes[cl]["count"] += 1
        classes[cl]["bytes"] += e["size"]
    total = sum(c["bytes"] for c in classes.values())
    orphan = classes["pull_merge"]["bytes"] + classes["other_branch"]["bytes"]
    groups = {}
    for e in entries:
        groups.setdefault(e["key"], []).append(e)
    dups = []
    for key in sorted(groups):
        g = sorted(groups[key], key=lambda e: (e["ref"], e["size"], e["last_accessed_at"]))
        if len(set(e["ref"] for e in g)) < 2:
            continue
        keep = next((e for e in g if e["class"] == "default"), g[0])
        wasted = sum(e["size"] for e in g) - keep["size"]
        dups.append({
            "key": key,
            "copies": len(g),
            "wasted_bytes": wasted,
            "kept_ref": keep["ref"],
            "entries": [{"ref": e["ref"], "size_in_bytes": e["size"],
                         "last_accessed_at": e["last_accessed_at"]} for e in g],
        })
    dups.sort(key=lambda d: (-d["wasted_bytes"], d["key"]))
    flags = []
    if total > quota_bytes:
        flags.append("OVER-QUOTA")
    if orphan * 2 > quota_bytes:
        flags.append("ORPHAN-HEAVY")
    return {
        "default_branch": default,
        "entries": len(entries),
        "quota_bytes": quota_bytes,
        "total_bytes": total,
        "total_percent_of_quota": round(total * 100.0 / quota_bytes, 1),
        "orphan_bytes": orphan,
        "orphan_percent_of_quota": round(orphan * 100.0 / quota_bytes, 1),
        "classes": classes,
        "duplicates": dups,
        "duplicate_wasted_bytes": sum(d["wasted_bytes"] for d in dups),
        "flags": flags,
        "status": ", ".join(flags) if flags else "OK",
    }


def audit_text(r, ignored):
    lines = [
        "cacheorphan audit",
        "default branch: %s" % r["default_branch"],
        "entries: %d" % r["entries"],
        "quota: %s (%d bytes)" % (human(r["quota_bytes"]), r["quota_bytes"]),
        "total: %s (%d bytes), %.1f%% of quota" % (
            human(r["total_bytes"]), r["total_bytes"], r["total_percent_of_quota"]),
        "orphan (pull merge + other branch): %s (%d bytes), %.1f%% of quota" % (
            human(r["orphan_bytes"]), r["orphan_bytes"], r["orphan_percent_of_quota"]),
        "",
        "%-16s %6s  %-12s %s" % ("class", "count", "size", "bytes"),
    ]
    for c in CLASSES:
        v = r["classes"][c]
        lines.append("%-16s %6d  %-12s %d" % (CLASS_LABEL[c], v["count"], human(v["bytes"]), v["bytes"]))
    lines.append("")
    lines.append("duplicate keys under multiple refs: %d, wasted %s (%d bytes)" % (
        len(r["duplicates"]), human(r["duplicate_wasted_bytes"]), r["duplicate_wasted_bytes"]))
    for d in r["duplicates"]:
        lines.append("  %s" % d["key"])
        lines.append("    copies: %d, wasted: %s (%d bytes), kept: %s" % (
            d["copies"], human(d["wasted_bytes"]), d["wasted_bytes"], d["kept_ref"]))
        for e in d["entries"]:
            lines.append("    %s  %s  %s" % (e["ref"], human(e["size_in_bytes"]), e["last_accessed_at"]))
    if ignored:
        lines.append("")
        lines.append("ignored %d non-object entries" % ignored)
    lines.append("")
    lines.append("status: %s" % r["status"])
    return "\n".join(lines)


def cmd_audit(args):
    if args.quota_gb <= 0:
        sys.stderr.write("cacheorphan: --quota-gb must be positive\n")
        return 2
    try:
        entries, ignored = load_entries(args.caches)
    except (OSError, ValueError) as exc:
        sys.stderr.write("cacheorphan: cannot read %s: %s\n" % (args.caches, exc))
        return 2
    quota_bytes = int(round(args.quota_gb * 1024 ** 3))
    result = run_audit(entries, args.default_branch, quota_bytes)
    result["ignored_entries"] = ignored
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(audit_text(result, ignored))
    return 1 if result["flags"] else 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser():
    p = argparse.ArgumentParser(
        prog="cacheorphan",
        description="Find GitHub Actions cache saves that no later run can restore "
                    "(ref scoped orphans). Offline and read-only.")
    p.add_argument("--version", action="version", version="cacheorphan " + __version__)
    sub = p.add_subparsers(dest="command", metavar="{scan,audit}")
    sub.required = True

    s = sub.add_parser(
        "scan", help="statically scan workflow files for orphan cache saves",
        description="Scan .github/workflows/*.yml|yaml and .github/actions/*/action.yml|yaml under "
                    "PATH (or PATH itself if it is a workflow file or directory). "
                    "Exit 0 ok/warn, 1 block (or warn with --strict), 2 usage error or no workflows.")
    s.add_argument("path", nargs="?", default=".", help="repo root, workflow directory or file (default: .)")
    s.add_argument("--default-branch", default="main", help="default branch name (default: main)")
    s.add_argument("--json", action="store_true", help="emit JSON instead of text")
    s.add_argument("--quiet", action="store_true", help="print only the verdict line")
    s.add_argument("--strict", action="store_true", help="exit 1 on WARN as well as BLOCK")
    s.set_defaults(func=cmd_scan)

    a = sub.add_parser(
        "audit", help="audit a gh api actions/caches export",
        description="Read the JSON from `gh api /repos/O/R/actions/caches` (object with an "
                    "actions_caches list, or a bare list) and report cache usage by ref class. "
                    "Exit 1 if the orphan share is over 50 percent of quota or the total is over quota.")
    a.add_argument("caches", help="path to the caches JSON file")
    a.add_argument("--default-branch", default="main", help="default branch name (default: main)")
    a.add_argument("--quota-gb", type=float, default=10.0, help="repo cache quota in GiB (default: 10)")
    a.add_argument("--json", action="store_true", help="emit JSON instead of text")
    a.set_defaults(func=cmd_audit)
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
