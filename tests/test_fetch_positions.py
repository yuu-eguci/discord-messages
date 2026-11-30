import fcntl
import json
import tempfile
import threading
import unittest
from pathlib import Path

import fetch_positions
from fetch_positions import (
    FetchPositionError,
    confirm_run,
    load_positions,
    new_run_id,
    position_key,
    save_positions,
    summarize_run,
    validate_run_id,
    write_pending,
)


class FetchPositionsTestCase(unittest.TestCase):
    def setUp(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.root = Path(temp_dir.name)
        self.state_path = self.root / "state" / "fetch_positions.json"
        self.lock_path = self.root / "state" / "fetch_positions.lock"
        self.state_path.parent.mkdir()
        self.state_path.write_text("{}\n", encoding="utf-8")

    def _run_dir(self, name: str = "run-a") -> Path:
        run_dir = self.root / "runs" / name
        run_dir.mkdir(parents=True)
        (run_dir / fetch_positions.ANKI_OUTPUT_NAME).touch()
        return run_dir

    def _confirm(self, run_dir: Path) -> str | None:
        return confirm_run(run_dir, self.state_path, self.lock_path)


class PositionKeyTests(unittest.TestCase):
    def test_uses_all_when_no_user_filter(self) -> None:
        self.assertEqual(position_key(1, None), "1:all")
        self.assertEqual(position_key(1, 2), "1:2")


class RunIdTests(unittest.TestCase):
    def test_accepts_generated_run_id(self) -> None:
        run_id = new_run_id()

        self.assertEqual(validate_run_id(run_id), run_id)
        self.assertNotEqual(new_run_id(), run_id)

    def test_rejects_unsafe_run_id(self) -> None:
        for run_id in ("", "../x", "a/b", "a" * 65):
            with self.subTest(run_id=run_id), self.assertRaises(FetchPositionError):
                validate_run_id(run_id)


class LoadPositionsTests(FetchPositionsTestCase):
    def test_reads_empty_object_and_saved_positions(self) -> None:
        self.assertEqual(load_positions(self.state_path), {})

        save_positions(self.state_path, {"1:all": "10", "1:2": "20"})

        self.assertEqual(load_positions(self.state_path), {"1:all": "10", "1:2": "20"})
        self.assertEqual(json.loads(self.state_path.read_text(encoding="utf-8")), {"1:2": "20", "1:all": "10"})

    def test_fails_instead_of_starting_over_when_state_is_missing_or_malformed(self) -> None:
        cases = {
            "missing": None,
            "invalid json": "{",
            "not an object": "[]",
            "integer id": '{"1:all": 10}',
            "bad key": '{"Akane": "10"}',
            "bad id": '{"1:all": "abc"}',
        }
        for name, content in cases.items():
            with self.subTest(name=name):
                if content is None:
                    self.state_path.unlink(missing_ok=True)
                else:
                    self.state_path.write_text(content, encoding="utf-8")

                with self.assertRaises(FetchPositionError):
                    load_positions(self.state_path)


class SummarizeRunTests(FetchPositionsTestCase):
    def test_counts_anki_rows_separately_from_position_advance(self) -> None:
        cases = {
            "rows and advance": (
                "#separator:tab\n#html:true\n#title:b\ta\tdiscord\nb\tc\u2028d\tdiscord\n",
                30,
                (2, True),
            ),
            "rows without advance": ("#separator:tab\n#html:true\na\tb\tdiscord\n", None, (1, False)),
            "advance without rows": ("#separator:tab\n#html:true\n", 30, (0, True)),
            "neither": ("#separator:tab\n#html:true\n", None, (0, False)),
        }
        for name, (anki_text, scanned, expected) in cases.items():
            with self.subTest(name=name):
                run_dir = self._run_dir(name.replace(" ", "-"))
                (run_dir / fetch_positions.ANKI_OUTPUT_NAME).write_text(anki_text, encoding="utf-8")
                write_pending(run_dir, key="1:2", base=None, scanned=scanned)

                summary = summarize_run(run_dir)

                self.assertEqual((summary.anki_rows, summary.advances), expected)

    def test_rejects_run_without_pending_position(self) -> None:
        with self.assertRaises(FetchPositionError):
            summarize_run(self._run_dir())


class ConfirmRunTests(FetchPositionsTestCase):
    def test_does_not_move_saved_position_back_after_exporting_older_messages(self) -> None:
        save_positions(self.state_path, {"1:2": "30"})
        run_dir = self._run_dir()
        write_pending(run_dir, key="1:2", base="30", scanned=20)

        self.assertIsNone(self._confirm(run_dir))
        self.assertEqual(load_positions(self.state_path), {"1:2": "30"})

    def test_rejects_pending_position_before_anki_export_is_complete(self) -> None:
        run_dir = self._run_dir()
        write_pending(run_dir, key="1:2", base=None, scanned=30)
        (run_dir / fetch_positions.ANKI_OUTPUT_NAME).unlink()

        with self.assertRaises(FetchPositionError):
            self._confirm(run_dir)

        self.assertEqual(load_positions(self.state_path), {})

    def test_initial_confirm_saves_scanned_position_and_consumes_pending(self) -> None:
        run_dir = self._run_dir()
        write_pending(run_dir, key="1:2", base=None, scanned=30)

        self.assertEqual(self._confirm(run_dir), "30")

        self.assertEqual(load_positions(self.state_path), {"1:2": "30"})
        self.assertFalse((run_dir / fetch_positions.PENDING_NAME).exists())
        with self.assertRaises(FetchPositionError):
            self._confirm(run_dir)

    def test_keeps_other_keys_independent(self) -> None:
        save_positions(self.state_path, {"1:2": "30", "1:3": "5"})
        run_dir = self._run_dir()
        write_pending(run_dir, key="1:3", base="5", scanned=40)

        self._confirm(run_dir)

        self.assertEqual(load_positions(self.state_path), {"1:2": "30", "1:3": "40"})

    def test_rejects_batch_whose_base_was_already_moved_by_another_run(self) -> None:
        save_positions(self.state_path, {"1:2": "30"})
        first, second = self._run_dir("run-a"), self._run_dir("run-b")
        write_pending(first, key="1:2", base="30", scanned=40)
        write_pending(second, key="1:2", base="30", scanned=50)

        self._confirm(first)
        with self.assertRaises(FetchPositionError):
            self._confirm(second)

        self.assertEqual(load_positions(self.state_path), {"1:2": "40"})
        self.assertTrue((second / fetch_positions.PENDING_NAME).exists())

    def test_does_not_write_state_when_nothing_was_scanned(self) -> None:
        self.state_path.write_text("{}", encoding="utf-8")
        run_dir = self._run_dir()
        write_pending(run_dir, key="1:2", base=None, scanned=None)

        self.assertIsNone(self._confirm(run_dir))

        self.assertEqual(self.state_path.read_text(encoding="utf-8"), "{}")
        self.assertFalse((run_dir / fetch_positions.PENDING_NAME).exists())

    def test_keeps_pending_when_state_is_malformed(self) -> None:
        run_dir = self._run_dir()
        write_pending(run_dir, key="1:2", base=None, scanned=30)
        self.state_path.write_text("{", encoding="utf-8")

        with self.assertRaises(FetchPositionError):
            self._confirm(run_dir)

        self.assertTrue((run_dir / fetch_positions.PENDING_NAME).exists())

    def test_rejects_malformed_pending(self) -> None:
        run_dir = self._run_dir()
        (run_dir / fetch_positions.PENDING_NAME).write_text('{"key": "1:2", "base": "30", "scanned": "20"}')

        with self.assertRaises(FetchPositionError):
            self._confirm(run_dir)

        self.assertEqual(load_positions(self.state_path), {})

    def test_waits_for_lock_held_by_another_process(self) -> None:
        run_dir = self._run_dir()
        write_pending(run_dir, key="1:2", base=None, scanned=30)
        finished = threading.Event()

        with self.lock_path.open("a") as lock_file:
            fcntl.flock(lock_file, fcntl.LOCK_EX)
            thread = threading.Thread(target=lambda: (self._confirm(run_dir), finished.set()))
            thread.start()
            self.assertFalse(finished.wait(0.3))
            self.assertEqual(load_positions(self.state_path), {})
            fcntl.flock(lock_file, fcntl.LOCK_UN)

        thread.join(timeout=5)
        self.assertTrue(finished.is_set())
        self.assertEqual(load_positions(self.state_path), {"1:2": "30"})


if __name__ == "__main__":
    unittest.main()
