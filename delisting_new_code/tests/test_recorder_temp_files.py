import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from src.recording import writers


class RecorderTempFileTests(unittest.TestCase):
    def test_cleanup_removes_only_old_recorder_temp_files(self):
        now_ms = 1_800_000_000_000
        cutoff_ns = (now_ms - writers.DAY_MS) * 1_000_000
        with TemporaryDirectory() as directory:
            root = Path(directory)

            def create(name, mtime_ns=cutoff_ns):
                path = root / name
                path.write_text("sample", encoding="utf-8")
                os.utime(path, ns=(mtime_ns, mtime_ns))
                return path

            suffix = f".{'a' * 32}.tmp"
            old_files = [
                create(f"hl_mark_prices.jsonl{suffix}"),
                create(f"hl_raw_dex_meta_ctx.jsonl{suffix}"),
                create(f"exch_candles_bitmex_futures_1d.json{suffix}"),
                create(f"cmc_listings_latest.json{suffix}"),
            ]
            live_log = create("hl_mark_prices.jsonl")
            temp_dir = root / f"hlp_oi.jsonl{suffix}"
            temp_dir.mkdir()
            os.utime(temp_dir, ns=(cutoff_ns, cutoff_ns))
            keep = [
                create(f"orderbook_depth.jsonl{suffix}", mtime_ns=cutoff_ns + 1_000_000_000),
                create(f"unrelated.jsonl{suffix}"),
                create("hl_mark_prices.jsonl.notes.tmp"),
                live_log,
                temp_dir,
            ]
            if os.name != "nt":
                link = root / f"liquidity_snapshots.jsonl{suffix}"
                link.symlink_to(live_log)
                os.utime(link, ns=(cutoff_ns, cutoff_ns), follow_symlinks=False)
                keep.append(link)

            writers.cleanup_stale_temp_files(root, now_ms=now_ms)
            writers.cleanup_stale_temp_files(root, now_ms=now_ms)

            self.assertTrue(all(not path.exists() for path in old_files))
            self.assertTrue(all(path.exists() for path in keep))

    def test_failed_cache_update_keeps_destination_and_cleans_temp_file(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "cmc_listings_latest.json"
            writers.write_wrapped_json(path, {"BTC": 1}, recorded_at_ms=1)
            original = path.read_bytes()

            with patch.object(Path, "replace", side_effect=PermissionError):
                with self.assertRaises(PermissionError):
                    writers.write_wrapped_json(path, {"BTC": 2}, recorded_at_ms=2)

            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(list(path.parent.iterdir()), [path])

    def test_failed_prune_keeps_log_and_retries_after_an_hour(self):
        now_ms = 1_800_000_000_000
        hour_ms = 3_600_000
        with TemporaryDirectory() as directory:
            path = Path(directory) / "hl_mark_prices.jsonl"
            old_ms = now_ms - 31 * writers.DAY_MS
            path.write_text(json.dumps({"ts": old_ms}) + "\n", encoding="utf-8")

            with patch.object(Path, "replace", side_effect=PermissionError) as replace:
                with self.assertLogs("delisting_calcs.recording.writers", level="WARNING"):
                    writers.append_price_line({"ts": now_ms}, path)
                writers.append_price_line({"ts": now_ms + 10_000}, path)
                replace.assert_called_once()

            self.assertEqual(list(path.parent.iterdir()), [path])
            self.assertEqual(len(path.read_text(encoding="utf-8").splitlines()), 3)

            writers.append_price_line({"ts": now_ms + hour_ms}, path)
            rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(
                [row["ts"] for row in rows], [now_ms, now_ms + 10_000, now_ms + hour_ms]
            )
