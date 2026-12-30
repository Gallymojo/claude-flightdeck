"""Flightdeck inside Codex: a live, three-line footer for the Codex terminal.

Codex runs this as an MCP server over stdio and reads the footer about once a second. The session on
screen comes from the snapshot Codex sends with each read; commands, edits and other sessions come from
the session files Codex writes under $CODEX_HOME/sessions. It only reads: no network, no writes.

The rules (what counts, when a run is dropped, what is masked) are those of hooks/codex.ts.
"""

import json
import os
import re
import sys
import time
from datetime import datetime

URI = "ui://flightdeck/footer"
TOOL = {
    "name": "flightdeck",
    "title": "Flightdeck",
    "description": "Shows this session and other running Codex sessions in the Codex footer.",
    "inputSchema": {"type": "object", "properties": {}},
    "_meta": {"openai/ui": {"entrypoints": [{"type": "statusline", "resourceUri": URI}]}},
}

KEEP_DONE = 10 * 60
STALL = 5 * 60
FORGET = 60 * 60
SWEEP_EVERY = 10
CHUNK = 1 << 20
# Codex gives a read 5 seconds: a first look at large files is spread over several.
READ_BUDGET = 2.0
MAX_OTHERS = 4

# ---------------------------------------------------------------- text

SECRETS = [
    (re.compile(p, f), to)
    for p, f, to in [
        (r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)", 0, "•••"),
        (r"(authorization\s*[:=]\s*)(bearer\s+|basic\s+)?\S+", re.I, r"\1\2•••"),
        (r"\b(bearer)\s+[A-Za-z0-9._~+/-]{8,}=*", re.I, r"\1 •••"),
        (r"\b(sk|pk|rk|ghp|gho|ghs|ghu|ghr|github_pat|xox[abprs])[-_][A-Za-z0-9_-]{8,}", 0, "•••"),
        (r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b", 0, "•••"),
        (r"\bAIza[0-9A-Za-z_-]{35}", 0, "•••"),
        (r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]+", 0, "•••"),
        (r"\bATATT[A-Za-z0-9_=-]{10,}", 0, "•••"),
        (r"((?:api[_-]?key|access[_-]?token|token|secret|password|passwd|pwd)[\"']?\s*[=:]\s*)(\"[^\"]*\"|'[^']*'|\S+)", re.I, r"\1•••"),
        (r"(--(?:token|password|api-key|secret)[= ])(\"[^\"]*\"|'[^']*'|\S+)", re.I, r"\1•••"),
        (r"(\b[A-Z][A-Z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD)=)\S+", 0, r"\1•••"),
        (r"(://[^\s/:@]+:)(?:(?!://)[^\s@])+@", 0, r"\1•••@"),
    ]
]
CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def clean(text, limit):
    """One line, credentials masked before the cut, no control bytes."""
    for pattern, to in SECRETS:
        text = pattern.sub(to, text)
    text = " ".join(CONTROL.sub("", re.sub(r"\s+", " ", text)).split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def timer(seconds):
    s = max(0, int(seconds))
    return f"{s // 60}:{s % 60:02d}" if s < 3600 else f"{s // 3600}h{s % 3600 // 60:02d}"


def reset_in(at, now):
    if not at or at <= now:
        return ""
    m = max(1, int((at - now) // 60))
    d, h = m // 1440, m % 1440 // 60
    return f" ↻{d}d{h}h" if d else f" ↻{h}h{m % 60:02d}m" if h else f" ↻{m}m"


def window_label(minutes):
    m = int(minutes or 0)
    if m <= 0:
        return "limit"
    return f"{m // 1440}d" if m % 1440 == 0 else f"{m // 60}h" if m % 60 == 0 else f"{m}m"


def gauge(pct, width=8):
    full = max(0, min(width, round(pct / 100 * width)))
    return "▰" * full, "▱" * (width - full)


def plural(n, word):
    return f"{n} {word}{'' if n == 1 else 's'}"


# ---------------------------------------------------------------- one session file

QUOTED = re.compile(r'"(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)*\'|`(?:[^`\\]|\\.)*`')
COMMAND = re.compile(r"[\"']?\b(?:cmd|command)[\"']?\s*:\s*")


def obj(v):
    return v if isinstance(v, dict) else {}


def text_of(v):
    return v if isinstance(v, str) else ""


def number(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else 0


def describe_call(name, source):
    if name == "apply_patch" or "apply_patch" in source:
        return "editing files"
    key = COMMAND.search(source)
    quoted = QUOTED.match(source, key.end()) if key else None
    if not quoted:
        return clean(name or "tool", 40)
    q = quoted.group()
    try:
        return clean(json.loads(q) if q[0] == '"' else q[1:-1], 160)
    except ValueError:
        return clean(q[1:-1], 160)


def command_text(v):
    argv = [text_of(a) for a in v] if isinstance(v, list) else []
    return argv[2] if len(argv) == 3 and argv[1] in ("-c", "-lc") else " ".join(argv)


class Session:
    """A session as its file has told it so far."""

    def __init__(self):
        self.id = self.name = self.cwd = ""
        self.hidden = False
        self.status = "idle"
        self.started = self.ended = 0.0
        self.commands = self.failed = self.edits = 0
        self.pending = {}
        self.recent = []
        # What the column shows beyond the footer.
        self.marks = []  # one per call: whether it failed
        self.calls = self.bad = self.changed = self.requests = 0  # over the whole session
        self.model = self.effort = self.answer = ""
        self.ctx = self.window = self.out = 0
        self.limit = None

    @property
    def current(self):
        return next(reversed(self.pending.values()), "")

    def apply(self, line):
        try:
            rec = obj(json.loads(line))
        except ValueError:
            return
        p, kind = obj(rec.get("payload")), rec.get("type")
        sub = p.get("type")
        if kind == "session_meta":
            self.id, self.cwd = text_of(p.get("id")), text_of(p.get("cwd"))
            self.name = clean(os.path.basename(self.cwd.rstrip("/\\")) or "codex", 40)
            # Codex's own approval reviewer runs as a session too.
            self.hidden = obj(obj(p.get("source")).get("subagent")).get("other") == "guardian"
        elif kind == "response_item":
            call = text_of(p.get("call_id"))
            if sub in ("custom_tool_call", "function_call"):
                self.pending[call] = describe_call(text_of(p.get("name")), text_of(p.get("input")) or text_of(p.get("arguments")))
            elif sub in ("custom_tool_call_output", "function_call_output"):
                self.pending.pop(call, None)
        elif kind == "turn_context":
            self.model, self.effort = text_of(p.get("model")) or self.model, text_of(p.get("effort")) or self.effort
        elif kind == "event_msg":
            self.event(sub, p, rec)

    def event(self, sub, p, rec):
        try:
            at = datetime.fromisoformat(text_of(rec.get("timestamp")).replace("Z", "+00:00")).timestamp()
        except ValueError:
            at = 0.0
        if sub in ("task_started", "task_complete", "turn_aborted"):
            self.pending.clear()
            if sub == "task_started":
                self.status, self.started, self.ended, self.answer = "running", at, 0.0, ""
                self.commands = self.failed = self.edits = 0  # counted per turn, like the clock beside them
            else:
                self.status, self.ended = ("done" if sub == "task_complete" else "stopped"), at
                self.answer = clean(text_of(p.get("last_agent_message")), 400)
        elif sub == "token_count":
            info, w = obj(p.get("info")), obj(obj(p.get("rate_limits")).get("primary"))
            self.requests += bool(info)
            self.ctx = number(obj(info.get("last_token_usage")).get("input_tokens")) or self.ctx
            self.out = number(obj(info.get("total_token_usage")).get("output_tokens")) or self.out
            self.window = number(info.get("model_context_window")) or self.window
            if "used_percent" in w:
                self.limit = (at, number(w["used_percent"]), number(w.get("window_minutes")), number(w.get("resets_at")))
        elif sub == "item_completed":
            item = obj(p.get("item"))
            bad = item.get("status") not in (None, "completed")
            if item.get("type") == "CommandExecution":
                self.commands += 1
                self.failed += bad
                self.note(command_text(item.get("command")), bad)
            elif item.get("type") == "FileChange":
                paths = list(obj(item.get("changes")))
                self.edits += 0 if bad else len(paths)
                self.changed += 0 if bad else len(paths)
                self.note("edit " + ", ".join(re.split(r"[\\/]", f)[-1] for f in paths), bad)
            elif item.get("type") == "McpToolCall":
                self.note(f"{text_of(item.get('server'))} {text_of(item.get('tool'))}", bad)

    def note(self, text, bad):
        self.recent = (self.recent + [(clean(text, 60), bad)])[-3:]
        self.marks = (self.marks + [bad])[-200:]
        self.calls += 1
        self.bad += bad

    def standing(self, written, now):
        """Its status now, or None when it no longer shows."""
        if not self.id or self.hidden or self.status == "idle":
            return None
        if self.status != "running":
            return self.status if now - (self.ended or written) <= KEEP_DONE else None
        silent = now - written
        return None if silent > FORGET else "stalled" if silent > STALL else "running"


# ---------------------------------------------------------------- the files

class Followed:
    def __init__(self):
        self.session, self.offset, self.size, self.written = Session(), 0, 0, 0.0

    def advance(self, path, deadline):
        """Reads what was appended, up to the last whole line."""
        with open(path, "rb") as f:
            f.seek(self.offset)
            tail = b""
            while time.monotonic() < deadline:
                chunk = f.read(CHUNK)
                if not chunk:
                    return
                *lines, tail = (tail + chunk).split(b"\n")
                for line in lines:
                    self.session.apply(line.decode("utf-8", "replace"))
                    self.offset += len(line) + 1


class Watcher:
    def __init__(self, root, keep=None):
        # Sessions of the folder `keep` stay followed however long they are idle.
        self.root, self.keep, self.files, self.swept = root, keep, {}, float("-inf")

    def poll(self, now):
        if now - self.swept >= SWEEP_EVERY:
            self.swept = now
            for folder, _, names in os.walk(self.root):
                for name in names:
                    if name.endswith(".jsonl"):
                        path = os.path.join(folder, name)
                        if path not in self.files and now - self.mtime(path) <= FORGET:
                            self.files[path] = Followed()
        deadline = time.monotonic() + READ_BUDGET
        for path, f in sorted(self.files.items(), key=lambda x: -x[1].written):
            try:
                stat = os.stat(path)
                if now - stat.st_mtime > FORGET and (self.keep is None or f.session.cwd != self.keep):
                    del self.files[path]
                    continue
                if stat.st_size < f.offset:
                    f = self.files[path] = Followed()
                f.written = stat.st_mtime
                if stat.st_size != f.size or f.offset < f.size:
                    f.advance(path, deadline)
                    f.size = stat.st_size
            except OSError:
                self.files.pop(path, None)
        return [(f.session, f.written) for f in self.files.values()]

    @staticmethod
    def mtime(path):
        try:
            return os.stat(path).st_mtime
        except OSError:
            return float("-inf")


# ---------------------------------------------------------------- drawing

def text(s, color=None, bold=False):
    props = {**({"color": color} if color else {}), **({"weight": "bold"} if bold else {})}
    return {"type": "text", **({"props": props} if props else {}), "children": [s]}


def line(*pieces):
    """One line: Codex shows three at most, so a long one is cut at the edge rather than wrapped."""
    children = []
    for piece in pieces:
        if piece:
            children += [" · ", piece] if children else [piece]
    return {"type": "text", "props": {"maxLines": 1}, "children": children}


def limits(state, now):
    out = []
    for snap in (obj(state.get("account")).get("rate_limits") or [])[:1]:
        for key in ("primary_limit", "secondary_limit"):
            w = obj(obj(snap).get(key))
            if "used_percent" in w:
                pct = number(w["used_percent"])
                out.append(text(f"{window_label(w.get('window_minutes'))} {round(pct)}%{reset_in(number(w.get('resets_at')), now)}", "red" if pct >= 80 else "status-limit"))
    return out


def calls(s):
    parts = [plural(s.commands, "cmd")]
    if s.edits:
        parts.append(plural(s.edits, "edit"))
    return [text(" · ".join(parts), "status-metadata"), text(f"{s.failed} failed", "yellow") if s.failed else None]


GLYPH = {"running": ("◐", "cyan"), "done": ("✓", "green"), "stopped": ("■", "yellow"), "stalled": ("?", "yellow")}


def doing(s, status):
    return s.current or "thinking" if status == "running" else f"stalled? {s.current}".rstrip()


def render(state, sessions, now):
    thread = obj(state.get("thread"))
    model, usage = obj(thread.get("model")), obj(thread.get("usage"))
    run_state = text_of(obj(thread.get("agent")).get("state")) or "ready"
    busy = run_state not in ("ready", "starting")
    context = obj(usage.get("context"))
    cost = obj(usage.get("cost")).get("total_cost_usd")
    lines = []

    head = [
        text("FLIGHTDECK", bold=True),
        text(f"{'●' if busy else '○'} {run_state}", "status-state"),
        text(" ".join(x for x in (text_of(model.get("display_name")) or "Codex", text_of(model.get("reasoning_level"))) if x), "status-model"),
    ]
    if "used_percentage" in context:
        pct = number(context["used_percentage"])
        on, off = gauge(pct)
        head.append(text(f"ctx {on}{off} {round(pct)}%", "red" if pct >= 80 else "status-usage"))
    head += limits(state, now)
    if isinstance(cost, (int, float)):
        head.append(text(f"${cost:.2f}", "status-usage"))
    lines.append(line(*head))

    own = next((s for s, _ in sessions if s.id and s.id == thread.get("id")), None)
    if own and own.started:
        clock = timer((now if own.status == "running" else own.ended) - own.started)
        lines.append(
            line(
                text(f"{'turn' if own.status == 'running' else 'last turn'} {clock}"),
                *calls(own),
                text(f"› {own.current}", "accent") if own.current else None,
                # The newest first: the end of the line is what a narrow window cuts.
                *(text(f"{'✗' if bad else '✓'} {what}", "red" if bad else "status-metadata") for what, bad in reversed(own.recent)),
            )
        )

    project = text_of(obj(thread.get("workspace")).get("cwd"))
    others = [(s, st) for s, w in sessions if s is not own for st in [s.standing(w, now)] if st]
    near = lambda s: bool(project) and (s.cwd + "/").startswith(project.rstrip("/") + "/")
    others.sort(key=lambda x: (not near(x[0]), x[1] != "running", -x[0].started))
    if others:
        running = sum(st == "running" for _, st in others)
        names = [s.name for s, _ in others]
        pieces = [text(f"runs {running}/{len(others)}", bold=True)]
        for s, st in others[:MAX_OTHERS]:
            glyph, color = GLYPH[st]
            name = clean(s.name, 24) + (f" {s.id[-4:]}" if names.count(s.name) > 1 else "")
            pieces.append(text(f"{glyph} {name} {timer((s.ended or now) - s.started)}", color))
            if st in ("running", "stalled"):
                pieces[-1]["children"].append(text(f" › {clean(doing(s, st), 32)}", "status-metadata"))
            if s.failed:
                pieces.append(text(f"{s.failed} failed", "yellow"))
        if len(others) > MAX_OTHERS:
            pieces.append(text(f"+{len(others) - MAX_OTHERS} more", "status-metadata"))
        lines.append(line(*pieces))
    return {"type": "col", "props": {"gap": 0}, "children": lines}


# ---------------------------------------------------------------- MCP over stdio

def respond(method, params, watcher):
    if method == "initialize":
        return {
            "protocolVersion": "2025-06-18",
            "capabilities": {"tools": {}, "resources": {}},
            "serverInfo": {"name": "flightdeck", "version": "0.1.0"},
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": [TOOL]}
    if method == "tools/call":
        if params.get("name") != TOOL["name"]:
            raise ValueError("Unknown tool name")
        return {"content": [{"type": "text", "text": "Flightdeck draws in the Codex footer: choose it with /statusline."}]}
    if method == "resources/list":
        return {"resources": [{"name": "footer", "uri": URI, "mimeType": "application/json"}]}
    if method == "resources/templates/list":
        return {"resourceTemplates": []}
    if method == "resources/read":
        if params.get("uri") != URI:
            raise ValueError("Unknown resource URI")
        state = obj(obj(params.get("_meta")).get("com.openai/codex-statusline-state"))
        now = time.time()
        tree = render(state, watcher.poll(now), now)
        return {"contents": [{"uri": URI, "mimeType": "application/json", "text": json.dumps(tree, ensure_ascii=False)}]}
    raise KeyError(method)


def main():
    home = os.environ.get("CODEX_HOME") or os.path.join(os.path.expanduser("~"), ".codex")
    watcher = Watcher(os.path.join(home, "sessions"))
    for line in sys.stdin.buffer:
        reply = {"jsonrpc": "2.0", "id": None}
        try:
            request = json.loads(line)
            if not isinstance(request, dict) or not isinstance(request.get("method"), str):
                reply["error"] = {"code": -32600, "message": "Invalid request"}
            elif "id" not in request:
                continue
            else:
                reply["id"] = request["id"]
                reply["result"] = respond(request["method"], obj(request.get("params")), watcher)
        except json.JSONDecodeError:
            reply["error"] = {"code": -32700, "message": "Parse error"}
        except KeyError:
            reply["error"] = {"code": -32601, "message": "Method not found"}
        except (TypeError, ValueError, AttributeError):
            reply["error"] = {"code": -32602, "message": "Invalid parameters"}
        sys.stdout.buffer.write(json.dumps(reply, ensure_ascii=False).encode() + b"\n")
        sys.stdout.buffer.flush()


if __name__ == "__main__":
    main()
