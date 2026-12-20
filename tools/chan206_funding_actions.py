#!/usr/bin/env python3
"""Isolated funding-only retrieval probe for item 206 (GitHub Actions runner).

Only performs unauthenticated GET https://fapi.binance.com/fapi/v1/fundingRate.
No retries, no source switching, no secrets, no klines. Writes one new staging
directory per run; never touches frozen library files or scripts.
"""
from __future__ import annotations
import argparse, hashlib, json, math, os, subprocess, sys, time, urllib.error, urllib.parse, urllib.request
from datetime import datetime, timezone
from pathlib import Path

SYMBOLS = ("BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "ADAUSDT", "DOGEUSDT", "LINKUSDT")
LEFT_MS = 1_781_913_600_000      # 2026-06-20T00:00:00Z
RIGHT_MS = 1_797_724_800_000     # 2026-12-20T00:00:00Z (exclusive)
END_PARAM_MS = RIGHT_MS - 1
LIMIT = 1000
STEP_MS = 28_800_000             # 8h settlement grid
JITTER_TOLERANCE_MS = 2000       # +/-2s tolerated and recorded
EXPECTED_SETTLEMENTS = (RIGHT_MS - LEFT_MS) // STEP_MS  # 549
MAX_REQUESTS = 24
ENDPOINT = "https://fapi.binance.com/fapi/v1/fundingRate"
REQUEST_TIMEOUT_S = 30

class RedirectBlockedError(Exception):
    def __init__(self, code: int, location: str | None):
        self.code = int(code)
        self.location = location
        super().__init__(f"HTTP {code} redirect blocked (location={location!r}); redirects are never followed")

class FinalUrlMismatchError(Exception):
    pass

class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse all 3xx redirects instead of following them."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise RedirectBlockedError(code, headers.get("Location") if headers else None)

EXPECTED_SCHEME = "https"
EXPECTED_HOST = "fapi.binance.com"
EXPECTED_PATH = "/fapi/v1/fundingRate"

def utc_iso(ms: int | None = None) -> str:
    if ms is None:
        return datetime.now(timezone.utc).isoformat()
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"

def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()

def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()

def script_identity() -> dict:
    script_path = Path(__file__).resolve()
    commit = None
    try:
        commit = subprocess.check_output(
            ["git", "-C", str(script_path.parents[1]), "rev-parse", "HEAD"],
            stderr=subprocess.DEVNULL, text=True, timeout=10).strip() or None
    except Exception:
        commit = None
    return {"script_path": "tools/chan206_funding_actions.py",
            "script_sha256": sha256_file(script_path),
            "script_git_commit": commit,
            "note": "actual checked-out script commit/hash; GITHUB_SHA is the workflow run ref and may point elsewhere"}

def runner_identity() -> dict:
    keys = ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "GITHUB_JOB", "GITHUB_SHA", "GITHUB_REF",
            "GITHUB_REPOSITORY", "GITHUB_WORKFLOW", "RUNNER_OS", "RUNNER_ARCH", "RUNNER_NAME",
            "RUNNER_ENVIRONMENT")
    return {k.lower(): os.environ.get(k) for k in keys}

def compress_missing(missing: list[int]) -> list[dict]:
    if not missing:
        return []
    missing = sorted(missing)
    out = []; s = p = missing[0]
    for x in missing[1:]:
        if x == p + STEP_MS:
            p = x
        else:
            out.append((s, p)); s = p = x
    out.append((s, p))
    return [{"start_ms": a, "end_ms_inclusive": b, "start_utc": utc_iso(a), "end_utc": utc_iso(b),
             "count": (b - a) // STEP_MS + 1} for a, b in out]

def request_one(symbol: str) -> dict:
    params = urllib.parse.urlencode({"symbol": symbol, "startTime": LEFT_MS,
                                     "endTime": END_PARAM_MS, "limit": LIMIT})
    url = f"{ENDPOINT}?{params}"
    req = urllib.request.Request(url, method="GET", headers={
        "User-Agent": "crypto-monitor-chan206-funding-actions/1.0",
        "Accept": "application/json",
    })
    started = utc_iso(); started_ms = int(time.time() * 1000)
    rec = {"symbol": symbol, "url": url, "requested_at_utc": started,
           "requested_at_ms": started_ms, "http_status": None, "error": None,
           "final_url": None, "final_url_checked": False, "redirects_allowed": False,
           "proxy_disabled": True,
           "response_sha256": None, "response_bytes": 0, "raw_body": b""}
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirectHandler())
        with opener.open(req, timeout=REQUEST_TIMEOUT_S) as resp:
            body = resp.read()
            rec["http_status"] = int(resp.status)
            final_url = resp.geturl()
            rec["final_url"] = final_url
            parsed_final = urllib.parse.urlsplit(final_url)
            if (parsed_final.scheme != EXPECTED_SCHEME
                    or parsed_final.hostname != EXPECTED_HOST
                    or parsed_final.port is not None
                    or parsed_final.path != EXPECTED_PATH
                    or final_url != url):
                raise FinalUrlMismatchError(
                    f"final URL mismatch: {final_url!r}; expected exact {EXPECTED_SCHEME}://{EXPECTED_HOST}{EXPECTED_PATH} with requested query")
            rec["final_url_checked"] = True
            rec["response_headers"] = {k: v for k, v in resp.headers.items()
                                       if k.lower() in ("content-type", "date", "server")}
            rec["raw_body"] = body
    except RedirectBlockedError as exc:
        rec["http_status"] = exc.code
        rec["error"] = f"redirect_blocked: {exc}"
    except FinalUrlMismatchError as exc:
        rec["error"] = f"final_url_mismatch: {exc}"
        rec["raw_body"] = b""
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read()
        except Exception:
            body = b""
        rec["http_status"] = int(exc.code)
        rec["raw_body"] = body
        rec["error"] = f"HTTP {exc.code}"
    except Exception as exc:
        rec["error"] = f"{type(exc).__name__}: {exc}"
    rec["elapsed_ms"] = int(time.time() * 1000) - started_ms
    rec["response_bytes"] = len(rec["raw_body"])
    rec["response_sha256"] = sha256_bytes(rec["raw_body"])
    return rec

def parse_and_validate(symbol: str, raw_body: bytes, http_status: int | None, req_error: str | None) -> dict:
    res = {"symbol": symbol, "status": "failed_stop", "errors": [], "records": [], "raw_records": 0,
           "http_status": http_status,
           "expected_settlements": EXPECTED_SETTLEMENTS,
           "rate_covered": 0, "rate_missing_count": EXPECTED_SETTLEMENTS,
           "rate_missing_ranges": compress_missing([LEFT_MS + i * STEP_MS for i in range(EXPECTED_SETTLEMENTS)]),
           "mark_price_nonempty_count": 0, "mark_price_missing_count": EXPECTED_SETTLEMENTS,
           "mark_price_missing_ranges": compress_missing([LEFT_MS + i * STEP_MS for i in range(EXPECTED_SETTLEMENTS)]),
           "first_time_ms": None, "first_time_utc": None, "last_time_ms": None, "last_time_utc": None,
           "jitter_max_abs_ms": 0, "jitter_tolerance_ms": JITTER_TOLERANCE_MS,
           "eight_hour_violations": [], "duplicates": [], "out_of_order": False,
           "missing_settlements_count": EXPECTED_SETTLEMENTS, "extra_settlements_count": 0,
           "funding_interval_configured_hours": 8}
    if http_status != 200 or req_error:
        res["errors"].append(f"request failed: http_status={http_status} error={req_error}")
        return res
    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except Exception as exc:
        res["errors"].append(f"invalid JSON body: {type(exc).__name__}: {exc}")
        return res
    if not isinstance(payload, list):
        res["errors"].append(f"top-level JSON is {type(payload).__name__}, expected list")
        return res
    if not payload:
        res["errors"].append("empty JSON list")
        return res
    res["raw_records"] = len(payload)
    if len(payload) > LIMIT:
        res["errors"].append(f"raw record count {len(payload)} exceeds limit {LIMIT}")
    by_grid: dict[int, dict] = {}
    last_raw_t = None
    for idx, item in enumerate(payload):
        if not isinstance(item, dict):
            res["errors"].append(f"record {idx} is not object"); continue
        for k in ("fundingTime", "fundingRate", "markPrice", "symbol"):
            if k not in item:
                res["errors"].append(f"record {idx} missing field {k}")
        if isinstance(item, dict) and item.get("symbol") != symbol:
            res["errors"].append(f"record {idx} symbol mismatch: {item.get('symbol')!r} != {symbol!r}")
        if res["errors"]:
            continue
        try:
            t = int(item["fundingTime"])
        except Exception:
            res["errors"].append(f"record {idx} fundingTime not int"); continue
        try:
            rate_raw = item["fundingRate"]
            rate_dec = float(rate_raw)
            if not math.isfinite(rate_dec):
                raise ValueError("non-finite fundingRate")
        except Exception:
            res["errors"].append(f"record {idx} invalid fundingRate"); continue
        mp_raw = item.get("markPrice")
        mp_dec = None
        if mp_raw is None or (isinstance(mp_raw, str) and mp_raw.strip() == ""):
            mp_dec = None
        else:
            try:
                mp_dec = float(mp_raw)
                if not math.isfinite(mp_dec) or mp_dec <= 0:
                    mp_dec = None
            except Exception:
                mp_dec = None
        if last_raw_t is not None and t < last_raw_t:
            res["out_of_order"] = True
        last_raw_t = t
        # nearest 8h grid point relative to LEFT_MS
        index = (t - LEFT_MS + STEP_MS // 2) // STEP_MS
        grid = LEFT_MS + index * STEP_MS
        jitter = t - grid
        if abs(jitter) > JITTER_TOLERANCE_MS:
            res["errors"].append(f"fundingTime {t} jitter {jitter} ms exceeds +/-{JITTER_TOLERANCE_MS}ms tolerance")
            continue
        res["jitter_max_abs_ms"] = max(res["jitter_max_abs_ms"], abs(jitter))
        if grid in by_grid:
            res["duplicates"].append(grid)
            continue
        by_grid[grid] = {"funding_time_ms": t, "grid_time_ms": grid, "jitter_ms": jitter,
                         "funding_rate": str(item["fundingRate"]), "mark_price": (str(mp_raw) if mp_raw is not None else None),
                         "mark_price_valid_positive": mp_dec is not None,
                         "funding_interval_hours": 8}
    expected_grids = [LEFT_MS + i * STEP_MS for i in range(EXPECTED_SETTLEMENTS)]
    missing = [g for g in expected_grids if g not in by_grid]
    extra = [g for g in by_grid if g < LEFT_MS or g >= RIGHT_MS or (g - LEFT_MS) % STEP_MS != 0]
    # 8h interval violations among consecutive observed settlement grid points
    observed = sorted(by_grid)
    for a, b in zip(observed, observed[1:]):
        if b - a != STEP_MS:
            res["eight_hour_violations"].append({"prev_ms": a, "next_ms": b, "delta_ms": b - a,
                                                 "prev_utc": utc_iso(a), "next_utc": utc_iso(b)})
    res["records"] = [by_grid[g] for g in observed]
    res["first_time_ms"] = observed[0] if observed else None
    res["first_time_utc"] = utc_iso(observed[0]) if observed else None
    res["last_time_ms"] = observed[-1] if observed else None
    res["last_time_utc"] = utc_iso(observed[-1]) if observed else None
    res["rate_covered"] = len(expected_grids) - len(missing)
    res["rate_missing_count"] = len(missing)
    res["rate_missing_ranges"] = compress_missing(missing)
    mp_missing = [g for g in expected_grids if (g not in by_grid) or not by_grid[g]["mark_price_valid_positive"]]
    res["mark_price_nonempty_count"] = EXPECTED_SETTLEMENTS - len(mp_missing)
    res["mark_price_missing_count"] = len(mp_missing)
    res["mark_price_missing_ranges"] = compress_missing(mp_missing)
    res["missing_settlements_count"] = len(missing)
    res["extra_settlements_count"] = len(extra)
    if missing:
        res["errors"].append(f"missing {len(missing)} expected settlements")
    if extra:
        res["errors"].append(f"extra/out-of-window settlements: {len(extra)}")
    if res["duplicates"]:
        res["errors"].append(f"duplicate settlement grids: {len(res['duplicates'])}")
    if res["out_of_order"]:
        res["errors"].append("records out of chronological order")
    if res["eight_hour_violations"]:
        res["errors"].append(f"8h cadence violations: {len(res['eight_hour_violations'])}")
    if res["mark_price_missing_count"]:
        res["errors"].append(f"missing/invalid markPrice at {res['mark_price_missing_count']} settlements")
    if res["raw_records"] != EXPECTED_SETTLEMENTS:
        res["errors"].append(f"raw record count {res['raw_records']} != expected {EXPECTED_SETTLEMENTS}")
    res["status"] = "passed" if not res["errors"] else "failed_stop"
    return res

def write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=("probe", "full"), default="probe")
    ap.add_argument("--out-dir", default="funding-retrieval")
    args = ap.parse_args(argv)
    out = Path(args.out_dir)
    if out.exists() and any(out.iterdir()):
        print(json.dumps({"status": "failed_stop", "error": f"output dir not empty: {out}"}), file=sys.stderr)
        return 2
    raw_dir = out / "raw"; norm_dir = out / "normalized"
    raw_dir.mkdir(parents=True, exist_ok=True); norm_dir.mkdir(parents=True, exist_ok=True)
    identity = runner_identity()
    script_id = script_identity()
    symbols = ["BTCUSDT"] if args.mode == "probe" else list(SYMBOLS)
    request_log = []
    per_symbol = {}
    normalized = {"schema_version": "chan206-funding-normalized-v1", "mode": args.mode,
                  "window": {"left_ms": LEFT_MS, "left_utc": utc_iso(LEFT_MS),
                             "right_ms_exclusive": RIGHT_MS, "right_utc_exclusive": utc_iso(RIGHT_MS),
                             "funding_times_param_ms": [LEFT_MS, END_PARAM_MS],
                             "tolerance_ms": JITTER_TOLERANCE_MS},
                  "per_symbol": {}}
    failure = None
    for sym in symbols:
        if len(request_log) >= MAX_REQUESTS:
            failure = f"request cap {MAX_REQUESTS} reached"; break
        rec = request_one(sym)
        body = rec.pop("raw_body")
        raw_path = raw_dir / f"{sym}.json"
        raw_path.write_bytes(body)
        rec["raw_file"] = f"raw/{sym}.json"
        request_log.append(rec)
        parsed = parse_and_validate(sym, body, rec.get("http_status"), rec.get("error"))
        parsed["request_url"] = rec["url"]
        per_symbol[sym] = parsed
        if parsed["status"] != "passed":
            failure = f"{sym}: " + "; ".join(parsed["errors"])
            break
        normalized["per_symbol"][sym] = {"records": parsed["records"]}
    # remove huge records from manifest per_symbol copy
    manifest_per = {}
    for sym, p in per_symbol.items():
        manifest_per[sym] = {k: v for k, v in p.items() if k != "records"}
    all_passed = (failure is None and len(per_symbol) == len(symbols)
                  and all(p["status"] == "passed" for p in per_symbol.values()))
    if args.mode == "probe":
        final_status = "probe_passed" if all_passed else "probe_failed"
    else:
        final_status = "complete" if all_passed else "failed_stop"
    now_iso = utc_iso()
    manifest = {
        "schema_version": "chan206-funding-retrieval-manifest-v1",
        "item": 206, "mode": args.mode, "status": final_status,
        "generated_at_utc": now_iso,
        "endpoint": ENDPOINT, "auth": "none (anonymous public GET; no secrets/cookies)",
        "symbols_requested": symbols, "symbols_fixed": list(SYMBOLS),
        "request_params": {"startTime": LEFT_MS, "endTime": END_PARAM_MS, "limit": LIMIT},
        "window": {"left_ms": LEFT_MS, "left_utc": utc_iso(LEFT_MS),
                   "right_ms_exclusive": RIGHT_MS, "right_utc_exclusive": utc_iso(RIGHT_MS)},
        "expected_settlements_per_symbol": EXPECTED_SETTLEMENTS,
        "settlement_step_ms": STEP_MS, "jitter_tolerance_ms": JITTER_TOLERANCE_MS,
        "requests_made": len(request_log), "request_cap": MAX_REQUESTS,
        "requests": request_log,
        "runner": identity,
        "script_identity": script_id,
        "security_controls": {
            "redirects_allowed": False,
            "proxy_disabled": True,
            "final_url_exact_assertion": "https://fapi.binance.com/fapi/v1/fundingRate with requested query only",
            "symbol_field_asserted_per_record": True,
            "no_retries": True,
        },
        "per_symbol": manifest_per,
        "failure": failure,
        "all_checks_passed": all_passed,
    }
    # write request-log + normalized + manifest
    write_json(raw_dir / "request-log.json", {"schema_version": "chan206-funding-request-log-v1",
                                              "generated_at_utc": now_iso, "runner": identity,
                                              "requests": request_log})
    write_json(norm_dir / "funding.json", normalized)
    manifest_path = out / "funding-retrieval-manifest.json"
    write_json(manifest_path, manifest)
    manifest_sha = sha256_file(manifest_path)
    summary = {
        "schema_version": "chan206-funding-summary-v1",
        "item": 206, "mode": args.mode, "status": final_status,
        "generated_at_utc": now_iso,
        "all_checks_passed": all_passed,
        "requests_made": len(request_log),
        "http_statuses": {sym: per_symbol[sym].get("http_status") for sym in per_symbol},
        "records_raw": {sym: per_symbol[sym].get("raw_records") for sym in per_symbol},
        "records_validated": {sym: len(per_symbol[sym].get("records", [])) for sym in per_symbol},
        "mark_price_nonempty_count": {sym: per_symbol[sym].get("mark_price_nonempty_count") for sym in per_symbol},
        "mark_price_missing_count": {sym: per_symbol[sym].get("mark_price_missing_count") for sym in per_symbol},
        "rate_covered": {sym: per_symbol[sym].get("rate_covered") for sym in per_symbol},
        "rate_missing_count": {sym: per_symbol[sym].get("rate_missing_count") for sym in per_symbol},
        "jitter_max_abs_ms": {sym: per_symbol[sym].get("jitter_max_abs_ms") for sym in per_symbol},
        "failure": failure,
        "runner": identity,
        "script_identity": script_id,
        "manifest_sha256": manifest_sha,
        "normalized_funding_sha256": sha256_file(norm_dir / "funding.json"),
        "request_log_sha256": sha256_file(raw_dir / "request-log.json"),
        "note": "Raw pages retained; no secrets; no klines; baseline files untouched.",
    }
    summary_path = out / "summary.json"
    write_json(summary_path, summary)
    # SHA256SUMS over every file except SHA256SUMS itself (includes summary.json)
    sums = []
    for p in sorted(out.rglob("*")):
        if p.is_file() and p.name != "SHA256SUMS":
            sums.append(f"{sha256_file(p)}  {p.relative_to(out).as_posix()}")
    (out / "SHA256SUMS").write_text("\n".join(sums) + "\n", encoding="utf-8")
    print(json.dumps({"status": final_status, "mode": args.mode, "requests_made": len(request_log),
                      "summary_sha256": sha256_file(summary_path),
                      "sha256sums_sha256": sha256_file(out / "SHA256SUMS"),
                      "manifest_sha256": manifest_sha,
                      "failure": failure}, ensure_ascii=False))
    return 0 if all_passed else 2

if __name__ == "__main__":
    raise SystemExit(main())
