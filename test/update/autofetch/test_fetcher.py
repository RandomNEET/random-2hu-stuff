import csv
import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote

import requests

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "update" / "autofetch"))

from importlib import import_module

import fetcher
import processor
import upload

parse_time_range = import_module("time-range").parse_time_range


class FetcherTests(unittest.TestCase):
    def test_request_timeout_is_forwarded(self):
        class Response:
            text = "rss"

            def raise_for_status(self):
                pass

            def json(self):
                return {"code": 0, "data": []}

        class Session:
            def __init__(self):
                self.timeouts = []

            def get(self, url, **kwargs):
                self.timeouts.append(kwargs["timeout"])
                return Response()

        session = Session()
        self.assertEqual(
            fetcher.fetch_rss("https://rsshub.test", "123", session, 8), "rss"
        )
        self.assertEqual(
            fetcher.fetch_video_tags(
                "https://www.bilibili.com/video/BV1Ab411c7mD", session, 12
            ),
            [],
        )
        self.assertEqual(session.timeouts, [8, 12])

    def test_parse_time_range(self):
        self.assertEqual(parse_time_range("today"), "today")
        self.assertEqual(parse_time_range("all"), "all")
        self.assertEqual(parse_time_range("20260914"), "20260914")
        self.assertEqual(parse_time_range("7"), 7)

    def test_time_range_cli_is_shared_by_processor_and_upload(self):
        self.assertEqual(
            processor.parse_args(["--time-range", "today"]).time_range, "today"
        )
        upload_args = upload.parse_args(["--dry-run", "--time-range", "today"])
        self.assertTrue(upload_args.dry_run)
        self.assertEqual(upload_args.time_range, "today")

    def test_two_days_uses_calendar_dates(self):
        now = datetime(2026, 9, 14, 0, 5, tzinfo=fetcher.TZ_BEIJING)
        previous_day = datetime(2026, 9, 12, 16, 1, tzinfo=timezone.utc)
        two_days_ago = datetime(2026, 9, 11, 15, 59, tzinfo=timezone.utc)

        self.assertTrue(fetcher.is_within_range(previous_day, 2, now))
        self.assertFalse(fetcher.is_within_range(two_days_ago, 2, now))

    def test_retry_session_configuration(self):
        session = fetcher.create_retry_session(retries=3, backoff_factor=0.5)
        retry = session.get_adapter("https://").max_retries
        self.assertEqual(retry.total, 3)
        self.assertEqual(retry.connect, 3)
        self.assertEqual(retry.read, 3)
        self.assertEqual(retry.status, 3)
        self.assertEqual(retry.backoff_factor, 0.5)
        self.assertIn(503, retry.status_forcelist)
        session.close()

    def test_state_round_trip_and_csv_merge(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            state_path = root / "state" / "fetcher.json"
            state = {"version": 1, "users": {"123": {"seen_bvids": ["BV1"]}}}
            fetcher.save_state(state_path, state)
            self.assertEqual(fetcher.load_state(state_path), state)
            self.assertFalse(state_path.with_suffix(".json.tmp").exists())

            csv_path = root / "author-20260914.csv"
            old_row = [
                "author",
                "source",
                "old",
                "https://www.bilibili.com/video/BV1Ab411c7mD",
                "1",
            ]
            with open(csv_path, "w", newline="", encoding="utf-8-sig") as f:
                csv.writer(f).writerow(old_row)
            new_rows = [
                {
                    "title": "duplicate",
                    "link": "https://www.bilibili.com/video/BV1Ab411c7mD",
                    "translation_status": 1,
                },
                {
                    "title": "new",
                    "link": "https://www.bilibili.com/video/BV1Q541167Qg",
                    "translation_status": 1,
                },
            ]

            self.assertEqual(fetcher.update_csv(csv_path, new_rows), (1, 2))
            with open(csv_path, "r", newline="", encoding="utf-8-sig") as f:
                rows = list(csv.reader(f))
            self.assertEqual(rows[0], old_row)
            self.assertEqual(
                rows[1][2:4],
                ["new", "https://www.bilibili.com/video/BV1Q541167Qg"],
            )
            self.assertEqual(
                fetcher.load_existing_bvids(root),
                {"BV1Ab411c7mD", "BV1Q541167Qg"},
            )

    def test_fetch_rss_passes_access_key_only_when_provided(self):
        class Response:
            text = "rss"

            def raise_for_status(self):
                pass

        class Session:
            def __init__(self):
                self.calls = []

            def get(self, url, **kwargs):
                self.calls.append((url, kwargs))
                return Response()

        session = Session()
        fetcher.fetch_rss("https://rsshub.test/", "123", session, 8, access_key=None)
        fetcher.fetch_rss("https://rsshub.test/", "123", session, 8, access_key="")
        secret = "my+secret/key="
        fetcher.fetch_rss("https://rsshub.test/", "123", session, 8, access_key=secret)

        self.assertNotIn("params", session.calls[0][1])
        self.assertNotIn("params", session.calls[1][1])
        self.assertEqual(
            session.calls[2][0], "https://rsshub.test/bilibili/user/video/123"
        )
        self.assertEqual(session.calls[2][1]["params"], {"key": secret})

    def test_main_reads_rsshub_access_key_from_dotenv_and_env_precedence(self):
        rss_xml = "<rss><channel><title>author</title></channel></rss>"
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "config").mkdir()
            (root / "config" / "fetcher.jsonc").write_text(
                '{"baseurl": "https://rsshub.test", "users": ["123"]}',
                encoding="utf-8",
            )
            (root / "config" / ".env").write_text(
                "RSSHUB_ACCESS_KEY=from-dotenv\n", encoding="utf-8"
            )

            with patch.dict(os.environ, {}, clear=True), patch.object(
                fetcher, "__file__", str(root / "fetcher.py")
            ), patch.object(fetcher, "fetch_rss", return_value=rss_xml) as fetch_mock:
                fetcher.main([])
                self.assertEqual(
                    fetch_mock.call_args.kwargs["access_key"], "from-dotenv"
                )

            with patch.dict(
                os.environ, {"RSSHUB_ACCESS_KEY": "from-env"}, clear=True
            ), patch.object(
                fetcher, "__file__", str(root / "fetcher.py")
            ), patch.object(
                fetcher, "fetch_rss", return_value=rss_xml
            ) as fetch_mock:
                fetcher.main([])
                self.assertEqual(fetch_mock.call_args.kwargs["access_key"], "from-env")

    def test_rss_error_output_redacts_access_key(self):
        secret = "my+secret/key="
        encoded = quote(secret, safe="")
        sanitized = fetcher.sanitize_error(
            f"403 for https://rsshub.test/u?key={encoded}&code=abc123 raw={secret}",
            secret,
        )
        self.assertNotIn(secret, sanitized)
        self.assertNotIn(encoded, sanitized)
        self.assertNotIn("abc123", sanitized)
        self.assertIn("key=[REDACTED]", sanitized)
        self.assertIn("code=[REDACTED]", sanitized)
        self.assertIn("raw=[REDACTED]", sanitized)

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "config").mkdir()
            (root / "config" / "fetcher.jsonc").write_text(
                '{"baseurl": "https://rsshub.test", "users": ["123"]}',
                encoding="utf-8",
            )
            (root / "config" / ".env").write_text(
                f"RSSHUB_ACCESS_KEY={secret}\n", encoding="utf-8"
            )
            output = io.StringIO()
            err = requests.HTTPError(
                f"403 Client Error for url: https://rsshub.test/bilibili/user/video/123?key={encoded} ({secret})"
            )
            with patch.dict(os.environ, {}, clear=True), patch.object(
                fetcher, "__file__", str(root / "fetcher.py")
            ), patch.object(fetcher, "fetch_rss", side_effect=err), redirect_stdout(
                output
            ):
                fetcher.main([])
            text = output.getvalue()
            self.assertIn("[REDACTED]", text)
            self.assertNotIn(secret, text)
            self.assertNotIn(encoded, text)


if __name__ == "__main__":
    unittest.main()
