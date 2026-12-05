import unittest

from research_funding_data import collect_funding, collect_okx_funding

HOUR = 60 * 60 * 1000
FOUR_H = 4 * HOUR
START = 1719792000000  # 2024-07-01T00:00:00Z
END = START + 24 * HOUR
SYMBOL = "BTCUSDT"
INST_ID = "BTC-USDT-SWAP"
SETTLEMENTS = (START, START + 8 * HOUR, START + 16 * HOUR)


def settlement(timestamp, rate="-0.00002", source="okx_historical_archive"):
    return {"timestamp": timestamp, "funding_rate": rate, "source": source}


def mark_bar(timestamp, open_price=62768.9, confirm="1"):
    return {"timestamp": timestamp, "open": open_price, "confirm": confirm, "source": "okx_history_mark_price_candles"}


class ResearchFundingDataTest(unittest.TestCase):
    def test_paginated_settlements_retain_actual_mark_and_exclude_right_edge(self):
        calls = []
        def provider(symbol, start, end, limit):
            calls.append(start)
            return ([{"fundingTime": 100, "fundingRate": ".001", "markPrice": "101"},
                     {"fundingTime": 200, "fundingRate": "-.002", "markPrice": "98"}]
                    if start == 100 else
                    [{"fundingTime": 300, "fundingRate": ".001", "markPrice": "99"}])
        result = collect_funding("BTCUSDT", 100, 300, provider=provider, limit=2)
        self.assertEqual(calls, [100, 201])
        self.assertTrue(result["complete"])
        self.assertEqual(result["records"], [{"time": 100, "rate": .001, "mark_price": 101.0},
                                             {"time": 200, "rate": -.002, "mark_price": 98.0}])

    def test_missing_mark_price_is_retained_as_gap_and_cannot_be_called_complete(self):
        result = collect_funding("BTCUSDT", 100, 300, provider=lambda *a:
                                 [{"fundingTime": 100, "fundingRate": ".001"}])
        self.assertFalse(result["complete"])
        self.assertEqual(result["gaps"], [{"time": 100, "reason": "invalid_settlement"}])

    def test_nonadvancing_duplicate_page_fails_closed(self):
        def provider(*args):
            return [{"fundingTime": 100, "fundingRate": ".001", "markPrice": "101"}]
        with self.assertRaisesRegex(ValueError, "advance"):
            collect_funding("BTCUSDT", 100, 300, provider=provider, limit=1)

    def test_page_budget_does_not_label_truncated_history_complete(self):
        result = collect_funding("BTCUSDT", 100, 300, limit=1, max_pages=1,
                                 provider=lambda *a: [{"fundingTime": 100, "fundingRate": ".001", "markPrice": "101"}])
        self.assertFalse(result["complete"])
        self.assertEqual(result["incomplete_reason"], "page_budget_exhausted")


class OkxFundingEvidenceTest(unittest.TestCase):
    def collect(self, settlements, mark_rows, *, funding_pages=1, funding_exhausted=True,
                mark_pages=1, mark_exhausted=True, **kwargs):
        seen = {}

        def funding_provider(inst_id, start, end, **options):
            seen["funding"] = (inst_id, start, end, options)
            return {"rows": settlements, "pages": funding_pages, "exhausted": funding_exhausted}

        def mark_price_provider(inst_id, start, end, **options):
            seen["mark"] = (inst_id, start, end, options)
            return {"rows": mark_rows, "pages": mark_pages, "exhausted": mark_exhausted}

        result = collect_okx_funding(
            SYMBOL, INST_ID, START, END,
            funding_provider=funding_provider, mark_price_provider=mark_price_provider, **kwargs
        )
        return result, seen

    def full_window(self):
        settlements = [settlement(time) for time in SETTLEMENTS]
        marks = [mark_bar(time, 62768.9 + index) for index, time in enumerate(SETTLEMENTS)]
        return settlements, marks

    def test_zero_eight_sixteen_settlements_take_the_open_of_the_bar_at_the_settlement_instant(self):
        settlements, marks = self.full_window()
        result, seen = self.collect(settlements, marks, funding_pages=3, mark_pages=4)
        self.assertTrue(result["complete"])
        self.assertIsNone(result["incomplete_reason"])
        self.assertEqual(result["gaps"], [])
        self.assertEqual(result["symbol"], SYMBOL)
        self.assertEqual(result["inst_id"], INST_ID)
        self.assertEqual(result["exchange"], "okx")
        self.assertEqual(result["market"], "linear_perpetual")
        self.assertIn("okx", result["source"].lower())
        self.assertEqual(result["mark_price_bar"], "4H")
        self.assertEqual(result["mark_price_field"], "open_at_settlement")
        self.assertEqual(result["pages"], {"funding": 3, "mark_price": 4})
        self.assertEqual(result["mark_price_source"], "okx_history_mark_price_candles")
        self.assertEqual(
            result["records"],
            [
                {"time": START, "rate": -0.00002, "mark_price": 62768.9},
                {"time": START + 8 * HOUR, "rate": -0.00002, "mark_price": 62769.9},
                {"time": START + 16 * HOUR, "rate": -0.00002, "mark_price": 62770.9},
            ],
        )
        self.assertEqual(len(result["raw_records"]), len(result["records"]))
        for raw, record in zip(result["raw_records"], result["records"]):
            self.assertEqual(int(raw["fundingTime"]), record["time"])
            self.assertEqual(float(raw["fundingRate"]), record["rate"])
            self.assertEqual(float(raw["markPrice"]), record["mark_price"])
            self.assertEqual(raw["instId"], INST_ID)
        # The frozen universe binding is passed through verbatim; nothing is rebuilt from the symbol.
        self.assertEqual(seen["funding"][:3], (INST_ID, START, END))
        self.assertEqual(seen["mark"][:3], (INST_ID, START, END))
        self.assertEqual(seen["mark"][3], {"bar": "4H", "max_pages": 200})

    def test_settlement_off_the_mark_bar_grid_never_uses_a_neighbouring_bar(self):
        off_grid = START + 7 * HOUR
        settlements = [settlement(off_grid)]
        marks = [mark_bar(START + 4 * HOUR, 1.0), mark_bar(START + 8 * HOUR, 2.0)]
        result, _ = self.collect(settlements, marks)
        self.assertFalse(result["complete"])
        self.assertEqual(result["gaps"], [{"time": off_grid, "reason": "settlement_not_on_mark_bar_grid"}])
        self.assertEqual(result["records"], [])
        self.assertEqual(result["raw_records"], [])

    def test_missing_mark_bar_is_a_gap_and_never_zero_or_interpolated(self):
        settlements = [settlement(time) for time in SETTLEMENTS]
        marks = [mark_bar(SETTLEMENTS[0]), mark_bar(SETTLEMENTS[2])]
        result, _ = self.collect(settlements, marks)
        self.assertFalse(result["complete"])
        self.assertEqual(result["gaps"], [{"time": SETTLEMENTS[1], "reason": "missing_mark_price"}])
        self.assertEqual([record["time"] for record in result["records"]], [SETTLEMENTS[0], SETTLEMENTS[2]])
        self.assertNotIn(0, [record["mark_price"] for record in result["records"]])
        self.assertEqual(len(result["raw_records"]), len(result["records"]))

    def test_unconfirmed_mark_bar_is_a_gap(self):
        settlements = [settlement(time) for time in SETTLEMENTS]
        marks = [mark_bar(time) for time in SETTLEMENTS]
        marks[1] = mark_bar(SETTLEMENTS[1], confirm="0")
        result, _ = self.collect(settlements, marks)
        self.assertFalse(result["complete"])
        self.assertEqual(result["gaps"], [{"time": SETTLEMENTS[1], "reason": "unconfirmed_mark_price"}])
        self.assertEqual([record["time"] for record in result["records"]], [SETTLEMENTS[0], SETTLEMENTS[2]])

    def test_invalid_rate_and_invalid_mark_values_are_separate_gaps(self):
        settlements = [settlement(SETTLEMENTS[0], rate="not-a-rate"), settlement(SETTLEMENTS[1])]
        marks = [mark_bar(SETTLEMENTS[0]), mark_bar(SETTLEMENTS[1], open_price=0)]
        result, _ = self.collect(settlements, marks)
        self.assertFalse(result["complete"])
        self.assertEqual(
            result["gaps"],
            [
                {"time": SETTLEMENTS[0], "reason": "invalid_settlement"},
                {"time": SETTLEMENTS[1], "reason": "invalid_mark_price"},
            ],
        )
        self.assertEqual(result["records"], [])

    def test_non_finite_rate_or_mark_is_never_written(self):
        settlements = [settlement(SETTLEMENTS[0], rate="nan"), settlement(SETTLEMENTS[1])]
        marks = [mark_bar(SETTLEMENTS[0]), mark_bar(SETTLEMENTS[1], open_price=float("nan"))]
        result, _ = self.collect(settlements, marks)
        self.assertFalse(result["complete"])
        self.assertEqual(
            result["gaps"],
            [
                {"time": SETTLEMENTS[0], "reason": "invalid_settlement"},
                {"time": SETTLEMENTS[1], "reason": "invalid_mark_price"},
            ],
        )

    def test_duplicate_or_non_advancing_funding_rows_fail_closed(self):
        settlements, marks = self.full_window()
        duplicated = [settlements[0], settlements[0], settlements[1]]
        with self.assertRaisesRegex(ValueError, "advance"):
            self.collect(duplicated, marks)
        backwards = [settlements[1], settlements[0]]
        with self.assertRaisesRegex(ValueError, "advance"):
            self.collect(backwards, marks)

    def test_page_budget_exhaustion_is_incomplete_with_the_right_reason(self):
        settlements, marks = self.full_window()
        funding_budget, _ = self.collect(settlements, marks, funding_exhausted=False)
        self.assertFalse(funding_budget["complete"])
        self.assertEqual(funding_budget["incomplete_reason"], "page_budget_exhausted")

        mark_budget, _ = self.collect(settlements, marks, mark_exhausted=False)
        self.assertFalse(mark_budget["complete"])
        self.assertEqual(mark_budget["incomplete_reason"], "mark_price_page_budget_exhausted")

        both, _ = self.collect(settlements, marks, funding_exhausted=False, mark_exhausted=False)
        self.assertFalse(both["complete"])
        self.assertEqual(both["incomplete_reason"], "page_budget_exhausted")

    def test_complete_requires_full_pagination_and_zero_gaps(self):
        settlements, marks = self.full_window()
        clean, _ = self.collect(settlements, marks)
        self.assertTrue(clean["complete"])
        self.assertIsNone(clean["incomplete_reason"])
        gapped, _ = self.collect(settlements, marks[:2])
        self.assertFalse(gapped["complete"])
        self.assertEqual(gapped["incomplete_reason"], "gaps_present")

    def test_mark_price_budget_and_bar_are_forwarded_to_the_provider(self):
        settlements, marks = self.full_window()
        _, seen = self.collect(settlements, marks, mark_price_max_pages=7, bar="1H")
        self.assertEqual(seen["mark"][3], {"bar": "1H", "max_pages": 7})
        self.assertEqual(seen["funding"][3], {"max_pages": None})

    def test_hourly_bar_grid_accepts_an_off_four_hour_settlement(self):
        off_grid = START + 7 * HOUR
        settlements = [settlement(off_grid)]
        marks = [mark_bar(off_grid, 3.0)]
        result, _ = self.collect(settlements, marks, bar="1H")
        self.assertTrue(result["complete"])
        self.assertEqual(result["records"], [{"time": off_grid, "rate": -0.00002, "mark_price": 3.0}])
        self.assertEqual(result["mark_price_bar"], "1H")

    def test_invalid_arguments_are_rejected_before_any_provider_call(self):
        calls = []

        def provider(*_args, **_kwargs):
            calls.append(1)
            return {"rows": [], "pages": 0, "exhausted": True}

        with self.assertRaisesRegex(ValueError, "interval"):
            collect_okx_funding(SYMBOL, INST_ID, END, START, funding_provider=provider, mark_price_provider=provider)
        with self.assertRaisesRegex(ValueError, "binding"):
            collect_okx_funding(SYMBOL, "", START, END, funding_provider=provider, mark_price_provider=provider)
        with self.assertRaisesRegex(ValueError, "bar"):
            collect_okx_funding(SYMBOL, INST_ID, START, END, funding_provider=provider, mark_price_provider=provider, bar="8H")
        with self.assertRaisesRegex(ValueError, "budget"):
            collect_okx_funding(SYMBOL, INST_ID, START, END, funding_provider=provider, mark_price_provider=provider, mark_price_max_pages=0)
        self.assertEqual(calls, [])

    def test_provider_payload_shape_is_validated(self):
        settlements, marks = self.full_window()
        with self.assertRaisesRegex(ValueError, "row list"):
            self.collect(None, marks)
        with self.assertRaisesRegex(ValueError, "row list"):
            self.collect(settlements, None)


if __name__ == "__main__":
    unittest.main()
