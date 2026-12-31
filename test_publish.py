"""実際の Git を使って2台の同期を確認する。通信先は一時ディレクトリのみ。"""
import datetime as dt
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import update


def git(root, *args):
    return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True,
                          encoding="utf-8").stdout.strip()


class PublishTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        git(base, "init", "--bare", "-b", "main", "remote")
        self.root = base / "pc1"
        self.other = base / "pc2"
        self.out = self.root / "docs/data/usage.json"
        self.mine = self.root / "docs/data/pcs/a.json"
        self.day = dt.date.today().isoformat()
        self.cfg = {"plans": {}, "usd_jpy": 150}
        for folder in [self.root, self.other]:
            git(base, "clone", "remote", folder.name)
            git(folder, "config", "user.name", "Test")
            git(folder, "config", "user.email", "test@example.invalid")
            git(folder, "config", "commit.gpgsign", "false")
            if folder == self.root:
                (folder / ".gitattributes").write_text("docs/data/usage.json merge=keepours\n")
                update.save_json(self.out, {"daily": []})
                git(folder, "add", ".")
                git(folder, "commit", "-m", "start")
                git(folder, "push", "-u", "origin", "main")
        state = patch.multiple(update, ROOT=self.root, OUT=self.out, PCS_DIR=self.mine.parent,
                               RESTORE=self.root / "restore.json", STATE=base, LOG=base / "log")
        state.start()
        self.addCleanup(state.stop)
        update.save_json(self.mine, {"pc_id": "a", "daily": {self.day: {"codex_minutes": 2}}})
        update.regenerate(self.cfg, {})

    def publish(self):
        return update.publish(self.cfg, {}, self.mine)

    def test_index_lock(self):
        lock = self.root / ".git/index.lock"
        lock.touch()
        before = git(self.root, "rev-parse", "HEAD")
        with self.assertRaisesRegex(update.SyncError, "git add.*index.lock"):
            self.publish()
        self.assertTrue(lock.exists())
        self.assertEqual(before, git(self.root, "rev-parse", "HEAD"))
        self.assertTrue(self.mine.exists())
        lock.unlink()
        self.assertEqual(self.publish(), "push済み")

    def test_git_error_is_not_an_empty_diff(self):
        with patch.object(update, "git", side_effect=[
                subprocess.CompletedProcess([], 0), subprocess.CompletedProcess([], 128, "", "failed")]):
            with self.assertRaisesRegex(update.SyncError, "git diff"):
                update.commit_data(["docs/data/usage.json"])

    def test_changes_outside_own_files(self):
        extra = self.mine.with_name("other.json")
        extra.write_text("{}")
        git(self.root, "add", str(extra))
        self.assertIn("見送り", self.publish())
        self.assertEqual(git(self.root, "diff", "--cached", "--name-only"), "docs/data/pcs/other.json")

    def test_concurrent_updates(self):
        update.save_json(self.other / "docs/data/pcs/b.json",
                         {"pc_id": "b", "daily": {self.day: {"codex_minutes": 3}}})
        update.save_json(self.other / "docs/data/usage.json", {"daily": [{"codex_minutes": 3}]})
        git(self.other, "add", "docs/data")
        git(self.other, "commit", "-m", "pc2")
        git(self.other, "push")
        other_head = git(self.other, "rev-parse", "HEAD")
        self.assertEqual(self.publish(), "push済み")
        git(self.root, "merge-base", "--is-ancestor", other_head, "HEAD")
        data = json.loads(git(self.root, "show", "origin/main:docs/data/usage.json"))
        self.assertEqual(data["daily"][-1]["codex_minutes"], 5)
        self.assertEqual(len(data["pcs"]), 2)
        self.assertEqual(self.publish(), "変化なし")


if __name__ == "__main__":
    unittest.main()
