import argparse
import logging
from collections.abc import Sequence

import fetch_positions
from fetch_positions import FetchPositionError

logger = logging.getLogger(__name__)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Anki に取り込んだあとで、 001 --since-saved の実行の取得位置を確定します。",
    )
    parser.add_argument(
        "--run-id",
        required=True,
        help=f"確定する実行の run ID です ({fetch_positions.RUNS_DIR}/<run ID>/)。",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO)
    args = build_parser().parse_args(argv)
    try:
        position = fetch_positions.confirm_run_id(args.run_id)
    except FetchPositionError as error:
        logger.error("%s", error)
        return 1
    if position is None:
        logger.info("1 件も読まなかった実行なので、取得位置は変わりません。")
    else:
        logger.info(
            "取得位置を %s に確定しました。 %s を commit / push してください。", position, fetch_positions.STATE_PATH
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
