"""What the CLIs write on disk, in miniature. `python3 -m unittest discover tests`

Every shape here was copied from files Claude Code 2.1.340/2.1.358 and Codex
0.173/0.180 wrote; the sessions themselves are made up."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import treeflow as tf

A = "01a2c5b8-1812-7d01-aa99-0f0c4b69ca5d"   # a thread, and its first rollout
B = "01a2c5b8-b9ea-7cd1-86c4-c317e801a92a"   # the rollout a revert started in it
C = "01a2c5b8-1989-7951-ac74-f1aca2308be2"   # a fork of it


def rollout(meta, prompts, first=1):
    """One paginated rollout as bytes, and where each prompt's line starts."""
    rows = [{"timestamp": meta["timestamp"], "ordinal": 0, "type": "session_meta", "payload": meta}]
    for i, p in enumerate(prompts):
        for role, text in (("user", p), ("assistant", f"re {p}")):
            rows.append({"timestamp": f"2026-12-30T10:00:{first + i:02d}Z", "ordinal": len(rows),
                         "type": "response_item",
                         "payload": {"type": "message", "role": role,
                                     "content": [{"type": "input_text", "text": text}]}})
    data, starts = b"", []
    for r in rows:
        if r["payload"].get("role") == "user":
            starts.append(len(data))
        data += json.dumps(r, separators=(",", ":")).encode() + b"\n"
    return data, starts


class CodexCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "sessions"
        self.root.mkdir()
        for name, value in (("CODEX_SESSIONS_DIR", self.root), ("_CODEX_ROLLOUT_INDEX", None),
                            ("CODEX_ARCHIVED_DIR", Path(tmp.name) / "archived_sessions")):
            p = mock.patch.object(tf, name, value)
            p.start()
            self.addCleanup(p.stop)

    def put(self, name, data, packed=False):
        path = self.root / f"rollout-2026-12-30T10-00-00-{name}.jsonl{'.zst' if packed else ''}"
        path.write_bytes(tf.zstd.compress(data) if packed else data)

    def branched(self, packed=False):
        """p1 p2 p3, a revert to before p2 that went on with n2, and a fork after p3."""
        head = {"cwd": "/w", "history_mode": "paginated"}
        data, at = rollout({**head, "id": A, "timestamp": "2026-12-30T10:00:00Z"}, ["p1", "p2", "p3"])
        self.put(A, data, packed)
        base = {"thread_id": A, "end_ordinal_exclusive": 3, "end_byte_offset": at[1]}
        self.put(f"{A}_{B}", rollout({**head, "id": A, "timestamp": "2026-12-30T10:01:00Z",
                                      "history_base": base}, ["n2"], 20)[0], packed)
        base = {"thread_id": A, "end_ordinal_exclusive": 7, "end_byte_offset": len(data)}
        self.put(C, rollout({**head, "id": C, "timestamp": "2026-12-30T10:02:00Z", "forked_from_id": A,
                             "history_base": base}, ["f4"], 30)[0], packed)

    def nodes(self):
        return tf._codex_build_nodes(tf._codex_load_sessions(None, True))[:2]

    def check_branched(self):
        nodes, native = self.nodes()
        parents = {n["text"]: nodes[n["parent"]]["text"] if n["parent"] else None for n in nodes.values()}
        self.assertEqual(parents, {"p1": None, "p2": "p1", "p3": "p2", "n2": "p1", "f4": "p3"})
        self.assertEqual({nodes[u]["text"] for u in native}, {"n2", "f4"})
        # p2 was left behind by the revert: only a synthesized rollout reaches it.
        sid, _, path = tf._codex_write_synthetic(nodes[f"{A}:1"])
        rows = [json.loads(x) for x in path.read_text().splitlines()]
        self.assertEqual([r["payload"]["content"][0]["text"] for r in rows[1:]],
                         ["p1", "re p1", "p2", "re p2"])
        self.assertEqual([r["ordinal"] for r in rows], list(range(5)))
        self.assertEqual(rows[0]["payload"]["id"], sid)
        self.assertNotIn("history_base", rows[0]["payload"])

    def test_revert_and_fork(self):
        self.branched()
        self.check_branched()

    @unittest.skipIf(tf.zstd is None, "no zstd")
    def test_compressed(self):
        self.branched(packed=True)
        self.check_branched()

    @unittest.skipIf(tf.zstd is None, "no zstd")
    def test_both_copies_count_once(self):
        self.branched()
        self.branched(packed=True)
        self.assertEqual(len(tf._codex_session_files()), 3)
        self.check_branched()

    @unittest.skipIf(tf.zstd is None, "no zstd")
    def test_damaged_file_is_skipped(self):
        self.branched()
        (self.root / f"rollout-2026-12-30T10-00-00-{A[:-1]}0.jsonl.zst").write_bytes(b"not zstd")
        self.check_branched()

    def test_without_zstd_the_rest_still_loads(self):
        self.branched()
        (self.root / f"rollout-2026-12-30T10-00-00-{A[:-1]}0.jsonl.zst").write_bytes(b"x")
        with mock.patch.object(tf, "zstd", None), mock.patch("sys.stderr"):
            self.assertEqual(len(self.nodes()[0]), 5)


class ClaudeCase(unittest.TestCase):
    def test_folder_names(self):
        self.assertEqual(tf.slug_for("/Users/me/my_app"), "-Users-me-my-app")
        self.assertEqual(tf.slug_for("/w/pro.j 项目_a/"), "-w-pro-j----a")
        self.assertEqual(tf.slug_for("/w/é😀z"), "-w----z")

    def test_long_folder_name_ends_in_a_hash(self):
        # The folder Claude Code 2.1.358 made for this path.
        path = ("/private/tmp/claude-501/s/733161749867/scratchpad/clis/lab/long/"
                + "/".join(["x" * 60] * 4) + "/é😀z")
        slug = tf.slug_for(path)
        self.assertEqual(len(slug), 207)
        self.assertTrue(slug.endswith("-4n6f1v"))

    def test_rewound_session_lands_on_its_last_message(self):
        def row(u, parent, kind, text, **more):
            return {"uuid": u, "parentUuid": parent, "type": kind, "sessionId": "s",
                    "message": {"role": kind, "content": text}, **more}
        rows = [row("u1", None, "user", "p1"), row("a1", "u1", "assistant", "re p1"),
                row("u2", "a1", "user", "p2"), row("a2", "u2", "assistant", "re p2"),
                row("u3", "a1", "user", "n2"),
                row("m", "u3", "user", "a caveat nobody typed", isMeta=True),
                row("t", "u3", "user", "<task-notification>x", promptSource="system"),
                row("a3", "u3", "assistant", "re n2"),
                {"type": "last-prompt", "sessionId": "s", "explicit": True,
                 "leafUuid": "00000000-0000-0000-0000-000000000000"}]
        with tempfile.TemporaryDirectory() as d:
            Path(d, "s.jsonl").write_text("\n".join(map(json.dumps, rows)))
            nodes, native = tf.build_nodes(*tf.load_project(Path(d)))
        self.assertEqual({u: n["parent"] for u, n in nodes.items()}, {"u1": None, "u2": "u1", "u3": "u1"})
        self.assertEqual(native, {"u3"})


if __name__ == "__main__":
    unittest.main()
