import unittest
from unittest import mock

import main_004_confirm_fetch_position
from fetch_positions import FetchPositionError


class MainTests(unittest.TestCase):
    def setUp(self) -> None:
        # main() の basicConfig がほかのテストのログ出力を変えないようにします。
        patcher = mock.patch.object(main_004_confirm_fetch_position.logging, "basicConfig")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_confirms_given_run(self) -> None:
        with mock.patch.object(main_004_confirm_fetch_position.fetch_positions, "confirm_run_id") as confirm:
            exit_code = main_004_confirm_fetch_position.main(["--run-id", "r1"])

        confirm.assert_called_once_with("r1")
        self.assertEqual(exit_code, 0)

    def test_returns_error_code_when_rejected(self) -> None:
        error = FetchPositionError("先に確定された")
        with (
            mock.patch.object(main_004_confirm_fetch_position.fetch_positions, "confirm_run_id", side_effect=error),
            self.assertLogs(main_004_confirm_fetch_position.logger, "ERROR"),
        ):
            exit_code = main_004_confirm_fetch_position.main(["--run-id", "r1"])

        self.assertEqual(exit_code, 1)


if __name__ == "__main__":
    unittest.main()
