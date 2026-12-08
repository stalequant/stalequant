"""JSONL writers for recorder snapshots.

@stalequant - 2026-04-30
"""

from __future__ import annotations

import re
from collections.abc import Callable
from contextlib import suppress
from json import dump
from json import dumps
from json import load
from json import loads
from pathlib import Path
from stat import S_ISREG
from typing import Any
from uuid import uuid4

from ..config import CANDLE_INTERVAL
from ..config import CANDLE_PATH_PREFIX
from ..config import cmc_listings_path
from ..config import coincap_assets_path
from ..config import coingecko_markets_path
from ..structured_logging import get_logger
from ..time_utils import utc_ms

logger = get_logger("recording.writers")

DAY_MS = 24 * 60 * 60 * 1000
JSONL_RETENTION_BY_NAME_MS: dict[str, int] = {
    "liquidity_snapshots.jsonl": 7 * DAY_MS,
    "orderbook_depth.jsonl": 7 * DAY_MS,
    "hl_raw_dex_meta_ctx.jsonl": 30 * DAY_MS,
    "hlp_oi.jsonl": 30 * DAY_MS,
    "hl_mark_prices.jsonl": 30 * DAY_MS,
}
JSONL_PRUNE_INTERVAL_MS = DAY_MS
_JSONL_PRUNE_RETRY_INTERVAL_MS = 60 * 60 * 1000
_NEXT_JSONL_PRUNE_MS: dict[Path, int] = {}
_RECORDER_TEMP_MAX_AGE_MS = DAY_MS
_RECORDER_TEMP_NAME = re.compile(r"(?P<target>.+)\.[0-9a-f]{32}\.tmp")
_RECORDER_CACHE_NAMES = {
    *JSONL_RETENTION_BY_NAME_MS,
    cmc_listings_path().name,
    coincap_assets_path().name,
    coingecko_markets_path().name,
}
_CANDLE_CACHE_NAME = re.compile(
    rf"{CANDLE_PATH_PREFIX}_[a-z0-9]+_(?:spot|futures)_{CANDLE_INTERVAL}\.json"
)

__all__ = [
    "append_price_line",
    "append_raw_snapshot_jsonl",
    "cleanup_stale_temp_files",
    "wrapped_json_is_current",
    "write_wrapped_json",
]


def cleanup_stale_temp_files(output_dir: Path, *, now_ms: int) -> None:
    """Remove recorder scratch files left behind for at least one day."""
    cutoff_ns = (now_ms - _RECORDER_TEMP_MAX_AGE_MS) * 1_000_000
    try:
        paths = list(output_dir.iterdir())
    except OSError as exc:
        logger.warning(
            "Could not scan for stale recorder temp files",
            extra={"path": str(output_dir), "error": str(exc)},
        )
        return

    removed = 0
    for path in paths:
        match = _RECORDER_TEMP_NAME.fullmatch(path.name)
        if match is None:
            continue
        target = match["target"]
        if target not in _RECORDER_CACHE_NAMES and not _CANDLE_CACHE_NAME.fullmatch(target):
            continue
        try:
            info = path.stat(follow_symlinks=False)
            if S_ISREG(info.st_mode) and info.st_mtime_ns <= cutoff_ns:
                path.unlink()
                removed += 1
        except FileNotFoundError:
            continue
        except OSError as exc:
            logger.warning(
                "Could not remove stale recorder temp file",
                extra={"path": str(path), "error": str(exc)},
            )
    if removed:
        logger.info("Removed stale recorder temp files", extra={"file_count": removed})


def _prune_jsonl_older_than(output_path: Path, cutoff_ms: int) -> None:
    if not output_path.is_file():
        return

    tmp_path = output_path.with_name(f"{output_path.name}.{uuid4().hex}.tmp")
    kept_count = 0
    removed_count = 0
    try:
        with output_path.open(encoding="utf-8") as src, tmp_path.open(
            "w", encoding="utf-8"
        ) as dst:
            for line in src:
                raw = line.strip()
                if not raw:
                    continue
                try:
                    record = loads(raw)
                    recorded_at = int(
                        record.get("recorded_at", record.get("ts", cutoff_ms))
                    )
                except Exception:
                    recorded_at = cutoff_ms

                if recorded_at >= cutoff_ms:
                    _ = dst.write(line if line.endswith("\n") else f"{line}\n")
                    kept_count += 1
                else:
                    removed_count += 1

        if kept_count == 0 or removed_count == 0:
            return

        tmp_path.replace(output_path)
    finally:
        with suppress(OSError):
            tmp_path.unlink(missing_ok=True)


def _prune_jsonl_for_retention(output_path: Path, recorded_at_ms: int) -> None:
    retention_ms = JSONL_RETENTION_BY_NAME_MS.get(output_path.name)
    if retention_ms is None:
        return
    resolved_path = output_path.resolve()
    next_prune_ms = _NEXT_JSONL_PRUNE_MS.get(resolved_path)
    if next_prune_ms is not None and recorded_at_ms < next_prune_ms:
        return
    try:
        _prune_jsonl_older_than(output_path, recorded_at_ms - retention_ms)
    except OSError as exc:
        _NEXT_JSONL_PRUNE_MS[resolved_path] = recorded_at_ms + _JSONL_PRUNE_RETRY_INTERVAL_MS
        logger.warning(
            "Could not prune recorder JSONL; retrying in one hour",
            extra={"path": str(output_path), "error": str(exc)},
        )
    else:
        _NEXT_JSONL_PRUNE_MS[resolved_path] = recorded_at_ms + JSONL_PRUNE_INTERVAL_MS


def append_raw_snapshot_jsonl(
    raw_data: dict[str, Any],
    output_path: Path,
    *,
    recorded_at_ms: int | None = None,
    now_ms: Callable[[], int] | None = None,
) -> None:
    """Append one timestamped record to a JSONL output path."""
    clock = now_ms if now_ms is not None else utc_ms
    record = {
        "recorded_at": recorded_at_ms if recorded_at_ms is not None else clock(),
        "data": raw_data,
    }

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("a", encoding="utf-8") as file_obj:
        _ = file_obj.write(dumps(record, separators=(",", ":"), allow_nan=True))
        _ = file_obj.write("\n")
    _prune_jsonl_for_retention(output_path, int(record["recorded_at"]))


def append_price_line(record: dict[str, Any], output_path: Path) -> None:
    """Append one price snapshot object (``ts``, ``dex``, ``prices`` only)."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("a", encoding="utf-8") as file_obj:
        _ = file_obj.write(dumps(record, separators=(",", ":"), allow_nan=True))
        _ = file_obj.write("\n")
    ts = record.get("ts")
    if isinstance(ts, int):
        _prune_jsonl_for_retention(output_path, ts)


def write_wrapped_json(
    path: Path,
    data: object,
    recorded_at_ms: int | None = None,
    *,
    now_ms: Callable[[], int] | None = None,
) -> Path:
    """Write wrapped JSON with ``recorded_at`` and ``data`` keys to ``path`` (parents created)."""
    clock = now_ms if now_ms is not None else utc_ms
    path.parent.mkdir(parents=True, exist_ok=True)
    wrapped: dict[str, Any] = {
        "recorded_at": recorded_at_ms if recorded_at_ms is not None else clock(),
        "data": data,
    }
    tmp_path = path.with_name(f"{path.name}.{uuid4().hex}.tmp")
    try:
        with tmp_path.open("w", encoding="utf-8") as file_obj:
            dump(wrapped, file_obj)
        tmp_path.replace(path)
    finally:
        with suppress(OSError):
            tmp_path.unlink(missing_ok=True)
    return path


def wrapped_json_is_current(
    path: Path,
    max_age_ms: int,
    *,
    now_ms: Callable[[], int] | None = None,
) -> bool:
    """Return True when ``path`` exists and ``recorded_at`` is within ``max_age_ms``."""
    clock = now_ms if now_ms is not None else utc_ms
    with suppress(Exception), path.open(encoding="utf-8") as file_obj:
        wrapped = load(file_obj)
        recorded_at = int(wrapped["recorded_at"])
        return clock() < recorded_at + max_age_ms
    return False
