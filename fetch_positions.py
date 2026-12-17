"""
「前回の続きから取得する」ための取得位置を扱います。

- 確定済みの位置は STATE_PATH に保存し、 Git で共有します。キーは "チャネル ID:ユーザ ID" (絞り込みなしは "all") です。
- 値は「最後に読んだメッセージ ID」の文字列です。 JSON の数値だと桁が大きくて精度を失うおそれがあるためです。
- 001 は実行ごとのディレクトリに仮の位置 (PENDING_NAME) を書きます。 Anki へ取り込んだあとで confirm_run が確定します。
"""

import fcntl
import json
import os
import re
import secrets
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import dropwhile
from pathlib import Path

STATE_PATH = Path("state/fetch_positions.json")
LOCK_PATH = STATE_PATH.with_suffix(".lock")
RUNS_DIR = Path("output/runs")
PENDING_NAME = "pending-position.json"
PARSED_OUTPUT_NAME = "main_002_rawjsonl_to_parsedjsonl.jsonl"
ANKI_OUTPUT_NAME = "main_003_parsedjsonl_to_anotherformat_anki.txt"

_KEY_PATTERN = re.compile(r"\d+:(\d+|all)")
_ID_PATTERN = re.compile(r"\d+")
_RUN_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,64}")
# Anki のファイルヘッダ ("#separator:tab" など) です。 "#" で始まる見出しの行と区別するために使います。
_ANKI_HEADER_PATTERN = re.compile(r"#[a-z]+:[^\t\n]*\n?")


class FetchPositionError(Exception):
    """
    取得位置を安全に扱えないときのエラーです。全履歴からの読み直しや誤った確定を避けるため、処理を止めます。
    """


@dataclass(frozen=True)
class RunSummary:
    """
    Web UI が実行後に出すボタンを決めるための要約です。
    anki_rows は取り込む行の数、 advances は確定すると取得位置が進むかどうかです。
    """

    anki_rows: int
    advances: bool


@dataclass(frozen=True)
class PendingTarget:
    """
    1 回の実行の仮の位置の書き先です。 base はその実行を始めたときの確定済みの位置です。
    """

    run_dir: Path
    key: str
    base: str | None


def position_key(channel_id: int, user_id: int | None) -> str:
    return f"{channel_id}:{'all' if user_id is None else user_id}"


def new_run_id() -> str:
    return f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}-{secrets.token_hex(3)}"


def validate_run_id(run_id: str) -> str:
    """
    run ID はディレクトリ名に使うので、パスとして安全な文字だけを許します。
    """
    if not _RUN_ID_PATTERN.fullmatch(run_id):
        raise FetchPositionError(f"run ID に使えない文字があります: {run_id!r}")
    return run_id


def _is_id(value: object) -> bool:
    return isinstance(value, str) and _ID_PATTERN.fullmatch(value) is not None


def load_positions(state_path: Path, *, missing_ok: bool = False) -> dict[str, str]:
    """
    確定済みの位置を読みます。missing_ok の場合に限り、ファイルが無ければ空を返します。
    """
    try:
        positions = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        if missing_ok and isinstance(error, FileNotFoundError):
            return {}
        raise FetchPositionError(f"取得位置ファイルを読めません: {state_path}: {error}") from error
    if not isinstance(positions, dict) or not all(
        _KEY_PATTERN.fullmatch(key) and _is_id(value) for key, value in positions.items()
    ):
        raise FetchPositionError(f"取得位置ファイルの形式が正しくありません: {state_path}")
    return positions


def write_text_atomically(path: Path, text: str) -> None:
    """
    一時ファイルに書いてから置き換えます。途中で止まっても、読み手が書きかけのファイルを見ることはありません。
    """
    descriptor, temp_name = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            file.write(text)
        os.replace(temp_name, path)
    except BaseException:
        Path(temp_name).unlink(missing_ok=True)
        raise


def _write_json_atomically(path: Path, data: object) -> None:
    write_text_atomically(path, json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n")


def save_positions(state_path: Path, positions: dict[str, str]) -> None:
    _write_json_atomically(state_path, positions)


def write_pending(run_dir: Path, *, key: str, base: str | None, scanned: int | None) -> None:
    """
    001 が書き出しに成功したあと、仮の位置を書きます。保存済みの位置より先まで読まなければ更新しません。
    """
    if base is not None and scanned is not None and scanned <= int(base):
        scanned = None
    _write_json_atomically(
        run_dir / PENDING_NAME,
        {"key": key, "base": base, "scanned": None if scanned is None else str(scanned)},
    )


def _load_pending(run_dir: Path) -> dict[str, str | None]:
    pending_path = run_dir / PENDING_NAME
    try:
        pending = json.loads(pending_path.read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise FetchPositionError(
            f"未確定の取得位置がありません (確定済みか、取得に失敗した実行です): {run_dir}"
        ) from error
    except (OSError, ValueError) as error:
        raise FetchPositionError(f"仮の取得位置を読めません: {pending_path}: {error}") from error
    valid = (
        isinstance(pending, dict)
        and set(pending) == {"key", "base", "scanned"}
        and isinstance(pending["key"], str)
        and _KEY_PATTERN.fullmatch(pending["key"]) is not None
        and all(pending[name] is None or _is_id(pending[name]) for name in ("base", "scanned"))
        and (pending["base"] is None or pending["scanned"] is None or int(pending["scanned"]) > int(pending["base"]))
    )
    if not valid:
        raise FetchPositionError(f"仮の取得位置の形式が正しくありません: {pending_path}")
    return pending


def summarize_run(run_dir: Path) -> RunSummary:
    """
    実行の Anki 用出力の行数と、確定すると取得位置が進むかを返します。どちらかが読めなければエラーにします。
    """
    pending = _load_pending(run_dir)
    try:
        with (run_dir / ANKI_OUTPUT_NAME).open(encoding="utf-8") as output:
            data_rows = dropwhile(_ANKI_HEADER_PATTERN.fullmatch, output)
            rows = sum(1 for line in data_rows if line.rstrip("\n"))
    except OSError as error:
        raise FetchPositionError(f"Anki 用の出力を読めません: {run_dir}: {error}") from error
    return RunSummary(anki_rows=rows, advances=pending["scanned"] is not None)


@contextmanager
def _locked(lock_path: Path) -> Iterator[None]:
    """
    確定済みの位置の読み込み・比較・書き込みを、ローカルの CLI / Web UI プロセス間で排他にします。
    """
    with lock_path.open("a") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file, fcntl.LOCK_UN)


def load_or_initialize_positions(state_path: Path) -> dict[str, str]:
    """
    差分取得の開始時に位置を読みます。ファイルが無い場合だけ、空の状態で初期化します。
    """
    try:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        with _locked(state_path.with_suffix(".lock")):
            try:
                state_path.lstat()
            except FileNotFoundError:
                save_positions(state_path, {})
            return load_positions(state_path)
    except OSError as error:
        raise FetchPositionError(f"取得位置ファイルを準備できません: {state_path}: {error}") from error


def confirm_run(run_dir: Path, state_path: Path, lock_path: Path) -> str | None:
    """
    仮の位置を確定します。
    実行開始時の位置 (base) が現在の確定済みの位置と違えば、ほかの実行が先に確定したとみなして拒否します。
    確定した位置を返します。位置が進まなければ、ファイルを書き換えずに None を返します。
    """
    with _locked(lock_path):
        pending = _load_pending(run_dir)
        if not (run_dir / ANKI_OUTPUT_NAME).is_file():
            raise FetchPositionError(f"Anki 用の出力が完成していません: {run_dir}")
        key, scanned = pending["key"], pending["scanned"]
        positions = load_positions(state_path)
        if positions.get(key) != pending["base"]:
            raise FetchPositionError(
                f"この実行の開始後に、ほかの実行が {key} の取得位置を確定しています。"
                f" (開始時: {pending['base']}, 現在: {positions.get(key)})"
            )
        if scanned is not None:
            positions[key] = scanned
            save_positions(state_path, positions)
        (run_dir / PENDING_NAME).unlink()
    return scanned


def confirm_run_id(run_id: str) -> str | None:
    """
    CLI (004) と Web UI から使う入口です。
    """
    return confirm_run(RUNS_DIR / validate_run_id(run_id), STATE_PATH, LOCK_PATH)
