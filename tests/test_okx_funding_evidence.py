"""OKX funding evidence must pass the real frozen contract gate, not a self-test.

The evidence file is produced by ``research_funding_data.collect_okx_funding``
and then handed to ``validation_account.load_contract`` / ``load_funding``.
Every tamper case below re-hashes the file so the rejection can only come from
the contract semantics themselves, never from a stale hash.
"""

import argparse
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from research_funding_data import collect_okx_funding
from validation_account import load_contract, load_funding

HOUR = 60 * 60 * 1000
START = 1719792000000  # 2024-07-01T00:00:00Z
END = START + 24 * HOUR
SETTLEMENTS = (START, START + 8 * HOUR, START + 16 * HOUR)
SYMBOLS = ("BTCUSDT", "ETHUSDT")
EXECUTION = dict(
    initial_equity=10000,
    risk_fraction=0.001,
    max_positions=2,
    max_risk_fraction=0.01,
    direction_risk_fraction={"long": 0.01, "short": 0.01},
    fee_rate=0.001,
    slippage_bps=2,
    max_hold_bars=1,
    reward_risk=2,
    stop_mode="structure_atr",
    return_model="linear_usdm_v1",
)


def build_evidence(symbol, inst_id):
    settlements = [
        {"timestamp": time, "funding_rate": "-0.00002", "source": "okx_historical_archive"}
        for time in SETTLEMENTS
    ]
    marks = [
        {"timestamp": time, "open": 62768.9 + index, "confirm": "1", "source": "okx_history_mark_price_candles"}
        for index, time in enumerate(SETTLEMENTS)
    ]

    def funding_provider(_inst_id, _start, _end, **_options):
        return {"rows": settlements, "pages": 1, "exhausted": True}

    def mark_price_provider(_inst_id, _start, _end, **_options):
        return {"rows": marks, "pages": 1, "exhausted": True}

    return collect_okx_funding(
        symbol, inst_id, START, END,
        funding_provider=funding_provider, mark_price_provider=mark_price_provider,
    )


class OkxFundingEvidenceTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.paths = {}
        for symbol, inst_id in (("BTCUSDT", "BTC-USDT-SWAP"), ("ETHUSDT", "ETH-USDT-SWAP")):
            path = self.directory / f"okx_{symbol}.json"
            path.write_text(json.dumps(build_evidence(symbol, inst_id)), encoding="utf-8")
            self.paths[symbol] = path
        self.write_contract()

    def write_contract(self, symbols=SYMBOLS):
        contract = dict(
            schema_version=1,
            research_only=True,
            mark_frequency="bar_close",
            execution=dict(EXECUTION),
            funding_evidence={
                "okx": {
                    symbol: {
                        "path": str(self.paths[symbol]),
                        "sha256": hashlib.sha256(self.paths[symbol].read_bytes()).hexdigest(),
                    }
                    for symbol in symbols
                }
            },
        )
        self.contract_path = self.directory / "account_contract.json"
        self.contract_path.write_text(json.dumps(contract), encoding="utf-8")

    def args(self):
        return argparse.Namespace(
            account_contract=str(self.contract_path),
            account_contract_sha256=None,
            return_model="linear_usdm_v1",
            holding_limit_convention="entry_bar_is_first",
            fee_rate=0.001,
            max_hold_bars=1,
            reward_risk=2,
        )

    def load(self, symbols=SYMBOLS):
        contract, sha, directory = load_contract(self.args())
        funding, hashes = load_funding(contract, directory, "okx", list(symbols))
        return contract, sha, funding, hashes

    def rewrite(self, symbol, mutate):
        payload = json.loads(self.paths[symbol].read_text(encoding="utf-8"))
        mutate(payload)
        self.paths[symbol].write_text(json.dumps(payload), encoding="utf-8")
        self.write_contract()

    def test_generated_evidence_is_accepted_by_the_real_contract_gate(self):
        contract, sha, funding, hashes = self.load()
        self.assertEqual(sha, hashlib.sha256(self.contract_path.read_bytes()).hexdigest())
        self.assertEqual(sorted(funding), sorted(SYMBOLS))
        for symbol in SYMBOLS:
            payload = funding[symbol]
            self.assertEqual(payload["symbol"], symbol)
            self.assertEqual(payload["exchange"], "okx")
            self.assertEqual(payload["market"], "linear_perpetual")
            self.assertTrue(payload["complete"])
            self.assertEqual(payload["gaps"], [])
            self.assertEqual(payload["mark_price_field"], "open_at_settlement")
            self.assertEqual(payload["inst_id"], f"{symbol[:-4]}-USDT-SWAP")
            self.assertEqual(len(payload["records"]), 3)
            self.assertEqual(hashes[symbol], hashlib.sha256(self.paths[symbol].read_bytes()).hexdigest())

    def test_tampered_mark_price_without_rehash_is_rejected_by_hash_drift(self):
        self.rewrite("BTCUSDT", lambda payload: payload["raw_records"][0].update(markPrice=1.0))
        self.write_contract()
        # Re-hash is intentionally skipped: the frozen binding must catch the drift.
        contract = json.loads(self.contract_path.read_text(encoding="utf-8"))
        contract["funding_evidence"]["okx"]["BTCUSDT"]["sha256"] = "0" * 64
        self.contract_path.write_text(json.dumps(contract), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "hash drift"):
            self.load()

    def test_rehashed_mark_price_tamper_is_rejected_by_raw_normalized_mismatch(self):
        self.rewrite("BTCUSDT", lambda payload: payload["raw_records"][0].update(markPrice=1.0))
        with self.assertRaisesRegex(ValueError, "mismatch"):
            self.load()

    def test_rehashed_normalized_mark_price_tamper_is_rejected(self):
        self.rewrite("BTCUSDT", lambda payload: payload["records"][0].update(mark_price=1.0))
        with self.assertRaisesRegex(ValueError, "mismatch"):
            self.load()

    def test_rehashed_duplicate_settlement_is_rejected(self):
        def duplicate(payload):
            payload["raw_records"].append(dict(payload["raw_records"][0]))
            payload["records"].append(dict(payload["records"][0]))

        self.rewrite("BTCUSDT", duplicate)
        with self.assertRaisesRegex(ValueError, "mismatch"):
            self.load()

    def test_missing_symbol_binding_is_rejected(self):
        self.write_contract(symbols=("BTCUSDT",))
        with self.assertRaisesRegex(ValueError, "frozen requested universe"):
            self.load()

    def test_incomplete_evidence_is_rejected_even_when_rehashed(self):
        self.rewrite("BTCUSDT", lambda payload: payload.update(complete=False))
        with self.assertRaisesRegex(ValueError, "complete original funding source evidence"):
            self.load()

    def test_gap_bearing_evidence_is_rejected_even_when_rehashed(self):
        self.rewrite("BTCUSDT", lambda payload: payload.update(gaps=[{"time": START, "reason": "missing_mark_price"}]))
        with self.assertRaisesRegex(ValueError, "complete original funding source evidence"):
            self.load()

    def test_wrong_symbol_or_venue_is_rejected_even_when_rehashed(self):
        for field, value in (("symbol", "SOLUSDT"), ("exchange", "binance"), ("market", "spot")):
            with self.subTest(field=field):
                self.setUp()
                self.rewrite("BTCUSDT", lambda payload, field=field, value=value: payload.update({field: value}))
                with self.assertRaisesRegex(ValueError, "funding"):
                    self.load()

    def test_source_without_okx_is_rejected_even_when_rehashed(self):
        self.rewrite("BTCUSDT", lambda payload: payload.update(source="Binance /fapi/v1/fundingRate"))
        with self.assertRaisesRegex(ValueError, "complete original funding source evidence"):
            self.load()

    def test_contract_hash_drift_is_rejected(self):
        args = self.args()
        args.account_contract_sha256 = "0" * 64
        with self.assertRaisesRegex(ValueError, "contract hash drift"):
            load_contract(args)


if __name__ == "__main__":
    unittest.main()
