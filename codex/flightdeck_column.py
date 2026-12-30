"""Flightdeck as a column beside Codex: run it in a terminal pane (codex-deck opens one on the right).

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
STYLE = {"bold": "1", "dim": "2", "red": "31", "green": "32", "yellow": "33", "blue": "34", "cyan": "36"}
LOOK = {"running": ("◐", "cyan", "working"), "done": ("✓", "green", "done"), "stopped": ("■", "yellow", "interrupted"), "stalled": ("?", "yellow", "stalled?")}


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


def wrap(s, width, most):
    """`s` over at most `most` rows, broken at spaces."""
    rows, words = [], s.split()
    while words and len(rows) < most:
        row = words.pop(0)
        while words and cells(row) + 1 + cells(words[0]) <= width:
            row += " " + words.pop(0)
        if words and len(rows) == most - 1:
            row += " " + " ".join(words)
        rows.append(cut(row, width))
    return rows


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


def box(rows, width, color):
    """A frame. Each row is padded over what was drawn there before, then its edge set by column, in case
    the terminal draws a symbol wider than counted."""
    edge = lambda s: paint(s, color)
    return [edge("╭" + "─" * (width - 2) + "╮"), *(edge("│") + " " + r + " " * (width - 3 - cells(ANSI.sub("", r))) + f"\x1b[{width}G" + edge("│") for r in rows), edge("╰" + "─" * (width - 2) + "╯")]


def figures(s):
    return [
        (plural(s.commands, "cmd"),),
        (f"{s.failed} failed", "yellow") if s.failed else None,
        (plural(s.edits, "edit"),) if s.edits else None,
    ]


def doing(s, status):
    if status in ("running", "stalled"):
        return s.current or ("thinking" if status == "running" else "silent for 5 minutes")
    return s.answer or LOOK[status][2]


def main_card(s, status, now, width):
    w = width - 4
    glyph, color, word = LOOK[status]
    rows = [split((s.name, "bold"), (f"{glyph} {word}", color), w)]
    if s.model:
        rows.append(paint(cut(f"{s.model} {s.effort}".strip(), w), "dim"))
    if s.window and s.ctx:
        pct = s.ctx * 100 / s.window
        on, off = gauge(pct, max(4, min(16, w - 20)))
        rows.append(pieces([(f"ctx {on}{off} {round(pct)}%", "red" if pct >= 80 else "cyan"), (f"{round(s.out / 1000)}k out" if s.out >= 1000 else f"{s.out} out", "dim")], w))
    rows.append(pieces([(f"{'turn' if status == 'running' else 'last turn'} {timer((s.ended or now) - s.started)}", "bold"), *figures(s)], w))
    if s.task:
        rows += [paint(r, "dim") for r in wrap(s.task, w, 2)]
    lead, body = ("› ", wrap(doing(s, status), w - 2, 2)) if status == "running" else ("» ", wrap(doing(s, status), w - 2, 5))
    rows += [paint((lead if i == 0 else "  ") + r, *(("cyan",) if status == "running" else ())) for i, r in enumerate(body)]
    return box(rows, width, color)


def draw(sessions, project, now, width, height):
    """The column as `height` rows of at most `width` cells."""
    width = max(20, width)
    near = lambda s: bool(project) and (s.cwd + "/").startswith(project.rstrip("/") + "/")
    shown = [(s, st, w) for s, w in sessions for st in [s.standing(w, now)] if st]
    # The session of this very folder leads, the one last written if there are several.
    shown.sort(key=lambda x: (x[0].cwd != project, not near(x[0]), x[1] != "running", -x[2]))
    limit = max((s.limit for s, _ in sessions if s.limit), default=None)
    right = (f"{window_label(limit[2])} {round(limit[1])}%{reset_in(limit[3], now)}", "red" if limit[1] >= 80 else "dim") if limit else ("",)
    rows = [split(("FLIGHTDECK", "bold"), right, width)]
    if not shown:
        return [*rows, "", *(paint(r, "dim") for r in wrap("Waiting for Codex. A session shows here once it is given something to do.", width, 4))][:height]
    first, status, _ = shown[0]
    rows += main_card(first, status, now, width)
    others = shown[1:]
    if others:
        running = sum(st == "running" for _, st, _ in others)
        rows += ["", split((f"other runs · {running} running", "bold"), (str(len(others)), "dim"), width)]
        # Whatever the height, the log keeps a few rows.
        fit = max(1, (height - len(rows) - 6) // 3)
        for s, st, _ in others[:fit]:
            glyph, color, _ = LOOK[st]
            same = sum(o.name == s.name for o, _, _ in shown) > 1
            rows.append(split((f"{glyph} {s.name}{' ' + s.id[-4:] if same else ''}", color), (timer((s.ended or now) - s.started), "dim"), width))
            pct = [(f"ctx {round(s.ctx * 100 / s.window)}%", "dim")] if s.window and s.ctx else []
            rows += ["  " + pieces([*figures(s), *pct], width - 2), "  " + paint(cut(doing(s, st), width - 2), "dim")]
        if len(others) > fit:
            rows.append(paint(f"+{len(others) - fit} more", "dim"))
    room = height - len(rows) - 2
    if room > 0 and first.log:
        rows += ["", paint("log", "bold")]
        for at, what, bad in first.log[-room:]:
            clock = time.strftime("%H:%M", time.localtime(at)) if at else "--:--"
            rows.append(paint(clock, "dim") + " " + paint(cut(f"{'✗' if bad else '✓'} {what}", width - 6), *(("red",) if bad else ())))
    return rows[:height]


def main():
    project = os.path.abspath(sys.argv[1]) if len(sys.argv) > 1 else os.getcwd()
    home = os.environ.get("CODEX_HOME") or os.path.join(os.path.expanduser("~"), ".codex")
    watcher = Watcher(os.path.join(home, "sessions"))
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
