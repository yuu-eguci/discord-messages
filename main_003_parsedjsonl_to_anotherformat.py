import argparse
import json
import logging
from pathlib import Path
from typing import Any

import fetch_positions
from formatters.anki import format_anki
from formatters.fancyhtml import format_fancyhtml

logger = logging.getLogger(__name__)


def _default_output(format_name: str) -> str:
    if format_name == "fancyhtml":
        return "main_003_parsedjsonl_to_anotherformat_fancyhtml.html"
    if format_name == "anki":
        return fetch_positions.ANKI_OUTPUT_NAME
    raise ValueError(f"Unknown format: {format_name}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Convert parsed JSONL into another format.",
    )
    parser.add_argument(
        "--input",
        type=Path,
        help="Input parsed JSONL file path.",
    )
    parser.add_argument(
        "--format",
        default="anki",
        choices=["anki", "fancyhtml"],
        help="Output format name.",
    )
    parser.add_argument(
        "--output",
        default=None,
        type=Path,
        help="Output file path.",
    )
    parser.add_argument("--run-id", help="Anki に出力する差分取得の run ID です。")
    return parser


def _load_records(input_path: Path) -> list[list[dict[str, Any]]]:
    with input_path.open("r", encoding="utf-8") as input_file:
        return [
            json.loads(line)
            for line in input_file
            if line.strip()
        ]


def _format_records(records: list[list[dict[str, Any]]], format_name: str) -> str:
    if format_name == "fancyhtml":
        return format_fancyhtml(records)
    if format_name == "anki":
        return format_anki(records)
    raise ValueError(f"Unknown format: {format_name}")


def main() -> int:
    logging.basicConfig(level=logging.INFO)
    parser = build_parser()
    args = parser.parse_args()
    if args.run_id is None:
        if args.input is None:
            parser.error("--input または --run-id を指定してください。")
        input_path = args.input
        output_name = args.output if args.output is not None else Path(_default_output(args.format))
        output_path = Path("output") / output_name
        output_path.parent.mkdir(parents=True, exist_ok=True)
    else:
        if args.input is not None or args.output is not None or args.format != "anki":
            parser.error("--run-id を指定した場合は、その実行の入出力パスで Anki 形式に変換します。")
        try:
            run_dir = fetch_positions.RUNS_DIR / fetch_positions.validate_run_id(args.run_id)
        except fetch_positions.FetchPositionError as error:
            parser.error(str(error))
        input_path = run_dir / fetch_positions.PARSED_OUTPUT_NAME
        output_path = run_dir / fetch_positions.ANKI_OUTPUT_NAME

    records = _load_records(input_path)
    rendered = _format_records(records, args.format)

    if args.run_id is None:
        output_path.write_text(rendered, encoding="utf-8")
    else:
        fetch_positions.write_text_atomically(output_path, rendered)
    logger.info("出力ファイル: %s", output_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
