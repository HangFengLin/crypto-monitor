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

import pandas as pd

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
            self.assertEqual([row["timestamp"] for row in other_bar], [BASE + index * FOUR_H for index in range(6)])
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
        def stuck(*_args, **_kwargs):
            return {"code": "0", "data": [candle(BASE + 6 * FOUR_H, 1.0)]}

        def repeated(*_args, **_kwargs):
            return {"code": "0", "data": [candle(BASE + FOUR_H, 1.0)]}

        def unordered(*_args, **_kwargs):
            return {"code": "0", "data": [candle(BASE + FOUR_H, 1.0), candle(BASE + 2 * FOUR_H, 1.0)]}

        for provider in (stuck, repeated, unordered):
            with self.subTest(provider=provider.__name__), patch.object(hmd, "read_json_url", provider):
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
        def failing(*_args, **_kwargs):
            return {"code": "51000", "msg": "Parameter bar error", "data": []}

        with patch.object(hmd, "read_json_url", failing):
            with self.assertRaisesRegex(RuntimeError, "Parameter bar error"):
                hmd.fetch_okx_mark_price_candles(INST_ID, at(BASE), at(BASE + 6 * FOUR_H))

    def test_invalid_interval_and_budget_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "interval"):
            hmd.fetch_okx_mark_price_candles(INST_ID, at(BASE), at(BASE))
        with self.assertRaisesRegex(ValueError, "budget"):
            hmd.fetch_okx_mark_price_candles(INST_ID, at(BASE), at(BASE + FOUR_H), max_pages=0)


class FakeArchiveLinks:
    """Serve one synthetic monthly file per month start in the requested range."""

    def __init__(self):
        self.payloads = []

    def __call__(self, _url, payload, *_args, **_kwargs):
        self.payloads.append(payload)
        begin = int(payload["dateQuery"]["begin"])
        end = int(payload["dateQuery"]["end"])
        cursor = pd.Timestamp(begin, unit="ms", tz="UTC").normalize().replace(day=1)
        files = []
        while utc_ms(cursor) <= end:
            files.append(
                {
                    "filename": f"F-{utc_ms(cursor)}.zip",
                    "url": f"https://example.invalid/{utc_ms(cursor)}.zip",
                }
            )
            cursor += pd.DateOffset(months=1)
        return {"code": "0", "data": {"details": [{"groupDetails": files}]}}


def utc_ms(value):
    return int(pd.Timestamp(value).timestamp() * 1000)


class OkxFundingArchiveChunksTest(unittest.TestCase):
    """Long windows are fetched in month-aligned chunks; short windows regress."""

    def _fetch(self, start, end):
        links = FakeArchiveLinks()

        def parse(path, start_ms, end_ms):
            month = int(Path(path).stem.split("-")[-1])
            stamp = utc_ms(pd.Timestamp(month, unit="ms", tz="UTC") + pd.Timedelta(days=15))
            if start_ms <= stamp < end_ms:
                return [{"timestamp": stamp, "funding_rate": 0.0, "source": "okx_historical_archive"}]
            return []

        with (
            patch("historical_market_data._post_json_url", side_effect=links),
            patch("historical_market_data.download_cached", side_effect=lambda url, dest, **_k: Path(dest)),
            patch("historical_market_data._parse_okx_funding_archive", side_effect=parse),
            patch("historical_market_data.time.sleep"),
        ):
            rows = hmd.fetch_okx_funding_archives(INST_ID, start, end, None)
        return links.payloads, rows

    def test_long_window_is_split_into_month_aligned_chunks(self):
        payloads, rows = self._fetch(
            datetime(2024, 6, 20, tzinfo=timezone.utc),
            datetime(2026, 6, 20, tzinfo=timezone.utc),
        )
        self.assertEqual(len(payloads), 9)  # 25 months, three per query
        begins = []
        for payload in payloads:
            begin = int(payload["dateQuery"]["begin"])
            end = int(payload["dateQuery"]["end"]) + 1
            self.assertLessEqual(end - begin, 94 * 24 * HOUR)
            begins.append(begin)
        # Every month start in the window is requested exactly once.
        months = []
        cursor = pd.Timestamp(2024, 6, 1, tz="UTC")
        while cursor <= pd.Timestamp(2026, 6, 1, tz="UTC"):
            months.append(utc_ms(cursor))
            cursor += pd.DateOffset(months=1)
        self.assertEqual(begins, months[::3])  # one query per three months
        self.assertEqual(len(rows), 24)  # July 2024 .. June 2026; June 2024 precedes start

    def test_short_window_keeps_one_query(self):
        payloads, rows = self._fetch(
            datetime(2024, 7, 10, tzinfo=timezone.utc),
            datetime(2024, 7, 20, tzinfo=timezone.utc),
        )
        self.assertEqual(len(payloads), 1)
        self.assertEqual(int(payloads[0]["dateQuery"]["begin"]), utc_ms(pd.Timestamp(2024, 7, 1, tz="UTC")))
        self.assertEqual(
            int(payloads[0]["dateQuery"]["end"]) + 1,
            utc_ms(datetime(2024, 7, 20, tzinfo=timezone.utc)),
        )
        self.assertEqual(
            [row["timestamp"] for row in rows],
            [utc_ms(pd.Timestamp(2024, 7, 1, tz="UTC") + pd.Timedelta(days=15))],
        )

    def test_rows_are_deduplicated_and_sorted(self):
        _payloads, rows = self._fetch(
            datetime(2024, 6, 20, tzinfo=timezone.utc),
            datetime(2025, 6, 20, tzinfo=timezone.utc),
        )
        stamps = [row["timestamp"] for row in rows]
        self.assertEqual(stamps, sorted(set(stamps)))


if __name__ == "__main__":
    unittest.main()
