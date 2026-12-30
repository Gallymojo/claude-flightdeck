"""Flightdeck as a column beside Codex, drawn like its Claude Code pane: run it in a terminal pane (codex-deck opens one on the right).

Full height, redrawn once a second, from the same session files as the footer. It only reads.
Usage: flightdeck_column.py [project folder]. q or Ctrl-C closes it.
"""

import os
import re
import select
import shutil
import sys
import time
import unicodedata

from flightdeck_footer import Watcher, gauge, plural, reset_in, timer, window_label

RESET = "\x1b[0m"
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
STYLE = {"bold": "1", "dim": "2", "red": "31", "green": "32", "yellow": "33", "main": "38;5;173", "agent": "38;5;111"}
LOOK = {"running": ("◐", "agent", "running"), "done": ("✓", "green", "done"), "stopped": ("■", "yellow", "interrupted"), "stalled": ("?", "yellow", "stalled?")}


def cells(s):
    return sum(0 if unicodedata.combining(c) else 2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in s)


def cut(s, width):
    """The start of `s` in `width` cells, an ellipsis where it was cut."""
    if cells(s) <= width:
        return s
    out = ""
    for c in s:
        if cells(out + c) > width - 1:
            break
        out += c
    return out.rstrip() + "…" if width > 0 else ""


def paint(s, *styles):
    return f"\x1b[{';'.join(STYLE[x] for x in styles)}m{s}{RESET}" if styles else s


def split(left, right, width):
    """(text, styles) at each end of a row; the left gives way."""
    room = width - cells(right[0]) - 1
    l = cut(left[0], max(0, room))
    return paint(l, *left[1:]) + " " * max(1, width - cells(l) - cells(right[0])) + paint(cut(right[0], width), *right[1:])


def pieces(items, width, sep="  "):
    """The (text, styles) that fit on a row, in order; the rest are left out."""
    out, used = [], 0
    for item in items:
        if not item:
            continue
        need = cells(item[0]) + (len(sep) if out else 0)
        if used + need > width:
            break
        out.append(paint(item[0], *item[1:]))
        used += need
    return sep.join(out)


def fill(row, width):
    return row + " " * max(0, width - cells(ANSI.sub("", row)))


def box(rows, width, *color):
    """A frame. Each row is padded over what was drawn there before, then its edge set by column, in case
    the terminal draws a symbol wider than counted."""
    edge = lambda s: paint(s, *color)
    return [edge("╭" + "─" * (width - 2) + "╮"), *(edge("│") + " " + fill(r, width - 3) + f"\x1b[{width}G" + edge("│") for r in rows), edge("╰" + "─" * (width - 2) + "╯")]


def center(items, width, sep):
    row = pieces(items, width, sep)
    return " " * ((width - cells(ANSI.sub("", row))) // 2) + row


def rail(width, now, active, color):
    """The connector between boxes: a dot moves along it while work runs."""
    if not active:
        return paint("─" * width, "dim")
    at = int(now) * 4 % width
    return paint("─" * at, color) + paint("●", color, "bold") + paint("─" * (width - at - 1), color)


def tokens(n):
    return f"{n / 1e6:.1f}M" if n >= 1e6 else f"{round(n / 1000)}k" if n >= 1000 else str(int(n))


EFFORT = {"minimal": 1, "low": 1, "medium": 2, "high": 3, "xhigh": 4, "max": 4}


def main_box(s, status, limit, now, width):
    w, busy = width - 4, status == "running"
    level = EFFORT.get(s.effort, 0)
    rows = [
        split((f"{s.model or '—'} · main", "main", "bold"), ("● working", "main") if busy else ("? stalled", "yellow") if status == "stalled" else ("○ idle", "dim"), w),
        pieces([(f"effort {'▮' * level}{'▯' * (4 - level)} {s.effort or '—'}", "main"), (f"{s.requests} req", "dim")], w, "   "),
    ]
    if s.window and s.ctx:
        pct = s.ctx * 100 / s.window
        on, off = gauge(pct, 10)
        rows.append(pieces([(f"ctx {on}{off} {round(pct)}%", "red" if pct >= 80 else "main"), (f"{tokens(s.ctx)}/{tokens(s.window)}", "dim")], w))
    if limit:
        _, pct, minutes, resets = limit
        on, off = gauge(pct, 5)
        rows.append(pieces([(f"{window_label(minutes)} {on}{off} {round(pct)}%", "red" if pct >= 80 else "main"), (reset_in(resets, now).strip(), "dim")], w))
    return box(rows, width, "main")


def tools_box(s, status, width):
    """Where Claude Code's pane has its permission gate, which Codex keeps no record of: how each call went."""
    w = width - 4
    rows = [split(("TOOLS · calls", "green", "bold"), (str(s.calls), "dim"), w)]
    if s.marks:
        rows.append("".join(paint("✗", "red") if bad else paint("■", "green") for bad in s.marks[-w:]))
    rows.append(pieces([(f"■ {s.calls - s.bad} ok", "green"), (f"✗ {s.bad} failed", "red" if s.bad else "dim"), (plural(s.changed, "edit"), "dim")], w))
    if status in ("running", "stalled") and s.current:
        rows.append(paint(cut(f"› {s.current}", w), "agent"))
    return box(rows, width, "green")


def doing(s, status):
    if status in ("running", "stalled"):
        return s.current or ("thinking" if status == "running" else "silent for 5 minutes")
    return s.answer or LOOK[status][2]


def run_card(s, status, name, now, width):
    w = width - 4
    glyph, color, word = LOOK[status]
    figures = [(f"ctx {round(s.ctx * 100 / s.window)}%", "dim")] if s.window and s.ctx else []
    return box(
        [
            paint(cut(name, w), "bold"),
            paint(cut(doing(s, status), w), "dim"),
            pieces([*figures, (f"{tokens(s.out)} out", "dim")] if s.out else [("starting…", "dim")], w, " · "),
            pieces([(f"{glyph} {word}" if w >= 22 else glyph, color), (timer((s.ended or now) - s.started), "dim")], w, " "),
        ],
        width,
        *(("agent",) if status == "running" else ("agent", "dim")),
    )


def beside(cards, gap=1):
    """Boxes of one height, side by side."""
    out, left = [""] * len(cards[0][0]), 0
    for card, width in cards:
        # A box sets its right edge by column, counted from its own left.
        out = [o + (f"\x1b[{left + 1}G" if left else "") + r.replace(f"\x1b[{width}G", f"\x1b[{left + width}G") for o, r in zip(out, card)]
        left += width + gap
    return out


def runs_panel(others, now, width, room):
    """Cards while they fit side by side, else swimlanes on one time axis, as the pane draws agents."""
    running = sum(st == "running" for _, st in others)
    names = [s.name for s, _ in others]
    label = lambda s: f"{s.name} {s.id[-4:]}" if names.count(s.name) > 1 else s.name
    rows = [split((f"runs · {running} running · {len(others)} total", "bold"), ("",), width)]
    fit = max(1, min(3, (width + 1) // 21))
    if len(others) <= fit and room >= 9:
        w = (width - (len(others) - 1)) // len(others)
        cards = beside([(run_card(s, st, label(s), now, w), w) for s, st in others])
        return [*rows, rail(width, now, running, "agent"), *cards, rail(width, now, running, "agent")]
    shown = others[: max(1, min(6, room - 2))]
    name_w = min(17, max(6, width - 17))
    bar_w = max(4, width - name_w - 9)
    first = min(s.started for s, _ in shown)
    span = max(1, now - first)
    for s, st in shown:
        glyph, color, _ = LOOK[st]
        a = min(bar_w - 1, int((s.started - first) / span * bar_w))
        b = max(a + 1, min(bar_w, round(((s.ended or now) - first) / span * bar_w)))
        bar = paint("·" * a, "dim") + paint("━" * (b - a), color) + paint("·" * (bar_w - b), "dim")
        rows.append(f"{paint(glyph, color)} {fill(cut(label(s), name_w), name_w)} {bar} {paint(timer((s.ended or now) - s.started), 'dim')}")
    if len(others) > len(shown):
        rows.append(paint(f"+{len(others) - len(shown)} more", "dim"))
    return rows


def turn_box(s, status, now, width):
    clock = timer((s.ended or now) - s.started)
    counts = [(f"· {plural(s.commands, 'cmd')}",), (f"· {plural(s.edits, 'edit')}",), (f"· {s.failed} failed", "red") if s.failed else None]
    lead = (f"◐ turn {clock}", "main") if status == "running" else (f"{'✓' if status == 'done' else LOOK[status][0]} last turn {clock}", "green" if status == "done" else "yellow")
    return box([pieces([lead, *counts], width - 4, " ")], width, *(("main",) if status == "running" else ("main", "dim")))


def draw(sessions, project, now, width, height):
    """The column as at most `height` rows of at most `width` cells."""
    width = max(20, width)
    near = lambda s: bool(project) and (s.cwd + "/").startswith(project.rstrip("/") + "/")
    shown = [(s, st, w) for s, w in sessions for st in [s.standing(w, now)] if st]
    # The session of this very folder leads, the one last written if there are several, and stays when idle.
    if not any(s.cwd == project for s, _, _ in shown):
        idle = [(s, s.status, w) for s, w in sessions if s.cwd == project and s.started and not s.hidden and s.status != "running"]
        shown += sorted(idle, key=lambda x: x[2])[-1:]
    shown.sort(key=lambda x: (x[0].cwd != project, not near(x[0]), x[1] != "running", -x[2]))
    if not shown:
        return [center([("FLIGHTDECK", "bold"), ("· CODEX IDLE", "dim")], width, " "), "", center([("waiting for a turn", "dim")], width, " ")][:height]
    s, status, _ = shown[0]
    others = [(o, st) for o, st, _ in shown[1:]]
    busy = status == "running"
    limit = max((x.limit for x, _ in sessions if x.limit), default=None)
    rows = [
        center([("FLIGHTDECK ·", "bold"), (cut((s.model or "codex").upper(), max(4, width - 20)), "main", "bold"), ("WORKS" if busy else "IDLE", "bold")], width, " "),
        center([("■ main", "main"), ("■ tools", "green"), ("■ runs", "agent") if others else None], width, "  "),
        *main_box(s, status, limit, now, width),
        rail(width, now, busy, "main"),
        *tools_box(s, status, width),
    ]
    turn = turn_box(s, status, now, width)
    if others:
        rows += runs_panel(others, now, width, height - len(rows) - len(turn))
    else:
        rows.append(rail(width, now, busy, "main"))
    return [*rows, *turn][:height]


def main():
    project = os.path.abspath(sys.argv[1]) if len(sys.argv) > 1 else os.getcwd()
    home = os.environ.get("CODEX_HOME") or os.path.join(os.path.expanduser("~"), ".codex")
    watcher = Watcher(os.path.join(home, "sessions"), keep=project)
    keys = sys.stdin.isatty()
    if keys:
        import termios
        import tty

        before = termios.tcgetattr(sys.stdin)
        tty.setcbreak(sys.stdin)
    write = sys.stdout.write
    write("\x1b[?1049h\x1b[?25l")
    try:
        while True:
            size = shutil.get_terminal_size()
            now = time.time()
            rows = draw(watcher.poll(now), project, now, size.columns - 1, size.lines)
            # Each row clears its own end, so nothing flickers.
            write("\x1b[H" + "\r\n".join(r + "\x1b[K" for r in rows) + "\x1b[J")
            sys.stdout.flush()
            if not keys:
                time.sleep(1)
            elif select.select([sys.stdin], [], [], 1)[0] and os.read(sys.stdin.fileno(), 64) in (b"q", b"Q", b""):
                break
    except KeyboardInterrupt:
        pass
    finally:
        if keys:
            termios.tcsetattr(sys.stdin, termios.TCSADRAIN, before)
        write("\x1b[?25h\x1b[?1049l")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
