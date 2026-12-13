"""Run with: python -m unittest discover -s test/update -v."""

import datetime
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[3]
SCRIPT = PROJECT / "update" / "scripts" / "dolt-push.sh"

FAKE_DOLT = """#!{python}
import json
import os
import re
import sys

log_path = os.environ["FAKE_DOLT_LOG"]
with open(log_path, "a", encoding="utf-8") as f:
    f.write(json.dumps({{"cwd": os.getcwd(), "args": sys.argv[1:]}}) + "\\n")

args = sys.argv[1:]
if not args:
    sys.exit(0)

cmd = args[0]
if cmd == "ls":
    tables = [t for t in os.environ.get("FAKE_DOLT_TABLES", "").split(",") if t]
    if tables:
        print("Tables in working set:")
        for t in tables:
            print(f"  {{t}}")
elif cmd == "sql":
    query = args[-1]
    if "information_schema.columns" in query:
        m = re.search(r"AND column_name = '([^']+)'", query)
        col = m.group(1) if m else ""
        cols = [c for c in os.environ.get("FAKE_DOLT_COLUMNS", "").split(",") if c]
        print("column_name")
        if col in cols:
            print(col)
elif cmd == "diff":
    print("diff --stat: authors +1, videos +1")
elif cmd == "status":
    print(os.environ.get("FAKE_DOLT_STATUS", "On branch main\\nnothing to commit, working tree clean"))
elif cmd == "log":
    n = 10
    if "-n" in args:
        idx = args.index("-n")
        if idx + 1 < len(args):
            n = int(args[idx + 1])
    commits = [line for line in os.environ.get("FAKE_DOLT_COMMITS", "").splitlines() if line]
    for line in commits[:n]:
        print(line)
elif cmd == "remote":
    print(os.environ.get("FAKE_DOLT_REMOTE", "origin\\thttps://doltremoteapi.dolthub.com/example/random-2hu-stuff (fetch)"))
"""


def make_sqlite_db(path):
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript("""
            CREATE TABLE authors (
                id INTEGER PRIMARY KEY,
                yt_name TEXT
            );
            CREATE TABLE videos (
                id INTEGER PRIMARY KEY,
                author INTEGER,
                original_name TEXT,
                original_thumbnail TEXT,
                original_duration INTEGER,
                repost_thumbnail TEXT,
                repost_duration INTEGER
            );
            INSERT INTO authors VALUES (1, 'tester');
            INSERT INTO videos VALUES (10, 1, 'video1', 'thumb1', 120, 'thumb2', 130);
            """)


class DoltPushTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root / "test.db"
        make_sqlite_db(self.db)

        self.dolt_dir = self.root / "dolt"
        (self.dolt_dir / ".dolt").mkdir(parents=True)
        (self.dolt_dir / ".dolt" / "sentinel").write_text("keep", encoding="utf-8")

        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        self.log_file = self.root / "dolt_calls.jsonl"
        fake_dolt = self.bin_dir / "dolt"
        fake_dolt.write_text(FAKE_DOLT.format(python=sys.executable), encoding="utf-8")
        fake_dolt.chmod(0o755)

        self.env = {
            **os.environ,
            "PROJECT_ROOT": str(self.root),
            "DOLT_DIR": str(self.dolt_dir),
            "DOLTHUB_REMOTE": "origin",
            "DOLT_BRANCH": "main",
            "PATH": str(self.bin_dir) + os.pathsep + os.environ["PATH"],
            "FAKE_DOLT_LOG": str(self.log_file),
            "FAKE_DOLT_TABLES": "videos",
            "FAKE_DOLT_COLUMNS": "id,original_thumbnail,repost_thumbnail",
            "FAKE_DOLT_COMMITS": (
                "\x1b[33maaa333\x1b[0m database update 20261213\n"
                "\x1b[33maaa222\x1b[0m database update 20261212\n"
                "\x1b[33maaa111\x1b[0m initial commit"
            ),
        }

    def run_cli(self, *args, env_overrides=None, stdin=subprocess.DEVNULL):
        env = dict(self.env)
        if env_overrides:
            env.update(env_overrides)
        return subprocess.run(
            ["bash", str(SCRIPT), *args],
            cwd=self.root,
            env=env,
            stdin=stdin,
            capture_output=True,
            text=True,
            check=False,
        )

    def read_calls(self):
        if not self.log_file.exists():
            return []
        return [
            json.loads(line)
            for line in self.log_file.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def test_help_prints_usage(self):
        for flag in ("-h", "--help"):
            result = self.run_cli(flag)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("--dry-run", result.stdout)
            self.assertIn("--undo", result.stdout)
            self.assertIn("--push", result.stdout)
        self.assertEqual(self.read_calls(), [])

    def test_publish_imports_migrates_and_pushes(self):
        result = self.run_cli(str(self.db))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

        calls = self.read_calls()
        arg_list = [c["args"] for c in calls]
        today = datetime.date.today().strftime("%Y%m%d")

        self.assertTrue(
            any(
                a[:2] == ["sql", "-q"] and "original_duration" in a[2] for a in arg_list
            )
        )
        self.assertTrue(
            any(a[:2] == ["sql", "-q"] and "repost_duration" in a[2] for a in arg_list)
        )
        self.assertTrue(
            any(
                a[:3] == ["table", "import", "-c"] and a[3] == "authors"
                for a in arg_list
            )
        )
        self.assertTrue(
            any(
                a[:3] == ["table", "import", "-r"] and a[3] == "videos"
                for a in arg_list
            )
        )
        self.assertIn(["diff", "--stat"], arg_list)
        self.assertIn(["add", "."], arg_list)
        self.assertIn(["commit", "-m", f"database update {today}"], arg_list)
        self.assertIn(["push", "origin", "main"], arg_list)

    def test_publish_dry_run_does_not_modify_repo_or_commit_or_push(self):
        (self.dolt_dir / ".doltcfg").mkdir()
        (self.dolt_dir / ".doltcfg" / "config.json").write_text("{}", encoding="utf-8")

        result = self.run_cli("--dry-run", str(self.db))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("[dry-run]", result.stdout)
        self.assertIn("dolt add .", result.stdout)
        self.assertIn("dolt commit -m", result.stdout)
        self.assertIn("dolt push", result.stdout)

        calls = self.read_calls()
        self.assertTrue(calls)
        real_dolt_resolved = str(self.dolt_dir.resolve())
        for call in calls:
            self.assertNotEqual(str(Path(call["cwd"]).resolve()), real_dolt_resolved)
            self.assertNotIn(call["args"][0], ("add", "commit", "push"))

        self.assertEqual(
            sorted(p.name for p in (self.dolt_dir / ".dolt").iterdir()), ["sentinel"]
        )
        self.assertEqual(
            (self.dolt_dir / ".dolt" / "sentinel").read_text(encoding="utf-8"), "keep"
        )

    def test_undo_dry_run_previews_commits_without_reset_or_push(self):
        res1 = self.run_cli("--undo", "--dry-run")
        self.assertEqual(res1.returncode, 0, res1.stdout + res1.stderr)
        self.assertIn("aaa333", res1.stdout)
        self.assertIn("aaa222", res1.stdout)
        self.assertIn('dolt reset --hard "HEAD~1"', res1.stdout)
        self.assertNotIn("dolt push --force", res1.stdout)

        self.log_file.unlink()
        res2 = self.run_cli("--undo", "2", "--push", "--dry-run")
        self.assertEqual(res2.returncode, 0, res2.stdout + res2.stderr)
        self.assertIn("aaa333", res2.stdout)
        self.assertIn("aaa222", res2.stdout)
        self.assertIn("aaa111", res2.stdout)
        self.assertIn('dolt reset --hard "HEAD~2"', res2.stdout)
        self.assertIn('dolt push --force "origin" "main"', res2.stdout)

        cmds = [c["args"][0] for c in self.read_calls()]
        self.assertNotIn("reset", cmds)
        self.assertNotIn("push", cmds)

    def test_undo_local_resets_without_push(self):
        res1 = self.run_cli("--undo", "-y")
        self.assertEqual(res1.returncode, 0, res1.stdout + res1.stderr)
        arg_list1 = [c["args"] for c in self.read_calls()]
        self.assertIn(["reset", "--hard", "HEAD~1"], arg_list1)
        self.assertFalse(any(a[0] == "push" for a in arg_list1))

        self.log_file.unlink()
        res2 = self.run_cli("--undo", "2", "-y")
        self.assertEqual(res2.returncode, 0, res2.stdout + res2.stderr)
        arg_list2 = [c["args"] for c in self.read_calls()]
        self.assertIn(["reset", "--hard", "HEAD~2"], arg_list2)
        self.assertFalse(any(a[0] == "push" for a in arg_list2))

    def test_undo_with_push_force_pushes_remote(self):
        result = self.run_cli("--undo", "--push", "-y")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        arg_list = [c["args"] for c in self.read_calls()]
        reset_idx = arg_list.index(["reset", "--hard", "HEAD~1"])
        push_idx = arg_list.index(["push", "--force", "origin", "main"])
        self.assertLess(reset_idx, push_idx)

    def test_undo_rejects_dirty_working_tree(self):
        result = self.run_cli(
            "--undo",
            "-y",
            env_overrides={
                "FAKE_DOLT_STATUS": "On branch main\nChanges not staged for commit:\n\tmodified: videos"
            },
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("未提交变更", result.stderr)
        cmds = [c["args"][0] for c in self.read_calls()]
        self.assertNotIn("reset", cmds)

    def test_undo_rejects_insufficient_history(self):
        result = self.run_cli(
            "--undo",
            "-y",
            env_overrides={"FAKE_DOLT_COMMITS": "aaa111 initial commit"},
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("历史 commit 数量不足", result.stderr)
        cmds = [c["args"][0] for c in self.read_calls()]
        self.assertNotIn("reset", cmds)

    def test_undo_requires_yes_in_non_interactive_mode(self):
        result = self.run_cli("--undo", stdin=subprocess.DEVNULL)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("--yes", result.stderr)
        cmds = [c["args"][0] for c in self.read_calls()]
        self.assertNotIn("reset", cmds)

    def test_invalid_cli_arguments(self):
        for bad_args in (
            ("--undo", "0"),
            ("--undo=abc",),
            ("--push",),
            ("--unknown-flag",),
        ):
            result = self.run_cli(*bad_args)
            self.assertNotEqual(
                result.returncode, 0, f"expected failure for {bad_args}"
            )
            self.assertEqual(self.read_calls(), [])
