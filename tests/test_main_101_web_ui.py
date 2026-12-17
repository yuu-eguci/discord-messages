import asyncio
import contextlib
import sys
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

from discord.utils import time_snowflake
from fastapi.testclient import TestClient

import main_101_web_ui
from fetch_positions import FetchPositionError


class FetchPositionEndpointTests(unittest.TestCase):
    def test_returns_the_utc_date_for_the_selected_channel_and_user(self) -> None:
        client = TestClient(main_101_web_ui.app, base_url="http://localhost:8000")
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "fetch_positions.json"
            with mock.patch.object(main_101_web_ui.fetch_positions, "STATE_PATH", state):
                self.assertEqual(client.get("/api/fetch-position?channel_id=1").json(), {"date": None})
                self.assertFalse(state.exists())

                all_position = time_snowflake(datetime(2026, 1, 1, 23, 30, tzinfo=UTC))
                user_position = time_snowflake(datetime(2026, 1, 2, tzinfo=UTC))
                main_101_web_ui.fetch_positions.save_positions(
                    state, {"1:all": str(all_position), "1:2": str(user_position)}
                )

                for query, date in (
                    ("channel_id=1", "2026-01-01"),
                    ("channel_id=1&user_id=2", "2026-01-02"),
                    ("channel_id=2", None),
                    ("channel_id=1&user_id=3", None),
                ):
                    with self.subTest(query=query):
                        response = client.get(f"/api/fetch-position?{query}")
                        self.assertEqual(response.status_code, 200)
                        self.assertEqual(response.json(), {"date": date})

                state.write_text("broken", encoding="utf-8")
                self.assertEqual(client.get("/api/fetch-position?channel_id=1").status_code, 500)


class TrustedHostTests(unittest.TestCase):
    def test_rejects_unknown_host_header(self) -> None:
        # DNS rebinding で別ドメイン経由のアクセスが来たケース。
        client = TestClient(main_101_web_ui.app, base_url="http://evil.example")

        response = client.get("/api/defaults")

        self.assertEqual(response.status_code, 400)

    def test_accepts_localhost_and_loopback_with_any_port(self) -> None:
        for base_url in ("http://localhost:8000", "http://127.0.0.1:8080"):
            with self.subTest(base_url=base_url):
                client = TestClient(main_101_web_ui.app, base_url=base_url)

                response = client.get("/")

                self.assertEqual(response.status_code, 200)


class CrossOriginPostTests(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(main_101_web_ui.app, base_url="http://localhost:8080")
        patcher = mock.patch.object(main_101_web_ui, "_server", mock.Mock(should_exit=False))
        self.server = patcher.start()
        self.addCleanup(patcher.stop)

    def test_rejects_post_from_another_origin(self) -> None:
        response = self.client.post("/api/shutdown", headers={"Origin": "http://evil.example"})

        self.assertEqual(response.status_code, 403)
        self.assertFalse(self.server.should_exit)

    def test_accepts_post_from_same_origin_or_without_origin(self) -> None:
        for headers in ({"Origin": "http://localhost:8080"}, {}):
            with self.subTest(headers=headers):
                response = self.client.post("/api/shutdown", headers=headers)

                self.assertEqual(response.status_code, 200)

        self.assertTrue(self.server.should_exit)


class RunRequestTests(unittest.TestCase):
    def test_requires_only_bot_token_and_channel_id(self) -> None:
        request = main_101_web_ui.RunRequest(discord_bot_token="token", discord_channel_id=1)

        self.assertEqual(request.discord_channel_id, 1)

    def test_rejects_missing_bot_token_unless_dry_run(self) -> None:
        with self.assertRaises(ValueError):
            main_101_web_ui.RunRequest(discord_channel_id=1)

        self.assertTrue(main_101_web_ui.RunRequest(dry_run=True).dry_run)


class BuildCommandsTests(unittest.TestCase):
    def test_passes_bot_token_by_environment_not_by_argument(self) -> None:
        request = main_101_web_ui.RunRequest(
            discord_bot_token="secret-token",
            discord_channel_id=1,
            discord_user_id=2,
            date_from="2026-01-01",
            limit=3,
            format="fancyhtml",
        )

        commands = main_101_web_ui._build_commands(request)
        env = main_101_web_ui._build_env(request)

        for _, command in commands:
            self.assertNotIn("secret-token", command)
        self.assertEqual(env["DISCORD_BOT_TOKEN"], "secret-token")
        self.assertEqual(
            commands[0][1][1:],
            [
                main_101_web_ui.SCRIPT_001,
                "--discord-channel-id",
                "1",
                "--discord-user-id",
                "2",
                "--date-from",
                "2026-01-01",
                "--limit",
                "3",
            ],
        )
        self.assertEqual(commands[2][1][-2:], ["--format", "fancyhtml"])
        self.assertNotIn("--since-saved", commands[0][1])

    def test_since_saved_uses_run_bound_paths(self) -> None:
        request = main_101_web_ui.RunRequest(
            discord_bot_token="t", discord_channel_id=1, discord_user_id=2, since_saved=True
        )

        commands = [command[1:] for _, command in main_101_web_ui._build_commands(request, run_id="r1")]

        self.assertEqual(
            commands,
            [
                [
                    main_101_web_ui.SCRIPT_001,
                    "--discord-channel-id",
                    "1",
                    "--discord-user-id",
                    "2",
                    "--since-saved",
                    "--run-id",
                    "r1",
                ],
                [
                    main_101_web_ui.SCRIPT_002,
                    "--input",
                    "output/runs/r1/main_001_discord_to_jsonl.jsonl",
                    "--output",
                    "runs/r1/main_002_rawjsonl_to_parsedjsonl.jsonl",
                ],
                [
                    main_101_web_ui.SCRIPT_003,
                    "--run-id",
                    "r1",
                ],
            ],
        )

    def test_run_id_for_real_anki_runs_even_without_checkbox(self) -> None:
        def request(**kwargs: object) -> main_101_web_ui.RunRequest:
            return main_101_web_ui.RunRequest(discord_bot_token="t", discord_channel_id=1, **kwargs)

        self.assertIsNotNone(main_101_web_ui._new_run_id_for(request()))
        self.assertIsNone(main_101_web_ui._new_run_id_for(request(format="fancyhtml")))
        self.assertIsNone(main_101_web_ui._new_run_id_for(request(since_saved=True, dry_run=True)))
        self.assertIsNotNone(main_101_web_ui._new_run_id_for(request(since_saved=True)))

    def test_unchecked_anki_run_records_position_without_resuming(self) -> None:
        request = main_101_web_ui.RunRequest(discord_bot_token="t", discord_channel_id=1, date_from="2026-01-02")

        commands = main_101_web_ui._build_commands(request, run_id="r1")

        self.assertNotIn("--since-saved", commands[0][1])
        self.assertEqual(commands[0][1][-4:], ["--date-from", "2026-01-02", "--run-id", "r1"])


class RunJobTests(unittest.IsolatedAsyncioTestCase):
    async def _events(self, run_id: str | None, *, fail: bool) -> list[dict[str, object]]:
        queue: asyncio.Queue = asyncio.Queue()
        request = main_101_web_ui.RunRequest(discord_bot_token="t", discord_channel_id=1, since_saved=True)
        run_real = mock.AsyncMock(side_effect=RuntimeError("boom") if fail else None)
        summary = main_101_web_ui.fetch_positions.RunSummary(anki_rows=3, advances=False)
        # 失敗時の logger.exception はテスト出力に流さず、出たことだけ確認します。
        logs = self.assertLogs(main_101_web_ui.logger, "ERROR") if fail else contextlib.nullcontext()
        with (
            mock.patch.object(main_101_web_ui, "_run_real", run_real),
            mock.patch.object(main_101_web_ui.fetch_positions, "summarize_run", return_value=summary) as summarize,
            logs,
        ):
            await main_101_web_ui._run_job(request, queue, run_id)
        if run_id is not None and not fail:
            summarize.assert_called_once_with(main_101_web_ui.fetch_positions.RUNS_DIR / run_id)
        return [queue.get_nowait() for _ in range(queue.qsize())]

    async def test_done_event_reports_rows_and_advance_only_for_successful_tracked_run(self) -> None:
        self.assertEqual(
            await self._events("r1", fail=False),
            [{"type": "done", "run_id": "r1", "anki_rows": 3, "advances": False}],
        )
        self.assertEqual(await self._events(None, fail=False), [{"type": "done", "run_id": None}])
        self.assertEqual(await self._events("r1", fail=True), [{"type": "error", "message": "boom"}])


class DownloadEndpointTests(unittest.TestCase):
    def setUp(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.runs_dir = Path(temp_dir.name) / "runs"
        (self.runs_dir / "r1").mkdir(parents=True)
        (self.runs_dir / "r1" / main_101_web_ui.fetch_positions.ANKI_OUTPUT_NAME).write_text("a\tb\tdiscord\n")
        (self.runs_dir / "r1" / main_101_web_ui.fetch_positions.PENDING_NAME).write_text("{}")
        patcher = mock.patch.object(main_101_web_ui.fetch_positions, "RUNS_DIR", self.runs_dir)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = TestClient(main_101_web_ui.app, base_url="http://localhost:8000")

    def test_downloads_only_anki_file_of_given_run(self) -> None:
        response = self.client.get("/api/runs/r1/anki")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.text, "a\tb\tdiscord\n")
        self.assertIn('filename="discord-anki-r1.txt"', response.headers["content-disposition"])

    def test_rejects_unknown_or_unsafe_run_and_other_files(self) -> None:
        for path in (
            "/api/runs/r2/anki",
            "/api/runs/r.1/anki",
            "/api/runs/..%2Fr1/anki",
            f"/api/runs/r1/{main_101_web_ui.fetch_positions.PENDING_NAME}",
        ):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 404)

    def test_rejects_symlinked_anki_file(self) -> None:
        run_dir = self.runs_dir / "linked"
        run_dir.mkdir()
        (run_dir / main_101_web_ui.fetch_positions.ANKI_OUTPUT_NAME).symlink_to(
            self.runs_dir / "r1" / main_101_web_ui.fetch_positions.PENDING_NAME
        )

        self.assertEqual(self.client.get("/api/runs/linked/anki").status_code, 404)


class ConfirmEndpointTests(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(main_101_web_ui.app, base_url="http://localhost:8000")

    def test_confirms_given_run(self) -> None:
        with mock.patch.object(main_101_web_ui.fetch_positions, "confirm_run_id", return_value="30") as confirm:
            response = self.client.post("/api/confirm", json={"run_id": "r1"})

        confirm.assert_called_once_with("r1")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"position": "30"})

    def test_reports_rejected_confirmation(self) -> None:
        error = FetchPositionError("先に確定された")
        with mock.patch.object(main_101_web_ui.fetch_positions, "confirm_run_id", side_effect=error):
            response = self.client.post("/api/confirm", json={"run_id": "r1"})

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json(), {"detail": "先に確定された"})

    def test_rejects_cross_origin_confirmation(self) -> None:
        with mock.patch.object(main_101_web_ui.fetch_positions, "confirm_run_id") as confirm:
            response = self.client.post("/api/confirm", json={"run_id": "r1"}, headers={"Origin": "http://evil.example"})

        self.assertEqual(response.status_code, 403)
        confirm.assert_not_called()


class RunScriptTests(unittest.IsolatedAsyncioTestCase):
    async def test_streams_output_with_given_environment(self) -> None:
        queue: asyncio.Queue = asyncio.Queue()
        command = [sys.executable, "-c", "import os; print(os.environ['DISCORD_BOT_TOKEN'] == 'secret-token')"]

        await main_101_web_ui._run_script(queue, 1, "fake.py", command, {"DISCORD_BOT_TOKEN": "secret-token"})

        events = [queue.get_nowait() for _ in range(queue.qsize())]
        self.assertEqual(
            events,
            [
                {"type": "step_start", "step": 1, "script": "fake.py"},
                {"type": "log", "step": 1, "line": "True"},
                {"type": "step_end", "step": 1, "script": "fake.py"},
            ],
        )

    async def test_raises_when_script_fails(self) -> None:
        queue: asyncio.Queue = asyncio.Queue()

        with self.assertRaises(RuntimeError):
            await main_101_web_ui._run_script(queue, 1, "fake.py", [sys.executable, "-c", "raise SystemExit(3)"], {})


if __name__ == "__main__":
    unittest.main()
