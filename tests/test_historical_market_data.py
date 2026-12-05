"""Offline coverage for the public OKX history mark-price candle pager.

Every test injects ``historical_market_data.read_json_url``; no network call is
made and no private/business state is touched.
"""

import unittest
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import historical_market_data as hmd

HOUR = 60 * 60 * 1000
FOUR_H = 4 * HOUR
BASE = 1719792000000  # 2024-07-01T00:00:00Z
INST_ID = "BTC-USDT-SWAP"


def at(milliseconds):
    """Public fetchers take dates/datetimes; epoch milliseconds are not accepted."""
    return datetime.fromtimestamp(milliseconds / 1000, tz=timezone.utc)


def candle(timestamp, open_price, confirm="1"):
    """One public mark-price candle row: ts, o, h, l, c, confirm."""
    return [str(timestamp), str(open_price), str(open_price), str(open_price), str(open_price), confirm]


def grid_bars():
    return [candle(BASE + index * FOUR_H, 60000 + index) for index in range(6)]


class FakeCandles:
    """Serve newest-first pages for ``after=<cursor>`` exactly like the public endpoint."""

    def __init__(self, rows, page_size=2):
        self.rows = sorted(rows, key=lambda row: int(row[0]), reverse=True)
        self.page_size = page_size
        self.calls = []

    def __call__(self, url, *_args, **_kwargs):
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        after = int(query["after"][0]) if "after" in query else None
        self.calls.append(
            {
                "url": url,
                "after": after,
                "bar": query["bar"][0],
                "instId": query["instId"][0],
                "limit": int(query["limit"][0]),
            }
        )
        eligible = [row for row in self.rows if after is None or int(row[0]) < after]
        return {"code": "0", "msg": "", "data": eligible[: self.page_size]}


class OkxMarkPriceCandlesTest(unittest.TestCase):
    def test_pages_backwards_and_keeps_only_confirmed_in_window_bars(self):
        rows = grid_bars()
        rows[2] = candle(BASE + 2 * FOUR_H, 60002, confirm="0")  # 08:00 unconfirmed
        rows.append(candle(BASE - FOUR_H, 1.0))  # before the requested window
        rows.append(candle(BASE + 6 * FOUR_H, 2.0))  # exactly at the exclusive right edge
        fake = FakeCandles(rows)
        stats = {}
        with patch.object(hmd, "read_json_url", fake), patch.object(hmd.time, "sleep", lambda *_a: None):
            result = hmd.fetch_okx_mark_price_candles(
                INST_ID, at(BASE), at(BASE + 6 * FOUR_H), page_stats=stats
            )
        self.assertEqual([row["timestamp"] for row in result], [BASE + index * FOUR_H for index in (0, 1, 3, 4, 5)])
        self.assertEqual(result[0], {"timestamp": BASE, "open": 60000.0, "confirm": "1", "source": "okx_history_mark_price_candles"})
        self.assertTrue(all(row["confirm"] == "1" for row in result))
        self.assertEqual(stats, {"pages": 4, "exhausted": True})
        self.assertEqual(fake.calls[0]["after"], BASE + 6 * FOUR_H)
        # Each cursor is the earliest timestamp of the previous page, so pages walk
        # strictly backwards without repeating or skipping a settlement bar.
        self.assertEqual([call["after"] for call in fake.calls[1:]], [BASE + 4 * FOUR_H, BASE + 2 * FOUR_H, BASE])
        self.assertTrue(all(call["bar"] == "4H" and call["limit"] == 100 and call["instId"] == INST_ID for call in fake.calls))
        self.assertIn(hmd.OKX_HISTORY_MARK_PRICE_CANDLES_PATH, fake.calls[0]["url"])

    def test_unconfirmed_bars_are_only_visible_when_explicitly_requested(self):
        rows = grid_bars()
        rows[2] = candle(BASE + 2 * FOUR_H, 60002, confirm="0")
        fake = FakeCandles(rows)
        with patch.object(hmd, "read_json_url", fake), patch.object(hmd.time, "sleep", lambda *_a: None):
            confirmed = hmd.fetch_okx_mark_price_candles(INST_ID, at(BASE), at(BASE + 6 * FOUR_H))
            everything = hmd.fetch_okx_mark_price_candles(INST_ID, at(BASE), at(BASE + 6 * FOUR_H), include_unconfirmed=True)
        self.assertEqual(len(confirmed), 5)
        self.assertEqual(len(everything), 6)
        self.assertEqual([row["confirm"] for row in everything], ["1", "1", "0", "1", "1", "1"])

    def test_cache_key_separates_endpoint_and_bar_and_is_reused_without_requests(self):
        fake = FakeCandles(grid_bars())
        with TemporaryDirectory() as directory:
            cache_dir = Path(directory)
            with patch.object(hmd, "read_json_url", fake), patch.object(hmd.time, "sleep", lambda *_a: None):
                first = hmd.fetch_okx_mark_price_candles(INST_ID, at(BASE), at(BASE + 6 * FOUR_H), cache_dir=cache_dir)
                self.assertEqual(len(fake.calls), 4)
                second = hmd.fetch_okx_mark_price_candles(INST_ID, at(BASE), at(BASE + 6 * FOUR_H), cache_dir=cache_dir)
                self.assertEqual(len(fake.calls), 4)
                other_bar = hmd.fetch_okx_mark_price_candles(INST_ID, at(BASE), at(BASE + 6 * FOUR_H), cache_dir=cache_dir, bar="1H")
                self.assertGreater(len(fake.calls), 4)
            self.assertEqual(first, second)
            expected = cache_dir / "okx" / "swap" / "mark_price_candles" / "4h" / INST_ID / "history" / f"{BASE}_{BASE + 6 * FOUR_H}.json"
            self.assertTrue(expected.exists())
            self.assertTrue((cache_dir / "okx" / "swap" / "mark_price_candles" / "1h" / INST_ID / "history" / f"{BASE}_{BASE + 6 * FOUR_H}.json").exists())

    def test_cache_hit_reports_zero_pages_and_full_coverage(self):
        fake = FakeCandles(grid_bars())
        with TemporaryDirectory() as directory:
            cache_dir = Path(directory)
            with patch.object(hmd, "read_json_url", fake), patch.object(hmd.time, "sleep", lambda *_a: None):
                hmd.fetch_okx_mark_price_candles(INST_ID, at(BASE), at(BASE + 6 * FOUR_H), cache_dir=cache_dir)
                stats = {}
                hmd.fetch_okx_mark_price_candles(INST_ID, at(BASE), at(BASE + 6 * FOUR_H), cache_dir=cache_dir, page_stats=stats)
            self.assertEqual(stats, {"pages": 0, "exhausted": True})

    def test_non_advancing_or_duplicate_page_fails_closed(self):
        stuck = lambda *_a, **_k: {"code": "0", "data": [candle(BASE + 6 * FOUR_H, 1.0)]}
        with patch.object(hmd, "read_json_url", stuck):
            with self.assertRaisesRegex(ValueError, "advance"):
                hmd.fetch_okx_mark_price_candles(INST_ID, at(BASE), at(BASE + 6 * FOUR_H))

        repeated = lambda *_a, **_k: {"code": "0", "data": [candle(BASE + FOUR_H, 1.0)]}
        with patch.object(hmd, "read_json_url", repeated):
            with self.assertRaisesRegex(ValueError, "advance"):
                hmd.fetch_okx_mark_price_candles(INST_ID, at(BASE), at(BASE + 6 * FOUR_H))

        unordered = lambda *_a, **_k: {"code": "0", "data": [candle(BASE + FOUR_H, 1.0), candle(BASE + 2 * FOUR_H, 1.0)]}
        with patch.object(hmd, "read_json_url", unordered):
            with self.assertRaisesRegex(ValueError, "advance"):
                hmd.fetch_okx_mark_price_candles(INST_ID, at(BASE), at(BASE + 6 * FOUR_H))

    def test_page_budget_never_claims_covered_window_or_writes_cache(self):
        fake = FakeCandles(grid_bars())
        stats = {}
        with TemporaryDirectory() as directory:
            cache_dir = Path(directory)
            with patch.object(hmd, "read_json_url", fake), patch.object(hmd.time, "sleep", lambda *_a: None):
                rows = hmd.fetch_okx_mark_price_candles(
                    INST_ID, at(BASE), at(BASE + 6 * FOUR_H), cache_dir=cache_dir, max_pages=1, page_stats=stats
                )
            self.assertEqual(stats, {"pages": 1, "exhausted": False})
            self.assertEqual(len(rows), 2)
            self.assertFalse((cache_dir / "okx").exists())

    def test_row_without_confirm_field_is_never_assumed_confirmed(self):
        def provider(url, *_args, **_kwargs):
            after = int(urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["after"][0])
            rows = [[str(BASE), "60000", "60000", "60000", "60000"]] if after > BASE else []
            return {"code": "0", "msg": "", "data": rows}

        with patch.object(hmd, "read_json_url", provider), patch.object(hmd.time, "sleep", lambda *_a: None):
            self.assertEqual(hmd.fetch_okx_mark_price_candles(INST_ID, at(BASE), at(BASE + FOUR_H)), [])
            rows = hmd.fetch_okx_mark_price_candles(INST_ID, at(BASE), at(BASE + FOUR_H), include_unconfirmed=True)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["confirm"], "")

    def test_api_error_code_is_not_swallowed(self):
        failing = lambda *_a, **_k: {"code": "51000", "msg": "Parameter bar error", "data": []}
        with patch.object(hmd, "read_json_url", failing):
            with self.assertRaisesRegex(RuntimeError, "Parameter bar error"):
                hmd.fetch_okx_mark_price_candles(INST_ID, at(BASE), at(BASE + 6 * FOUR_H))

    def test_invalid_interval_and_budget_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "interval"):
            hmd.fetch_okx_mark_price_candles(INST_ID, at(BASE), at(BASE))
        with self.assertRaisesRegex(ValueError, "budget"):
            hmd.fetch_okx_mark_price_candles(INST_ID, at(BASE), at(BASE + FOUR_H), max_pages=0)


if __name__ == "__main__":
    unittest.main()
