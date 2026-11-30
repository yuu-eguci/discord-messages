import contextlib
import io
import json
import os
import tempfile
import unittest
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import fetch_positions
from fetch_positions import FetchPositionError, load_positions, save_positions
from main_001_discord_to_jsonl import (
    _parse_date_from,
    export_and_prepare,
    export_messages,
    parse_args,
    prepare_tracked_run,
)


class FakeChannel:
    """
    discord の channel の代わりです。 history() に渡された引数を覚えておき、合成メッセージを返します。
    """

    def __init__(self, messages: list[SimpleNamespace]) -> None:
        self.messages = messages
        self.history_kwargs: dict[str, object] = {}

    async def history(self, **kwargs: object) -> AsyncIterator[SimpleNamespace]:
        self.history_kwargs = kwargs
        for message in self.messages:
            yield message


def _message(message_id: int, author_id: int, content: str) -> SimpleNamespace:
    return SimpleNamespace(
        id=message_id,
        author=SimpleNamespace(id=author_id),
        created_at=datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC),
        content=content,
    )


class ParseArgsTests(unittest.TestCase):
    def test_uses_bot_token_from_argument(self) -> None:
        with mock.patch.dict(os.environ, {"DISCORD_BOT_TOKEN": "env-token"}):
            args = parse_args(["--discord-bot-token", "arg-token", "--discord-channel-id", "1"])

        self.assertEqual(args.discord_bot_token, "arg-token")
        self.assertEqual(args.discord_channel_id, 1)

    def test_falls_back_to_bot_token_from_environment(self) -> None:
        with mock.patch.dict(os.environ, {"DISCORD_BOT_TOKEN": "env-token"}):
            args = parse_args(["--discord-channel-id", "1"])

        self.assertEqual(args.discord_bot_token, "env-token")

    def test_errors_when_bot_token_is_missing(self) -> None:
        with (
            mock.patch.dict(os.environ, {}, clear=True),
            contextlib.redirect_stderr(io.StringIO()) as stderr,
            self.assertRaises(SystemExit),
        ):
            parse_args(["--discord-channel-id", "1"])

        self.assertIn("DISCORD_BOT_TOKEN", stderr.getvalue())

    def test_run_id_does_not_enable_since_saved(self) -> None:
        args = parse_args(["--discord-bot-token", "t", "--discord-channel-id", "1"])
        self.assertFalse(args.since_saved)

        args = parse_args(["--discord-bot-token", "t", "--discord-channel-id", "1", "--run-id", "x"])
        self.assertFalse(args.since_saved)
        self.assertEqual(args.run_id, "x")

    def test_since_saved_rejects_an_output_outside_the_run_directory(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            parse_args(["--discord-bot-token", "t", "--discord-channel-id", "1", "--since-saved", "--output", "/x"])

    def test_rejects_removed_unused_arguments(self) -> None:
        for removed in ("--discord-application-id", "--discord-public-key"):
            with (
                self.subTest(removed=removed),
                contextlib.redirect_stderr(io.StringIO()),
                self.assertRaises(SystemExit),
            ):
                parse_args(["--discord-bot-token", "t", "--discord-channel-id", "1", removed, "x"])


class ParseDateFromTests(unittest.TestCase):
    def test_converts_date_to_utc_midnight(self) -> None:
        self.assertEqual(_parse_date_from("2026-01-02"), datetime(2026, 1, 2, tzinfo=UTC))

    def test_returns_none_when_not_given(self) -> None:
        self.assertIsNone(_parse_date_from(None))


class ExportMessagesTests(unittest.IsolatedAsyncioTestCase):
    async def test_writes_messages_as_jsonl_oldest_first(self) -> None:
        channel = FakeChannel([_message(1, 10, "- 見出し\n    - 子"), _message(2, 20, "two")])
        after = datetime(2026, 1, 1, tzinfo=UTC)

        with tempfile.TemporaryDirectory() as temp_dir:
            output_path = Path(temp_dir) / "out.jsonl"
            await export_messages(channel, output_path, limit=5, after=after, user_id=None)
            lines = output_path.read_text(encoding="utf-8").splitlines()

        self.assertEqual(channel.history_kwargs, {"limit": 5, "after": after, "oldest_first": True})
        self.assertEqual(
            [json.loads(line) for line in lines],
            [
                {
                    "message_id": 1,
                    "author_id": 10,
                    "created_at": "2026-01-02T03:04:05+00:00",
                    "content": "- 見出し\n    - 子",
                },
                {"message_id": 2, "author_id": 20, "created_at": "2026-01-02T03:04:05+00:00", "content": "two"},
            ],
        )
        # 日本語はエスケープせずそのまま書きます。
        self.assertIn("見出し", lines[0])

    async def test_keeps_only_messages_from_given_user(self) -> None:
        channel = FakeChannel([_message(1, 10, "a"), _message(2, 20, "b"), _message(3, 10, "c")])

        with tempfile.TemporaryDirectory() as temp_dir:
            output_path = Path(temp_dir) / "out.jsonl"
            await export_messages(channel, output_path, limit=None, after=None, user_id=10)
            records = [json.loads(line) for line in output_path.read_text(encoding="utf-8").splitlines()]

        self.assertEqual([record["message_id"] for record in records], [1, 3])

    async def test_returns_last_scanned_id_including_messages_filtered_out(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            output_path = Path(temp_dir) / "out.jsonl"
            channel = FakeChannel([_message(1, 10, "a"), _message(2, 20, "b")])
            last = await export_messages(channel, output_path, limit=None, after=None, user_id=10)
            empty = await export_messages(FakeChannel([]), output_path, limit=None, after=None, user_id=10)

        self.assertEqual(last, 2)
        self.assertIsNone(empty)


class SinceSavedTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.root = Path(temp_dir.name)
        self.state_path = self.root / "fetch_positions.json"
        self.state_path.write_text("{}\n", encoding="utf-8")
        self.runs_dir = self.root / "runs"

    def _prepare(self, *extra: str) -> tuple[object, fetch_positions.PendingTarget]:
        args = parse_args(
            ["--discord-bot-token", "t", "--discord-channel-id", "1", "--discord-user-id", "2", "--since-saved", *extra]
        )
        return prepare_tracked_run(args, state_path=self.state_path, runs_dir=self.runs_dir)

    def test_initial_run_uses_optional_date_or_full_history(self) -> None:
        after, target = self._prepare("--run-id", "a")
        self.assertIsNone(after)
        self.assertEqual(target, fetch_positions.PendingTarget(run_dir=self.runs_dir / "a", key="1:2", base=None))
        self.assertTrue(target.run_dir.is_dir())

        after, _ = self._prepare("--run-id", "b", "--date-from", "2026-01-02")
        self.assertEqual(after, datetime(2026, 1, 2, tzinfo=UTC))

    def test_initializes_missing_state_using_the_requested_date(self) -> None:
        self.state_path = self.root / "state" / "fetch_positions.json"

        after, target = self._prepare("--run-id", "a", "--date-from", "2026-01-02")

        self.assertEqual(load_positions(self.state_path), {})
        self.assertIsNone(target.base)
        self.assertEqual(after, datetime(2026, 1, 2, tzinfo=UTC))

    def test_saved_run_reads_strictly_after_saved_id(self) -> None:
        save_positions(self.state_path, {"1:2": "30", "1:all": "99"})

        after, target = self._prepare("--run-id", "a")

        self.assertEqual(after.id, 30)
        self.assertEqual(target.base, "30")

    def test_tracked_run_can_use_a_manual_date_with_a_saved_position(self) -> None:
        save_positions(self.state_path, {"1:2": "30"})
        args = parse_args([
            "--discord-bot-token", "t", "--discord-channel-id", "1", "--discord-user-id", "2",
            "--run-id", "a", "--date-from", "2026-01-02",
        ])

        after, target = prepare_tracked_run(args, state_path=self.state_path, runs_dir=self.runs_dir)

        self.assertEqual(after, datetime(2026, 1, 2, tzinfo=UTC))
        self.assertEqual(target.base, "30")

    def test_rejects_date_when_position_is_saved(self) -> None:
        save_positions(self.state_path, {"1:2": "30"})

        with self.assertRaises(FetchPositionError):
            self._prepare("--run-id", "a", "--date-from", "2026-01-02")

        self.assertFalse((self.runs_dir / "a").exists())

    def test_rejects_existing_run_dir_unsafe_run_id_and_malformed_state(self) -> None:
        self._prepare("--run-id", "a")
        with self.assertRaises(FetchPositionError):
            self._prepare("--run-id", "a")
        with self.assertRaises(FetchPositionError):
            self._prepare("--run-id", "../a")

        self.state_path.write_text("{", encoding="utf-8")
        with self.assertRaises(FetchPositionError):
            self._prepare("--run-id", "b")

    async def test_export_prepares_pending_position_that_can_be_confirmed(self) -> None:
        _, target = self._prepare("--run-id", "a")
        output_path = target.run_dir / "out.jsonl"

        await export_and_prepare(
            FakeChannel([_message(5, 2, "a"), _message(6, 9, "b")]),
            output_path,
            target,
            limit=None,
            after=None,
            user_id=2,
        )

        self.assertEqual(len(output_path.read_text(encoding="utf-8").splitlines()), 1)
        (target.run_dir / fetch_positions.ANKI_OUTPUT_NAME).touch()
        fetch_positions.confirm_run(target.run_dir, self.state_path, self.root / "lock")
        self.assertEqual(load_positions(self.state_path), {"1:2": "6"})


if __name__ == "__main__":
    unittest.main()
