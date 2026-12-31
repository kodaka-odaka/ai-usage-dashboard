import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import update


DAY = "2026-12-24"


def recording(tokens, source="vscode"):
    """同じ日に依頼と応答が1回ずつある記録。"""
    events = [
        ("session_meta", {"source": source}),
        ("event_msg", {"type": "user_message"}),
        ("token_usage_record", {"usage": {"output_tokens": tokens}}),
    ]
    lines = []
    for i, (kind, payload) in enumerate(events):
        t = dt.datetime.fromisoformat(f"{DAY}T12:0{i}:00").astimezone()
        lines.append(json.dumps({"timestamp": t.isoformat(), "type": kind, "payload": payload}))
    return ("\n".join(lines) + "\n").encode()


class CodexTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        state = patch.multiple(update, STATE=self.root, LOG=self.root / "update.log")
        state.start()
        self.addCleanup(state.stop)
        self.sessions = self.root / "sessions" / "2026" / "12" / "24"
        self.sessions.mkdir(parents=True)

    def collect(self):
        return update.collect_codex({"codex_dir": str(self.root)})[DAY]

    def test_subagent(self):
        """親だけに時間と依頼を足し、サブエージェントのトークンも数える。"""
        (self.sessions / "parent.jsonl").write_bytes(recording(10, {"desktop": {}}))
        (self.sessions / "child.jsonl").write_bytes(recording(7, {"subagent": {"other": "review"}}))
        day = self.collect()
        self.assertEqual(day["codex_output"], 17)
        self.assertEqual(day["codex_prompts"], 1)
        self.assertEqual(day["codex_minutes"], 1)

    @unittest.skipUnless(update.zstd, "zstd が必要")
    def test_compress_and_archive(self):
        """同じ記録を圧縮・移動しても二重に数えず、追記分は拾う。"""
        plain = self.sessions / "rollout-a.jsonl"
        plain.write_bytes(recording(10))
        self.assertEqual(self.collect()["codex_output"], 10)
        compressed = plain.with_suffix(".jsonl.zst")
        compressed.write_bytes(update.zstd.compress(recording(15)))
        self.assertEqual(self.collect()["codex_output"], 10)
        plain.unlink()
        self.assertEqual(self.collect()["codex_output"], 15)
        archive = self.root / "archived_sessions"
        archive.mkdir()
        compressed.rename(archive / compressed.name)
        day = self.collect()
        self.assertEqual(day["codex_output"], 15)
        self.assertEqual(day["codex_prompts"], 1)
        self.assertEqual(day["codex_minutes"], 1)

    @unittest.skipUnless(update.zstd, "zstd が必要")
    def test_corrupt_recording(self):
        """壊れた圧縮ファイルの前回分を残し、新しい未圧縮の記録も集計する。"""
        compressed = self.sessions / "rollout-a.jsonl.zst"
        compressed.write_bytes(update.zstd.compress(recording(20)))
        self.assertEqual(self.collect()["codex_output"], 20)
        compressed.write_bytes(b"broken")
        (self.sessions / "rollout-b.jsonl").write_bytes(recording(7))
        day = self.collect()
        self.assertEqual(day["codex_output"], 27)
        self.assertEqual(day["codex_prompts"], 2)
        compressed.write_bytes(update.zstd.compress(recording(25)))
        self.assertEqual(self.collect()["codex_output"], 32)

    @patch.object(update, "zstd", None)
    def test_without_zstd(self):
        """圧縮対応がないPCでも、過去分と未圧縮の新しい記録を集計する。"""
        plain = self.sessions / "a.jsonl"
        plain.write_bytes(recording(10))
        self.collect()
        plain.rename(self.sessions / "a.jsonl.zst")
        (self.sessions / "b.jsonl").write_bytes(recording(7))
        self.assertEqual(self.collect()["codex_output"], 17)
        self.assertIn("backports.zstd", update.LOG.read_text(encoding="utf-8"))

    def test_codex_range(self):
        """応答のない依頼も期間に含め、セッションしかない日は除く。"""
        daily = {
            "2026-12-23": {"codex_sessions": 1},
            DAY: {"codex_responses": 1},
            "2026-12-25": {"codex_prompts": 1},
        }
        me = {"pc_id": "test", "pc_name": "Test"}
        pc = update.build_pc_file(me, {}, [], daily, {}, {})
        self.assertEqual(pc["codex"], {"from": DAY, "until": "2026-12-25"})

    def test_last_minutes_per_pc(self):
        """同じ日に2台で使っても、PC別の表示にはそれぞれの時間だけを使う。"""
        day = dt.date.today().isoformat()
        for name, minutes in (("A", 1.2), ("B", 3.4)):
            me = {"pc_id": name, "pc_name": name}
            daily = {day: {"codex_minutes": minutes}}
            pc = update.build_pc_file(me, {}, [], daily, {}, {})
            update.save_json(self.root / (name + ".json"), pc)
        with patch.multiple(update, PCS_DIR=self.root, RESTORE=self.root / "none"):
            data = update.merge_pcs({"plans": {}, "usd_jpy": 150}, {})
        self.assertEqual([p["codex_last_minutes"] for p in data["pcs"]], [1.2, 3.4])
        self.assertEqual(data["daily"][-1]["codex_minutes"], 4.6)


if __name__ == "__main__":
    unittest.main()
