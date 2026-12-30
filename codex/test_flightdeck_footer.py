"""python3 -m unittest discover codex"""

import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone

import flightdeck_column as col
import flightdeck_footer as fd


def rec(kind, at, **payload):
    return json.dumps({"timestamp": datetime.fromtimestamp(at, timezone.utc).isoformat().replace("+00:00", "Z"), "type": kind, "payload": payload}) + "\n"


def item(at, **i):
    return rec("event_msg", at, type="item_completed", item=i)


def leaves(tree):
    if isinstance(tree, str):
        return [tree]
    return [x for c in tree.get("children", []) for x in leaves(c)]


def nodes(tree):
    return 1 + sum(nodes(c) for c in tree.get("children", [])) if isinstance(tree, dict) else 1


class Files(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.now = time.time()
        self.day = os.path.join(self.dir.name, "2026", "12", "30")
        os.makedirs(self.day)
        self.watcher = fd.Watcher(self.dir.name)

    def write(self, name, *lines, mode="a", age=0):
        path = os.path.join(self.day, name + ".jsonl")
        with open(path, mode + "b") as f:
            f.write(b"".join(x if isinstance(x, bytes) else x.encode() for x in lines))
        os.utime(path, (self.now - age,) * 2)
        return path

    def start(self, id, cwd, ago=60.5, **meta):
        at = self.now - ago
        return [rec("session_meta", at, id=id, cwd=cwd, **meta), rec("event_msg", at, type="task_started")]


class Footer(Files):
    def draw(self, thread="me", later=0):
        state = {
            "account": {"rate_limits": [{"primary_limit": {"used_percent": 10, "window_minutes": 10080, "resets_at": self.now + 90000}, "secondary_limit": None}]},
            "thread": {"id": thread, "agent": {"state": "working"}, "model": {"display_name": "M-1", "reasoning_level": "high"}, "workspace": {"cwd": "/w"}, "usage": {"context": {"used_percentage": 52}, "cost": {"total_cost_usd": 1.5}}},
        }
        now = self.now + later
        return fd.render(state, self.watcher.poll(now), now)

    def test_this_session_and_the_others(self):
        call = 'text(await tools.exec_command({cmd:"npm \\"a\\" test"}))'
        self.write("a", *self.start("me", "/w"), item(self.now, type="CommandExecution", command=["bash", "-lc", "ls nope"], status="failed"),
                   item(self.now, type="FileChange", status="completed", changes={"/w/a.ts": {}, "/w/b.ts": {}}),
                   rec("response_item", self.now, type="custom_tool_call", call_id="c", name="exec", input=call))
        self.write("b", *self.start("far", "/x/far"))
        self.write("c", *self.start("near", "/w/near"), rec("event_msg", self.now, type="task_complete", last_agent_message="All good"))
        out = leaves(self.draw())
        for want in ("FLIGHTDECK", "● working", "M-1 high", "ctx ▰▰▰▰▱▱▱▱ 52%", "7d 10% ↻1d1h", "$1.50", "turn 1:00", "1 cmd · 2 edits", "1 failed", '› npm "a" test', "✗ ls nope", "✓ edit a.ts, b.ts", "runs 1/2", "◐ far 1:00", " › thinking"):
            self.assertIn(want, out)
        self.assertLess(out.index("✓ near 1:00"), out.index("◐ far 1:00"))  # this project's first

    def test_only_whole_lines_count_and_a_rewritten_file_starts_over(self):
        line = item(self.now, type="CommandExecution", command=["bash", "-lc", "echo día"], status="completed").replace("\\u00ed", "í").encode()
        cut = line.index("í".encode()) + 1
        self.write("a", *self.start("me", "/w"), line[:cut])
        self.assertIn("0 cmds", leaves(self.draw()))
        self.write("a", line[cut:])
        out = leaves(self.draw())
        self.assertIn("1 cmd", out)
        self.assertIn("✓ echo día", out)
        self.assertIn("1 cmd", leaves(self.draw()))
        self.write("a", *self.start("me", "/w"), mode="w")
        self.assertIn("0 cmds", leaves(self.draw()))

    def test_counts_are_the_turns(self):
        ran = item(self.now, type="CommandExecution", command=["bash", "-lc", "ls"], status="failed")
        self.write("a", *self.start("me", "/w"), ran, ran, rec("event_msg", self.now, type="task_complete"), rec("event_msg", self.now, type="task_started"), ran)
        out = leaves(self.draw())
        self.assertIn("1 cmd", out)
        self.assertIn("1 failed", out)

    def test_which_runs_show(self):
        done = rec("event_msg", self.now - 700, type="task_complete")
        self.write("old", *self.start("old", "/w/old", 800), done)
        self.write("gone", *self.start("gone", "/w/gone"), age=fd.FORGET + 1)
        self.write("quiet", *self.start("quiet", "/w/quiet", 400), age=fd.STALL + 1)
        self.write("guard", *self.start("guard", "/w/guard", source={"subagent": {"other": "guardian"}}))
        self.write("same1", *self.start("id-1111", "/w/same"))
        self.write("same2", *self.start("id-2222", "/w/same"))
        out = " ".join(leaves(self.draw()))
        for hidden in ("old", "gone", "guard"):
            self.assertNotIn(hidden, out)
        self.assertIn("? quiet", out)
        self.assertIn("◐ same 1111", out)
        self.assertIn("◐ same 2222", out)

    def test_credentials_are_masked(self):
        self.write("a", *self.start("me", "/w"), item(self.now, type="CommandExecution", command=["bash", "-lc", "curl --token hunter2 x"], status="completed"),
                   rec("response_item", self.now, type="function_call", call_id="c", name="shell", arguments='{"command":"psql postgres://a:hunter2@h/x"}'))
        self.write("b", *self.start("b", "/w/b"), rec("response_item", self.now, type="function_call", call_id="d", name="shell", arguments='{"command":"password=hunter2 x"}'))
        self.assertNotIn("hunter2", json.dumps(self.draw()))

    def test_stays_inside_codex_limits_and_draws_with_nothing_known(self):
        long = "x" * 5000
        for n in range(12):
            self.write(str(n), *self.start(f"s{n}", f"/w/{long}{n}"), *(item(self.now, type="CommandExecution", command=["bash", "-lc", long], status="failed") for _ in range(5)))
        tree = self.draw("s0")
        self.assertIn("+7 more", leaves(tree))
        self.assertEqual(len(tree["children"]), 3)  # Codex cuts the footer off after three lines
        self.assertTrue(all(c["props"]["maxLines"] == 1 for c in tree["children"]))
        self.assertLess(nodes(tree), 256)
        self.assertLess(sum(len(x.encode()) for x in leaves(tree)), 16 << 10)
        self.assertEqual(leaves(fd.render({}, [], self.now)), ["FLIGHTDECK", " · ", "○ ready", " · ", "Codex"])

    def test_speaks_mcp(self):
        asks = [{"id": 1, "method": "initialize"}, {"method": "notifications/initialized"}, {"id": 2, "method": "tools/list"}, {"id": 3, "method": "resources/read", "params": {"uri": fd.URI}}, {"id": 4, "method": "nope"}]
        r = subprocess.run([sys.executable, "-u", fd.__file__], input="".join(json.dumps(a) + "\n" for a in asks) + "junk\n", capture_output=True, text=True, timeout=20, env={**os.environ, "CODEX_HOME": self.dir.name})
        replies = [json.loads(x) for x in r.stdout.splitlines()]
        self.assertEqual([x["id"] for x in replies], [1, 2, 3, 4, None])
        self.assertEqual(json.loads(replies[2]["result"]["contents"][0]["text"])["type"], "col")
        self.assertEqual(replies[3]["error"]["code"], -32601)
        self.assertEqual(r.stderr, "")



class Column(Files):
    """The column over the same files."""

    def rows(self, width=43, height=40, project="/w"):
        return col.draw(self.watcher.poll(self.now), project, self.now, width, height)

    plain = staticmethod(lambda rows: re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", "\n".join(rows)))

    def busy(self):
        tokens = rec("event_msg", self.now, type="token_count", info={"last_token_usage": {"input_tokens": 50000}, "total_token_usage": {"output_tokens": 18000}, "model_context_window": 200000}, rate_limits={"primary": {"used_percent": 31, "window_minutes": 10080, "resets_at": self.now + 90000}})
        cmds = [item(self.now, type="CommandExecution", command=["bash", "-lc", f"npm run step-{n} -- --with-a-long-flag 日本語日本語日本語"], status="failed" if n % 5 == 0 else "completed") for n in range(30)]
        self.write("a", *self.start("me", "/w"), rec("turn_context", self.now, model="M-1", effort="high"), tokens, *cmds,
                   rec("response_item", self.now, type="function_call", call_id="c", name="shell", arguments='{"command":"npm test"}'))
        for n in range(8):
            self.write(f"o{n}", *self.start(f"o{n}", f"/x/other-run-with-a-long-name-{n}"), rec("event_msg", self.now, type="task_complete", last_agent_message="All good " * 30))

    def test_draws_like_the_pane_without_a_log(self):
        self.busy()
        out = self.plain(self.rows())
        for want in ("FLIGHTDECK · M-1 WORKS", "M-1 · main", "● working", "effort ▮▮▮▯ high   1 req", "▱ 25%  50k/200k", "7d ▰▰▱▱▱ 31%  ↻1d1h", "■ 24 ok  ✗ 6 failed", "› npm test", "runs · 0 running · 8 total", "━", "+2 more", "◐ turn 1:00 · 30 cmds"):
            self.assertIn(want, out)
        self.assertNotIn("step-29", out)
        self.assertLess(out.index("runs ·"), out.index("◐ turn"))

    def test_a_few_runs_are_cards_side_by_side(self):
        self.write("a", *self.start("me", "/w"))
        self.write("b", *self.start("b", "/x/one"))
        self.write("c", *self.start("c", "/x/two"), rec("event_msg", self.now, type="task_complete", last_agent_message="Done"))
        rows = self.plain(self.rows()).split("\n")
        self.assertTrue(any("one" in r and "two" in r for r in rows))

    def test_fits_every_size(self):
        self.busy()
        for width in range(20, 90, 3):
            for height in (8, 24, 60):
                rows = self.rows(width, height)
                self.assertLessEqual(len(rows), height)
                for r in rows:
                    # The right edge of a box is placed by column; what is before it must stop short.
                    body, _, edge = r.rpartition(f"\x1b[{width}G") if f"\x1b[{width}G" in r else (r, "", "")
                    if edge:  # filled to the edge, so nothing drawn before shows through
                        self.assertEqual(col.cells(self.plain([body])), width - 1, self.plain([r]))
                    self.assertLessEqual(col.cells(self.plain([body])), width, self.plain([r]))

    def test_this_folders_session_stays_when_idle(self):
        self.watcher.keep = "/w"
        self.write("a", *self.start("me", "/w"), rec("event_msg", self.now, type="task_complete"))
        self.write("b", *self.start("b", "/x/other"), rec("event_msg", self.now, type="task_complete"))
        self.rows()
        self.now += fd.FORGET * 3
        out = self.plain(self.rows())
        self.assertIn("○ idle", out)
        self.assertIn("last turn", out)
        self.assertNotIn("other", out)

    def test_waits_when_there_is_nothing(self):
        self.assertIn("waiting for a turn", self.plain(self.rows()))


if __name__ == "__main__":
    unittest.main()
