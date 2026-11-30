import argparse
import asyncio
import json
import logging
import os
from collections.abc import Sequence
from datetime import UTC, date, datetime, time
from pathlib import Path
from typing import Any

import discord

import fetch_positions
from fetch_positions import FetchPositionError, PendingTarget

logger = logging.getLogger(__name__)
BOT_TOKEN_ENV = "DISCORD_BOT_TOKEN"


def _default_output() -> str:
    return "main_001_discord_to_jsonl.jsonl"


def _parse_date_from(value: str | None) -> datetime | None:
    if value is None:
        return None
    parsed_date = date.fromisoformat(value)
    return datetime.combine(parsed_date, time.min, tzinfo=UTC)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Export Discord messages to JSONL.",
    )
    parser.add_argument(
        "--discord-bot-token",
        default=None,
        help=(
            "Discord bot token. Discord Application のページ (https://discord.com/developers/applications) にある。"
            f" 省略時は環境変数 {BOT_TOKEN_ENV} を使う。"
        ),
    )
    parser.add_argument(
        "--discord-channel-id",
        required=True,
        type=int,
        help="Discord channel ID. Developer mode を ON にして、チャネル右クリックで取得できる: https://qiita.com/ymzkjpx/items/8f42733d0fb67d454e27",
    )
    parser.add_argument(
        "--discord-user-id",
        default=None,
        type=int,
        help="Discord user ID. これも Developer mode を ON にして、ユーザ右クリックで取得できる。",
    )
    parser.add_argument(
        "--output",
        default=_default_output(),
        type=Path,
        help="Output JSONL file path.",
    )
    parser.add_argument(
        "--date-from",
        default=None,
        help="Start date filter.",
    )
    parser.add_argument(
        "--limit",
        default=None,
        type=int,
        help="Message fetch limit.",
    )
    parser.add_argument(
        "--since-saved",
        action="store_true",
        help=(
            f"{fetch_positions.STATE_PATH} に確定済みの位置の続きから取得します。"
            f" 出力は {fetch_positions.RUNS_DIR}/<run ID>/ に書き、仮の位置も残します。"
        ),
    )
    parser.add_argument(
        "--run-id",
        default=None,
        help="--since-saved の出力ディレクトリ名です。省略時は自動で決めます。",
    )
    return parser


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """
    引数をパースします。 bot token は引数を優先し、無ければ環境変数から取ります。
    (シェル履歴やプロセス一覧に token を残したくないときは環境変数で渡してね。)
    """
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.discord_bot_token:
        args.discord_bot_token = os.environ.get(BOT_TOKEN_ENV)
    if not args.discord_bot_token:
        parser.error(f"--discord-bot-token か環境変数 {BOT_TOKEN_ENV} が必要だよ。")
    if args.run_id is not None and not args.since_saved:
        parser.error("--run-id は --since-saved と一緒に指定してください。")
    if args.since_saved and args.output != Path(_default_output()):
        parser.error("--since-saved の取得結果は実行ごとのディレクトリに保存します。--output は省略してください。")
    return args


def build_intents() -> discord.Intents:
    """
    メッセージ本文を取得できるように intents を組み立てます。
    NOTE: Message.content を取得するには、 Application の Bot の設定で Message Content Intent ON が必要だし、
          こっちでこの設定↓も必要。
    """
    intents = discord.Intents.default()
    intents.message_content = True
    return intents


async def export_messages(
    channel: Any,
    output_path: Path,
    *,
    limit: int | None,
    after: datetime | discord.Object | None,
    user_id: int | None,
) -> int | None:
    """
    channel の履歴を古い順に JSONL へ書き出します。 user_id があればそのユーザのメッセージだけにします。
    最後に読んだメッセージの ID を返します。絞り込みで除外したメッセージも含みます。 1 件も読まなければ None です。
    NOTE: Discord クライアントから切り離しているのは、偽の channel でテストできるようにするため。
    """
    last_scanned_id = None
    # Message の中身: https://discordpy.readthedocs.io/en/stable/api.html#discord.Message
    with output_path.open("w", encoding="utf-8") as output_file:
        async for message in channel.history(limit=limit, after=after, oldest_first=True):
            last_scanned_id = message.id
            if user_id is not None and message.author.id != user_id:
                continue
            record = {
                "message_id": message.id,
                "author_id": message.author.id,
                "created_at": message.created_at.isoformat(),
                "content": message.content,
            }
            output_file.write(json.dumps(record, ensure_ascii=False) + "\n")
    return last_scanned_id


def prepare_since_saved(
    args: argparse.Namespace,
    *,
    state_path: Path,
    runs_dir: Path,
) -> tuple[datetime | discord.Object | None, PendingTarget]:
    """
    --since-saved の取得開始位置と、実行ごとの出力ディレクトリを決めます。 Discord に接続する前に呼びます。
    確定済みの位置があればその ID より後を読みます。無ければ (初回) --date-from か全履歴から読みます。
    """
    run_id = fetch_positions.validate_run_id(fetch_positions.new_run_id() if args.run_id is None else args.run_id)
    key = fetch_positions.position_key(args.discord_channel_id, args.discord_user_id)
    base = fetch_positions.load_or_initialize_positions(state_path).get(key)
    if base is not None and args.date_from is not None:
        raise FetchPositionError(f"{key} は確定済みの取得位置があるので、 --date-from は指定できません。")
    after = discord.Object(id=int(base)) if base is not None else _parse_date_from(args.date_from)

    run_dir = runs_dir / run_id
    try:
        # 既存の実行の出力や仮の位置を上書きしないように、既にあればエラーにします。
        run_dir.mkdir(parents=True)
    except FileExistsError as error:
        raise FetchPositionError(f"この run ID の出力ディレクトリは既にあります: {run_dir}") from error
    return after, PendingTarget(run_dir=run_dir, key=key, base=base)


async def export_and_prepare(
    channel: Any,
    output_path: Path,
    target: PendingTarget | None,
    *,
    limit: int | None,
    after: datetime | discord.Object | None,
    user_id: int | None,
) -> None:
    """
    書き出しに成功したら、 --since-saved のときだけ仮の位置を残します。
    """
    last_scanned_id = await export_messages(channel, output_path, limit=limit, after=after, user_id=user_id)
    if target is not None:
        fetch_positions.write_pending(target.run_dir, key=target.key, base=target.base, scanned=last_scanned_id)
        logger.info("run ID: %s (Anki に取り込んだあとで確定してください)", target.run_dir.name)


async def _run() -> None:
    args = parse_args()
    target = None
    if args.since_saved:
        after, target = prepare_since_saved(
            args, state_path=fetch_positions.STATE_PATH, runs_dir=fetch_positions.RUNS_DIR
        )
        output_path = target.run_dir / args.output
    else:
        after = _parse_date_from(args.date_from)
        output_path = Path("output") / args.output
    output_path.parent.mkdir(parents=True, exist_ok=True)

    client = discord.Client(intents=build_intents())
    async with client:
        await client.login(args.discord_bot_token)
        channel = await client.fetch_channel(args.discord_channel_id)
        if not hasattr(channel, "history"):
            raise TypeError("指定された channel はメッセージ履歴を取得できない。")

        await export_and_prepare(
            channel,
            output_path,
            target,
            limit=args.limit,
            after=after,
            user_id=args.discord_user_id,
        )

    logger.info("出力ファイル: %s", output_path)


def main() -> int:
    logging.basicConfig(level=logging.INFO)
    try:
        asyncio.run(_run())
    except FetchPositionError as error:
        logger.error("%s", error)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
