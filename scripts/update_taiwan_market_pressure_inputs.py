#!/usr/bin/env python3
"""Refresh official margin and VIX inputs; never calculate a pressure light."""

from __future__ import annotations

import argparse
import json
import math
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from onecool_os.market.taiwan_calendar import latest_twse_session
from onecool_os.market.taiwan_market_inputs import (
    OUTPUT_PATH,
    collect_market_pressure_inputs,
    write_market_pressure_inputs,
)


def expected_as_of(root: Path, explicit: str | None, *, now: datetime | None = None) -> str:
    """Use the completed TWSE session, independent of the last valid Screen.

    A failed Screen refresh must not make the pressure-input adapter request
    yesterday's VIX and margin data indefinitely.
    """
    if explicit:
        return explicit
    now = now or datetime.now(ZoneInfo("Asia/Taipei"))
    day = now.date()
    if now.hour < 14:
        day -= timedelta(days=1)
    return latest_twse_session(day).isoformat()


def retain_verified_volatility(root: Path, payload: dict) -> dict:
    failed = payload["sources"]["volatility"]
    if failed.get("status") != "FETCH_FAILED":
        return payload
    try:
        previous = json.loads((root / OUTPUT_PATH).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return payload
    if not isinstance(previous, dict):
        return payload
    session = payload["requested_as_of"]
    cached = (previous.get("sources") or {}).get("volatility") or {}
    if (
        previous.get("requested_as_of") != session
        or cached.get("status") != "VERIFIED"
        or cached.get("as_of") != session
        or cached.get("value_basis") != "LAST_1_MIN_AVG"
        or not isinstance(cached.get("value"), (float, int))
        or not math.isfinite(cached["value"])
        or cached["value"] <= 0
    ):
        return payload

    payload["sources"]["volatility"] = cached
    payload["issues"] = [issue for issue in payload["issues"] if issue != "volatility:FETCH_FAILED"]
    payload["status"] = "UPDATE_INCOMPLETE" if payload["issues"] else "READY"
    payload["volatility_refresh"] = {
        "status": "RETAINED_VERIFIED_CACHE",
        "error": failed.get("error"),
    }
    return payload


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("."))
    parser.add_argument("--as-of")
    parser.add_argument("--attempts", type=int, default=1)
    parser.add_argument("--interval-seconds", type=int, default=0)
    args = parser.parse_args()
    as_of = expected_as_of(args.root, args.as_of)
    payload = collect_market_pressure_inputs(
        as_of, attempts=args.attempts, interval_seconds=args.interval_seconds
    )
    payload = retain_verified_volatility(args.root, payload)
    write_market_pressure_inputs(args.root, payload)
    print(json.dumps(payload, ensure_ascii=False))
    return 0 if payload["status"] == "READY" else 1


if __name__ == "__main__":
    raise SystemExit(main())
