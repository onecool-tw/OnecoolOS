"""Update the GitHub-cached Onecool Market Dashboard after each US session."""

from __future__ import annotations

import argparse
import json
import os
import logging
from time import sleep
from datetime import UTC, date, datetime, time, timedelta
from math import isclose
from pathlib import Path
from zoneinfo import ZoneInfo

from onecool_os.market.dashboard import (
    DASHBOARD_ACTION_REFRESH_GROUPS,
    INNOVATION_OPTION_POLICY,
    INNOVATION_OPTION_SYMBOLS,
    MARKET_SYMBOLS,
    US_PORTFOLIO_CTA_SYMBOLS,
    MarketSymbol,
    build_dashboard_payload,
    dashboard_record,
    retired_security_record,
    apply_portfolio_security_lifecycle,
)
from onecool_os.market.etf_cta import (
    AlphaVantageClient,
    apply_corporate_actions,
    calculate_cta,
    has_new_price_anomaly,
    merge_and_adjust,
    read_history,
    write_history,
)
from onecool_os.market.history_bootstrap import YahooHistoryBootstrapper
from onecool_os.market.us_breakout_scan import (
    PORTFOLIO_SYMBOLS,
    build_breakout_scan_payload,
    fetch_yahoo_breakout_inputs,
)
from onecool_os.market.us_portfolio_scores import build_portfolio_score_payload
from onecool_os.market.reviewed_us_fundamentals import load_reviewed_fundamentals
from onecool_os.market.us_stock_quality import apply_us_super_growth_quality_gate
from onecool_os.market.tiingo_eod import TiingoEODClient
from onecool_os.market.session_cutoff import completed_daily_bars


CORE_ALPHA_FALLBACK_SYMBOLS = {
    "SPY", "QQQ", "DIA", "SOXX", "NVDA",
    *PORTFOLIO_SYMBOLS, *INNOVATION_OPTION_SYMBOLS,
}
ADJUSTED_HISTORY_SOURCES = {
    "yahoo_finance_adjusted_fallback",
}


def _same_cutoff_validation_regression(previous: dict, current: dict) -> bool:
    """Do not replace a verified subset with more failures for the same session."""
    if previous.get("expected_as_of") != current.get("expected_as_of"):
        return False
    return (
        int(current.get("data_validation_failed_count", 0))
        > int(previous.get("data_validation_failed_count", 0))
        or int(current.get("validated_count", 0))
        < int(previous.get("validated_count", 0))
    )
DIVIDEND_ABS_TOLERANCE = 1e-3
MINOR_DIVIDEND_ABS_TOLERANCE = 5e-3
MINOR_DIVIDEND_REL_TOLERANCE = 1e-2
INNOVATION_OPTION_CONFIGS = {
    "TSLA": next(item for item in MARKET_SYMBOLS if item.symbol == "TSLA"),
    "SPCX": MarketSymbol("SPCX", "SPCX", "US", "innovation_option"),
}
US_MARKET_TIME_ZONE = ZoneInfo("America/New_York")
US_DAILY_BAR_READY_TIME = time(16, 15)
# https://www.nyse.com/trade/hours-calendars (2026 Christmas Day)
US_CASH_SESSION_CLOSURES = frozenset({date(2026, 12, 25)})


def _supports_corporate_action_validation(config) -> bool:
    """Limit cross-provider action checks to supported US-listed securities."""

    return config.market == "US" and not config.provider_symbol.startswith("^")


def _us_session_repair_candidate(reference_time=None) -> date:
    """Return the latest weekday that may have a completed US cash session.

    This is only a trigger for an independent-provider repair attempt.  Market
    holidays remain safe: a provider with no bar for that date leaves history
    unchanged, and the strict common-cutoff validation still decides whether
    publication is allowed.
    """

    now = reference_time or datetime.now(UTC)
    if now.tzinfo is None:
        raise ValueError("reference_time must be timezone-aware")
    local = now.astimezone(US_MARKET_TIME_ZONE)
    candidate = local.date()
    if local.time() < US_DAILY_BAR_READY_TIME:
        candidate -= timedelta(days=1)
    while candidate.weekday() >= 5 or candidate in US_CASH_SESSION_CLOSURES:
        candidate -= timedelta(days=1)
    return candidate


def _completed_symbol_bars(config, bars, reference_time=None):
    if config.symbol == "BTC":
        now = reference_time or datetime.now(UTC)
        if now.tzinfo is None:
            raise ValueError("reference_time must be timezone-aware")
        # Yahoo crypto daily bars are UTC days. Today's bar is provisional.
        cutoff = now.astimezone(UTC).date()
        return [bar for bar in bars if bar.trading_date < cutoff]
    if config.market == "US":
        return [bar for bar in bars if bar.trading_date not in US_CASH_SESSION_CLOSURES]
    return completed_daily_bars(bars, config.market, reference_time)


def _repair_btc_week_close(config, history, bootstrapper, reference_time=None):
    if config.symbol != "BTC":
        return history
    now = reference_time or datetime.now(UTC)
    yesterday = now.astimezone(UTC).date() - timedelta(days=1)
    sunday = yesterday - timedelta(days=(yesterday.weekday() - 6) % 7)
    if not history:
        return history
    # Both the last completed week and the latest completed UTC day matter.
    # A present Sunday must not hide a later null/missing Yahoo daily row.
    targets = sorted({day for day in (sunday, yesterday)
                      if day >= min(bar.trading_date for bar in history)})
    if all(any(bar.trading_date == day for bar in history) for day in targets):
        return history
    # A short-range provider response can omit a completed Sunday. Retry with
    # a wider window, preserving actual observations and never synthesizing.
    try:
        incoming = bootstrapper.fetch_raw_daily(config.provider_symbol, period="1mo")
        completed = _completed_symbol_bars(config, incoming, now)
        if completed:
            history = merge_and_adjust(history, completed)
    except Exception:
        pass
    for day in targets:
        if any(bar.trading_date == day for bar in history):
            continue
        fetch_exact = getattr(bootstrapper, "fetch_btc_completed_day", None)
        if fetch_exact is not None:
            for attempt in range(3):
                try:
                    incoming = [bar for bar in fetch_exact(day)
                                if bar.trading_date == day]
                    if incoming:
                        history = merge_and_adjust(
                            history, _completed_symbol_bars(config, incoming, now)
                        )
                        break
                    logging.warning("BTC exact-day repair %s attempt %s: no valid row", day, attempt + 1)
                except Exception as exc:
                    logging.warning("BTC exact-day repair %s attempt %s: %s", day, attempt + 1, type(exc).__name__)
                if attempt < 2:
                    sleep(2)
    return history


def _incomplete_us_session_date(
    reference_time: datetime | None = None,
) -> date | None:
    """Return the New York date whose regular session is not safely complete."""

    current = reference_time or datetime.now(UTC)
    if current.tzinfo is None:
        raise ValueError("reference_time must be timezone-aware")
    new_york = current.astimezone(US_MARKET_TIME_ZONE)
    if new_york.weekday() >= 5 or new_york.time() >= US_DAILY_BAR_READY_TIME:
        return None
    return new_york.date()


def _drop_incomplete_us_session(
    config: MarketSymbol,
    bars: list,
    incomplete_session: date | None,
) -> list:
    """Discard a provider's provisional current-session daily bar."""

    is_us_session_symbol = config.market == "US" or config.symbol in {"VIX", "DXY", "US30Y"}
    if (
        incomplete_session is None
        or not is_us_session_symbol
        or not bars
        or bars[-1].trading_date != incomplete_session
    ):
        return bars
    return bars[:-1]


def _innovation_option_state(config, history: list) -> dict:
    """Return a daily display row without inventing immature CTA values."""

    weekly_observations = len({
        (bar.trading_date.isocalendar().year, bar.trading_date.isocalendar().week)
        for bar in history
    })
    base = {
        "symbol": config.symbol,
        "as_of": history[-1].trading_date.isoformat(),
        "current_price": round(float(history[-1].adjusted_close), 6),
        "daily_observations": len(history),
        "weekly_observations": weekly_observations,
        "classification": INNOVATION_OPTION_POLICY["classification"],
        "holding_rule": INNOVATION_OPTION_POLICY["holding_rule"],
        "exit_rule": INNOVATION_OPTION_POLICY["exit_rule"],
    }
    if len(history) < 200 or weekly_observations < 50:
        return {
            **base,
            "data_status": "ACCUMULATING",
            "weekly_entry_status": "UNKNOWN",
            "daily_risk_status": "UNKNOWN",
            "display_action": "資料累積中；不得建立CTA訊號",
            "required_daily_observations": 200,
            "required_weekly_observations": 50,
        }

    result = calculate_cta(config.symbol, history)
    weekly = result.weekly_cross
    daily = result.daily_cross
    if weekly.cross_status == "GOLDEN":
        entry_status = "NEW_ENTRY_ELIGIBLE"
        action = "週線剛翻多：可建立小比例長期部位"
    elif weekly.alignment == "GOLDEN":
        entry_status = "ENTRY_ELIGIBLE"
        action = "週線多頭：既有小部位長期持有"
    else:
        entry_status = "NO_NEW_ENTRY"
        action = "週線空頭：停止新增；既有小部位不自動賣出，檢核投資邏輯"
    daily_status = (
        "BULLISH" if daily.alignment == "GOLDEN" else
        "BEARISH" if daily.alignment == "DEATH" else "NEUTRAL"
    )
    return {
        **base,
        "data_status": "READY",
        "weekly_entry_status": entry_status,
        "daily_risk_status": daily_status,
        "display_action": action,
        "weekly_ma30": result.weekly_30ma,
        "weekly_ma50": result.weekly_50ma,
        "daily_sma50": result.daily_50ma,
        "daily_sma200": result.daily_200ma,
        "weekly_cross": result.weekly_cross.__dict__,
        "daily_cross": result.daily_cross.__dict__,
    }


def _action_map(bars: list) -> dict:
    return {
        bar.trading_date: (bar.dividend, bar.split_factor)
        for bar in bars
        if bar.dividend or bar.split_factor != 1.0
    }


def _dividend_on_latest_share_basis(
    trading_date: date, dividend: float, actions: dict
) -> float:
    """Convert a raw historical dividend to the latest post-split share basis.

    Yahoo reports historical dividends on the current share basis, while Alpha
    Vantage reports the cash amount that was paid at the time.  Reconcile the
    two only after applying every later split reported in the same authoritative
    corporate-action history.
    """

    cumulative_split = 1.0
    for action_date, (_, split_factor) in actions.items():
        if action_date > trading_date and split_factor != 1.0:
            cumulative_split *= split_factor
    return dividend / cumulative_split


def _corporate_action_discrepancies(
    bars: list, authoritative: dict
) -> tuple[list[str], list[str]]:
    if not bars:
        return ["history is empty"], []
    yahoo_actions = _action_map(bars)
    first_date = bars[0].trading_date
    last_date = bars[-1].trading_date
    alpha_actions = {
        day: values
        for day, values in authoritative.items()
        if first_date <= day <= last_date
        and (values[0] or values[1] != 1.0)
    }
    mismatches = []
    minor_differences = []
    for day in sorted(yahoo_actions.keys() | alpha_actions.keys()):
        yahoo_dividend, yahoo_split = yahoo_actions.get(day, (0.0, 1.0))
        alpha_raw_dividend, alpha_split = alpha_actions.get(day, (0.0, 1.0))
        alpha_split_adjusted_dividend = _dividend_on_latest_share_basis(
            day, alpha_raw_dividend, alpha_actions
        )
        # Alpha Vantage has returned both payment-date and latest-share-basis
        # dividends across symbols and API revisions.  Compare both legitimate
        # representations with Yahoo and retain the closer one.  A genuine
        # provider gap still fails below because neither representation will
        # satisfy the absolute/relative tolerance.
        alpha_dividend = min(
            (alpha_raw_dividend, alpha_split_adjusted_dividend),
            key=lambda value: abs(yahoo_dividend - value),
        )
        if not isclose(
            yahoo_dividend,
            alpha_dividend,
            abs_tol=DIVIDEND_ABS_TOLERANCE,
        ):
            difference = abs(yahoo_dividend - alpha_dividend)
            relative_difference = difference / max(
                abs(yahoo_dividend), abs(alpha_dividend), 1e-12
            )
            detail = (
                f"{day}: dividend yahoo={yahoo_dividend:.12g} "
                f"alpha={alpha_dividend:.12g} "
                f"difference={difference:.6f}"
            )
            if (
                difference <= MINOR_DIVIDEND_ABS_TOLERANCE
                and relative_difference <= MINOR_DIVIDEND_REL_TOLERANCE
            ):
                minor_differences.append(detail)
            else:
                mismatches.append(detail)
        if not isclose(yahoo_split, alpha_split, abs_tol=1e-6):
            mismatches.append(
                f"{day}: split yahoo={yahoo_split} alpha={alpha_split}"
            )
    return mismatches, minor_differences


def _corporate_action_mismatches(
    bars: list, authoritative: dict
) -> list[str]:
    """Return only material differences that must block publication."""

    mismatches, _ = _corporate_action_discrepancies(bars, authoritative)
    return mismatches


def _alpha_price_fallback(
    config,
    existing: list,
    client: AlphaVantageClient | None,
    *,
    refresh_actions: bool,
) -> list:
    if config.symbol not in CORE_ALPHA_FALLBACK_SYMBOLS or client is None:
        raise RuntimeError(
            f"Yahoo Finance failed and no Alpha Vantage fallback is "
            f"available for {config.symbol}"
        )
    if not existing or any(
        bar.source in ADJUSTED_HISTORY_SOURCES for bar in existing
    ):
        raise RuntimeError(
            f"{config.symbol} needs a complete raw-history rebuild before "
            "Alpha Vantage compact fallback can be used"
        )
    daily = client.fetch_daily(config.provider_symbol, outputsize="compact")
    combined = merge_and_adjust(existing, daily)
    combined = apply_corporate_actions(combined, _action_map(existing))
    if refresh_actions or has_new_price_anomaly(existing, daily):
        combined = apply_corporate_actions(
            combined,
            client.fetch_actions(config.provider_symbol),
            authoritative=True,
        )
    return merge_and_adjust([], combined)


def _same_trading_calendar(history: list, reference: list, *, lookback: int = 252) -> bool:
    """Match the scoring engine's strict recent-session calendar contract."""

    if not history or not reference:
        return False
    return [bar.trading_date for bar in history[-lookback:]] == [
        bar.trading_date for bar in reference[-lookback:]
    ]


def update(
    root: Path,
    api_key: str,
    *,
    bootstrapper: YahooHistoryBootstrapper | None = None,
    refresh_action_symbols: set[str] | None = None,
    refresh_us_scan: bool = False,
    breakout_input_loader=None,
    reference_time: datetime | None = None,
) -> dict:
    """Use raw Yahoo prices, AV action validation, and core AV fallback."""

    effective_reference_time = reference_time or datetime.now(UTC)
    data_dir = root / "data" / "market" / "dashboard"
    history_dir = data_dir / "history"
    client = AlphaVantageClient(api_key) if api_key else None
    history_bootstrapper = bootstrapper or YahooHistoryBootstrapper()
    staged = []
    records = []
    providers: dict[str, str] = {}
    innovation_histories: dict[str, list] = {}
    incomplete_us_session = _incomplete_us_session_date(reference_time)

    action_validation = []
    # Fetch and calculate every symbol before replacing any successful cache.
    for config in MARKET_SYMBOLS:
        retired = retired_security_record(
            config, next((history[-1].trading_date.isoformat()
                          for item, history in staged if item.symbol == "SPY"), "")
        )
        if retired is not None:
            records.append(retired)
            providers[config.symbol] = "confirmed_security_lifecycle; no_price_fetch"
            continue
        existing = _completed_symbol_bars(
            config, read_history(history_dir / f"{config.symbol}.csv"), reference_time
        )
        needs_raw_rebuild = (
            not existing
            or any(
                bar.source in ADJUSTED_HISTORY_SOURCES
                for bar in existing
            )
        )
        try:
            incoming = history_bootstrapper.fetch_raw_daily(
                config.provider_symbol,
                period="5y" if needs_raw_rebuild else "10d",
            )
            incoming = _drop_incomplete_us_session(
                config, incoming, incomplete_us_session
            )
            incoming = _completed_symbol_bars(config, incoming, reference_time)
            # A newly reported split can make cached bars from a fallback
            # provider use a different historical price scale from Yahoo's
            # back-adjusted OHLC. Rebuild the complete Yahoo series so moving
            # averages never mix pre- and post-split scales.
            new_split = any(
                bar.split_factor != 1.0 for bar in incoming
            )
            mixed_provider_cache = any(
                bar.source != "yahoo_finance_raw" for bar in existing
            )
            if new_split and existing and mixed_provider_cache:
                incoming = history_bootstrapper.fetch_raw_daily(
                    config.provider_symbol, period="5y"
                )
                incoming = _drop_incomplete_us_session(
                    config, incoming, incomplete_us_session
                )
                incoming = _completed_symbol_bars(
                    config, incoming, reference_time
                )
                base = []
                providers[config.symbol] = (
                    "yahoo_finance_raw_full_rebuild_after_split"
                )
            else:
                base = [] if needs_raw_rebuild else _drop_incomplete_us_session(
                    config, existing, incomplete_us_session
                )
                providers[config.symbol] = "yahoo_finance_raw"
            anomaly = has_new_price_anomaly(base, incoming)
            history = merge_and_adjust(base, incoming)
        except Exception:
            history = _alpha_price_fallback(
                config,
                existing,
                client,
                refresh_actions=(
                    config.symbol in (refresh_action_symbols or set())
                ),
            )
            providers[config.symbol] = "alpha_vantage_fallback"
            anomaly = False
            history = _drop_incomplete_us_session(
                config, history, incomplete_us_session
            )

        repair_candidate = _us_session_repair_candidate(reference_time)
        if (
            (
                config.symbol in CORE_ALPHA_FALLBACK_SYMBOLS
                or config.symbol in INNOVATION_OPTION_SYMBOLS
            )
            and client is not None
            and history
            and history[-1].trading_date < repair_candidate
        ):
            try:
                repaired = _alpha_price_fallback(
                    config, history, client, refresh_actions=False
                )
                repaired = _drop_incomplete_us_session(
                    config, repaired, incomplete_us_session
                )
                if repaired and repaired[-1].trading_date > history[-1].trading_date:
                    history = repaired
                    providers[config.symbol] = (
                        "yahoo_finance_raw+alpha_vantage_latest_session_repair"
                    )
            except Exception as exc:
                logging.warning(
                    "%s latest-session repair for %s failed: %s",
                    config.symbol,
                    repair_candidate,
                    type(exc).__name__,
                )

        history = _repair_btc_week_close(config, history, history_bootstrapper, reference_time)

        # Yahoo can return HTTP success while omitting an isolated completed
        # session. Portfolio scoring intentionally requires the exact SPY
        # calendar, so repair only those gaps from the independent price
        # provider instead of weakening validation or publishing null scores.
        spy_history = next((h for c, h in staged if c.symbol == "SPY"), [])
        if (
            config.symbol in PORTFOLIO_SYMBOLS
            and spy_history
            and not _same_trading_calendar(history, spy_history)
            and client is not None
        ):
            try:
                repaired = _alpha_price_fallback(
                    config, history, client, refresh_actions=False
                )
                repaired = _drop_incomplete_us_session(
                    config, repaired, incomplete_us_session
                )
                if _same_trading_calendar(repaired, spy_history):
                    history = repaired
                    providers[config.symbol] = (
                        "yahoo_finance_raw+alpha_vantage_gap_repair"
                    )
                else:
                    providers[config.symbol] = (
                        "yahoo_finance_raw_gap_unrepaired"
                    )
            except Exception:
                providers[config.symbol] = "yahoo_finance_raw_gap_unrepaired"

        should_validate_actions = (
            _supports_corporate_action_validation(config)
            and (
                config.symbol in (refresh_action_symbols or set())
                or anomaly
            )
        )
        if should_validate_actions:
            if client is None:
                raise RuntimeError(
                    "ALPHA_VANTAGE_API_KEY is required for scheduled "
                    "corporate-action validation"
                )
            alpha_actions = client.fetch_actions(config.provider_symbol)
            mismatches, minor_differences = _corporate_action_discrepancies(
                history, alpha_actions
            )
            if mismatches:
                raise RuntimeError(
                    f"Corporate Action Mismatch for {config.symbol}: "
                    + "; ".join(mismatches[:10])
                )
            validation = {
                "symbol": config.symbol,
                "status": (
                    "MATCHED_WITH_MINOR_PROVIDER_DIFFERENCE"
                    if minor_differences else "MATCHED"
                ),
                "source_a": "yahoo_finance_raw",
                "source_b": "alpha_vantage",
                "as_of": history[-1].trading_date.isoformat(),
            }
            if minor_differences:
                validation["minor_differences"] = minor_differences
                validation["minor_difference_policy"] = (
                    "non_blocking_only_when_absolute_difference_lte_0.005_"
                    "and_relative_difference_lte_1pct"
                )
            action_validation.append(validation)

        if config.symbol in {"VIX", "DXY", "US30Y"}:
            # SPY is loaded first. Context markets may publish on a different
            # calendar; never include a bar beyond the report's US session.
            spy_history = next((h for c, h in staged if c.symbol == "SPY"), [])
            history = [b for b in history if spy_history and
                       b.trading_date <= spy_history[-1].trading_date]
        # Fallback providers must obey the same calendar as primary/cache data.
        history = _completed_symbol_bars(config, history, reference_time)
        staged.append((config, history))
        if config.symbol in INNOVATION_OPTION_SYMBOLS:
            innovation_histories[config.symbol] = history
        result = calculate_cta(
            config.symbol,
            history,
            required_weekly_close_weekday=(
                6 if config.symbol == "BTC" else None
            ),
        )
        records.append(dashboard_record(config, result))

    # SPCX has less than 50 completed weeks after its 2026 IPO.  Collect and
    # publish its maturity state without weakening the shared CTA engine.
    spcx = INNOVATION_OPTION_CONFIGS["SPCX"]
    spcx_existing = read_history(history_dir / "SPCX.csv")
    spcx_incoming = history_bootstrapper.fetch_raw_daily(
        spcx.provider_symbol, period="5y" if not spcx_existing else "10d"
    )
    spcx_incoming = _drop_incomplete_us_session(
        spcx, spcx_incoming, incomplete_us_session
    )
    spcx_existing = _drop_incomplete_us_session(
        spcx, spcx_existing, incomplete_us_session
    )
    spcx_history = merge_and_adjust(spcx_existing, spcx_incoming)
    providers["SPCX"] = "yahoo_finance_raw"
    repair_candidate = _us_session_repair_candidate(reference_time)
    if (
        client is not None
        and spcx_history
        and spcx_history[-1].trading_date < repair_candidate
    ):
        try:
            repaired = _alpha_price_fallback(
                spcx, spcx_history, client, refresh_actions=False
            )
            repaired = _drop_incomplete_us_session(
                spcx, repaired, incomplete_us_session
            )
            if (
                repaired
                and repaired[-1].trading_date > spcx_history[-1].trading_date
            ):
                spcx_history = repaired
                providers["SPCX"] = (
                    "yahoo_finance_raw+alpha_vantage_latest_session_repair"
                )
        except Exception as exc:
            logging.warning(
                "SPCX latest-session repair for %s failed: %s",
                repair_candidate,
                type(exc).__name__,
            )
    staged.append((spcx, spcx_history))
    innovation_histories["SPCX"] = spcx_history

    innovation_watch = [
        _innovation_option_state(
            INNOVATION_OPTION_CONFIGS[symbol], innovation_histories[symbol]
        )
        for symbol in INNOVATION_OPTION_SYMBOLS
    ]
    payload = build_dashboard_payload(
        records,
        innovation_option_watch=innovation_watch,
        reference_time=effective_reference_time,
    )
    payload["us_session_cutoff_policy"] = (
        "exclude_current_New_York_daily_bar_until_16:15_America/New_York"
    )
    payload["excluded_incomplete_us_session"] = (
        incomplete_us_session.isoformat() if incomplete_us_session else None
    )
    histories_by_symbol = {
        config.symbol: history for config, history in staged
    }
    yesterday = effective_reference_time.astimezone(UTC).date() - timedelta(days=1)
    expected = yesterday - timedelta(days=(yesterday.weekday() - 6) % 7)
    sundays = [b.trading_date for b in histories_by_symbol.get("BTC", [])
               if b.trading_date.weekday() == 6]
    actual = max(sundays) if sundays else None
    for record in payload["results"]:
        if record["symbol"] == "BTC":
            record["weekly_data_as_of"] = actual.isoformat() if actual else None
            record["weekly_expected_as_of"] = expected.isoformat()
            record["weekly_data_status"] = "CURRENT" if actual == expected else "LAGGED"
    from onecool_os.market.us_risk_context import collect_us_risk_context
    payload["us_short_term_risk_context"] = collect_us_risk_context(
        payload["expected_as_of"], histories_by_symbol, history_bootstrapper
    )
    scan_fundamentals = {}
    intelligence_dir = root / "data" / "market" / "us_stock_intelligence"
    reviews = [json.loads(p.read_text(encoding="utf-8"))
               for p in sorted(intelligence_dir.glob("universe_review_*.json"), reverse=True)]
    review = next((r for r in reviews if r.get("review_cutoff", "9999") <= payload["expected_as_of"]), None)
    if review is not None:
        payload["us_universe_quarterly_review"] = {
            key: review.get(key) for key in (
                "review_period", "review_cutoff", "evidence_session", "status",
                "universe_version", "membership_action", "universe_size",
                "reviewed_at", "next_scheduled_review_as_of"
            )
        }
    reviewed_path = intelligence_dir / "reviewed_fundamentals.json"
    reviewed_fundamentals = load_reviewed_fundamentals(
        json.loads(reviewed_path.read_text(encoding="utf-8")) if reviewed_path.exists() else {},
        payload["expected_as_of"],
    )
    scan_path = intelligence_dir / "breakout_scan_latest.json"
    breakout_scan = None
    if refresh_us_scan:
        try:
            if breakout_input_loader is None:
                yfinance = __import__("yfinance")
                cache_path = intelligence_dir / "fundamental_provider_cache.json"
                try:
                    provider_cache = json.loads(cache_path.read_text()) if cache_path.exists() else {}
                    if not isinstance(provider_cache, dict):
                        provider_cache = {}
                except (OSError, ValueError):
                    provider_cache = {}
                fetch_diagnostics = {}
                price_diagnostics = {}
                price_cache_path = intelligence_dir / "adjusted_price_history_cache.json"
                try:
                    price_history_cache = json.loads(price_cache_path.read_text()) if price_cache_path.exists() else {}
                    if not isinstance(price_history_cache, dict):
                        price_history_cache = {}
                except (OSError, ValueError):
                    price_history_cache = {}
                from onecool_os.market.yahoo_chart import fetch_adjusted_chart
                scan_histories, scan_fundamentals = fetch_yahoo_breakout_inputs(
                    yfinance,
                    expected_as_of=payload["expected_as_of"],
                    spy_history=histories_by_symbol["SPY"],
                    tiingo_client=(TiingoEODClient(os.environ["TIINGO_API_KEY"])
                                   if os.environ.get("TIINGO_API_KEY") else None),
                    required_fundamental_symbols=PORTFOLIO_SYMBOLS,
                    fundamental_cache=provider_cache,
                    fetch_diagnostics=fetch_diagnostics,
                    price_diagnostics=price_diagnostics,
                    price_history_cache=price_history_cache,
                    chart_fetcher=fetch_adjusted_chart,
                    fetch_snapshot_fundamentals=False,
                )
                for symbol, bars in scan_histories.items():
                    if len(bars) < 252 or bars[-1].trading_date.isoformat() != payload["expected_as_of"]:
                        continue
                    price_history_cache[symbol] = [
                        {
                            "date": bar.trading_date.isoformat(),
                            "open": bar.open, "high": bar.high, "low": bar.low,
                            "adjusted_close": bar.adjusted_close if bar.adjusted_close is not None else bar.close,
                            "volume": bar.volume,
                        }
                        for bar in bars[-252:]
                    ]
                price_cache_path.write_text(
                    json.dumps(price_history_cache, indent=2, allow_nan=False) + "\n",
                    encoding="utf-8",
                )
                from onecool_os.market.ai_revolution import SecClient
                from onecool_os.market.sec_fundamentals import fill_missing_fundamentals
                from onecool_os.market.us_valuation_inputs import fetch_sec_json
                sec_details = fill_missing_fundamentals(
                    SecClient(
                        os.environ.get(
                            "SEC_USER_AGENT",
                            "OnecoolOS research onecool-tw@users.noreply.github.com",
                        ),
                        request=fetch_sec_json,
                        retry_delays=(),
                    ),
                    scan_histories, scan_fundamentals, payload["expected_as_of"],
                    provider_cache, fetch_diagnostics,
                    registry_mapping=json.loads((root / "config/sec_fundamental_tickers.json").read_text())["tickers"],
                )
                (intelligence_dir / "sec_fallback_latest.json").parent.mkdir(parents=True, exist_ok=True)
                (intelligence_dir / "sec_fallback_latest.json").write_text(json.dumps(sec_details, indent=2) + "\n")
                intelligence_dir.mkdir(parents=True, exist_ok=True)
                cache_path.write_text(json.dumps(provider_cache, indent=2) + "\n")
            else:
                scan_histories, scan_fundamentals = breakout_input_loader(
                    payload["expected_as_of"]
                )
            # Reviewed point-in-time filing versions take precedence over a
            # provider's latest snapshot (which can include after-hours news).
            for symbol, fundamental in reviewed_fundamentals.items():
                existing = scan_fundamentals.get(symbol)
                if existing is None or fundamental.as_of >= existing.as_of:
                    scan_fundamentals[symbol] = fundamental
                    if breakout_input_loader is None:
                        fetch_diagnostics[symbol] = "REVIEWED_OFFICIAL_REFERENCE"
            # Use the same adjusted bars as Dashboard for overlapping symbols.
            scan_histories.update({s: h for s, h in histories_by_symbol.items()
                                   if s in scan_histories})
            from onecool_os.market.us_background_validation import build_background_validation
            background = build_background_validation(
                {**scan_histories, "SPY": histories_by_symbol["SPY"]}, payload["expected_as_of"])
            intelligence_dir.mkdir(parents=True, exist_ok=True)
            (intelligence_dir / "background_validation_latest.json").write_text(
                json.dumps(background, indent=2, allow_nan=False) + "\n", encoding="utf-8")
            breakout_scan = build_breakout_scan_payload(
                scan_histories,
                scan_fundamentals,
                spy_history=histories_by_symbol["SPY"],
                expected_as_of=payload["expected_as_of"],
            )
            from onecool_os.market.sec_fundamentals import annotate_reviewed_exclusions
            exclusions_path = intelligence_dir / "reviewed_exclusions.json"
            annotate_reviewed_exclusions(breakout_scan, json.loads(exclusions_path.read_text()) if exclusions_path.exists() else {}, payload["expected_as_of"], sec_details if breakout_input_loader is None else None)
            if breakout_input_loader is None:
                # Publish mutually exclusive assessment classifications.
                # A live SEC failure may coexist with older reviewed evidence,
                # but a RULE_EXCLUDED symbol is not an unassessed data failure.
                published_fetch = dict(fetch_diagnostics)
                breakout_scan["price_fetch_diagnostics"] = price_diagnostics
                for item in breakout_scan["exclusions"]:
                    latest = fetch_diagnostics.get(item["symbol"], "NOT_REQUESTED")
                    if item.get("assessment_status") == "RULE_EXCLUDED":
                        item["latest_fetch_attempt_status"] = latest
                        item["fundamental_fetch_status"] = "RULE_EXCLUDED_REVIEWED"
                        published_fetch[item["symbol"]] = "RULE_EXCLUDED_REVIEWED"
                    else:
                        item["fundamental_fetch_status"] = latest
                    if item["symbol"] in sec_details:
                        item["fundamental_validation_detail"] = sec_details[item["symbol"]]["status"]
                breakout_scan["fundamental_fetch_status"] = published_fetch
            if scan_path.exists():
                previous_scan = json.loads(scan_path.read_text(encoding="utf-8"))
                current_count = int(breakout_scan.get("assessment_count", 0))
                previous_count = int(previous_scan.get("assessment_count", 0))
                universe_size = int(breakout_scan.get("universe_size", 0))
                minimum_count = (universe_size * 9 + 9) // 10
                same_cutoff_regression = (
                    breakout_scan.get("expected_as_of")
                    == previous_scan.get("expected_as_of")
                    and current_count < previous_count
                )
                same_cutoff_quality_regression = _same_cutoff_validation_regression(
                    previous_scan, breakout_scan
                )
                if same_cutoff_quality_regression and previous_count > 0:
                    attempted = breakout_scan
                    breakout_scan = previous_scan
                    breakout_scan["publication_status"] = "LAST_VALID"
                    breakout_scan["attempted_as_of"] = attempted.get("expected_as_of")
                    breakout_scan["attempted_validated_count"] = attempted.get("validated_count")
                    breakout_scan["attempted_data_validation_failed_count"] = attempted.get(
                        "data_validation_failed_count"
                    )
                    breakout_scan["last_attempt_error"] = "SAME_CUTOFF_VALIDATION_REGRESSION"
                if (
                    not same_cutoff_quality_regression
                    and
                    previous_scan.get("data_status") == "READY"
                    and previous_count > 0
                    and all(c.get("fundamental_sources") and c.get("fundamentals_published_as_of")
                            for c in previous_scan.get("top5", []))
                    and (current_count < minimum_count or same_cutoff_regression)
                ):
                    attempted_as_of = breakout_scan.get("expected_as_of")
                    breakout_scan = previous_scan
                    breakout_scan["publication_status"] = "LAST_VALID"
                    breakout_scan["attempted_as_of"] = attempted_as_of
                    breakout_scan["attempted_assessment_count"] = current_count
                    breakout_scan["last_attempt_error"] = (
                        "SCAN_ASSESSMENT_COVERAGE_BELOW_PUBLICATION_GATE:"
                        f"{current_count}/{universe_size}"
                    )
        except Exception as exc:  # noqa: BLE001 - retain last valid artifact.
            if scan_path.exists():
                breakout_scan = json.loads(scan_path.read_text(encoding="utf-8"))
                breakout_scan["publication_status"] = "LAST_VALID"
                breakout_scan["attempted_as_of"] = payload["expected_as_of"]
                breakout_scan["last_attempt_error"] = str(exc)[:500]
            else:
                breakout_scan = {
                    "schema_version": "1.0",
                    "data_status": "NOT_PUBLISHED",
                    "publication_status": "NO_VALID_SCAN",
                    "attempted_as_of": payload["expected_as_of"],
                    "last_attempt_error": str(exc)[:500],
                    "top5": [],
                }
    elif scan_path.exists():
        breakout_scan = json.loads(scan_path.read_text(encoding="utf-8"))
        breakout_scan["publication_status"] = "LAST_VALID"
    for symbol, fundamental in reviewed_fundamentals.items():
        existing = scan_fundamentals.get(symbol)
        if existing is None or fundamental.as_of >= existing.as_of:
            scan_fundamentals[symbol] = fundamental
    portfolio_scores = build_portfolio_score_payload(
        histories_by_symbol, expected_as_of=payload["expected_as_of"],
        fundamentals=scan_fundamentals,
    )
    portfolio_scores = apply_portfolio_security_lifecycle(portfolio_scores)
    payload["us_portfolio_dual_system_scores"] = portfolio_scores
    # Four-condition AI confirmation retired by user; retain individual CTAs.
    if breakout_scan is not None:
        evidence_path = intelligence_dir / "super_growth_evidence_latest.json"
        evidence = (
            json.loads(evidence_path.read_text(encoding="utf-8"))
            if evidence_path.exists()
            else None
        )
        # Input collection is isolated from CTA publication and scoring.
        # Never fetch against LAST_VALID scans or mismatched cutoffs.
        if (refresh_us_scan and breakout_input_loader is None
                and breakout_scan.get("publication_status") != "LAST_VALID"
                and breakout_scan.get("data_status") in {"READY", "PARTIAL"}
                and breakout_scan.get("assessment_status") == "COMPLETE"
                and breakout_scan.get("expected_as_of") == payload["expected_as_of"]):
            try:
                from onecool_os.market.us_valuation_inputs import collect_valuation_inputs, fetch_sec_json
                evidence = collect_valuation_inputs(
                    breakout_scan, scan_histories, evidence,
                    SecClient(os.environ.get("SEC_USER_AGENT", "OnecoolOS research onecool-tw@users.noreply.github.com"), request=fetch_sec_json, retry_delays=()),
                    registry=json.loads((root / "config/sec_fundamental_tickers.json").read_text())["tickers"],
                    reviewed=(json.loads((intelligence_dir / "reviewed_valuation_inputs.json").read_text())
                              if (intelligence_dir / "reviewed_valuation_inputs.json").exists() else {}),
                )
                serialized_evidence = json.dumps(evidence, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
                temporary = evidence_path.with_suffix(".tmp")
                temporary.write_text(serialized_evidence, encoding="utf-8")
                if json.loads(temporary.read_text(encoding="utf-8")) != evidence:
                    raise ValueError("VALUATION_INPUT_READBACK_MISMATCH")
                temporary.replace(evidence_path)
                breakout_scan["valuation_input_refresh_status"] = "COMPLETED_WITH_PER_SYMBOL_STATUS"
            except Exception as exc:
                breakout_scan["valuation_input_refresh_status"] = "FAILED"
                breakout_scan["valuation_input_refresh_error_type"] = type(exc).__name__
        breakout_scan = apply_us_super_growth_quality_gate(
            breakout_scan, evidence
        )
        breakout_scan.setdefault("publication_status", "CURRENT")
        payload["daily_top5_scan"] = breakout_scan
    payload["provider_by_symbol"] = providers
    payload["corporate_action_validation"] = action_validation
    payload["provider_fallback_policy"] = (
        "yahoo_finance_raw_primary; "
        "alpha_vantage_core_price_fallback; "
        "tiingo_parallel_verified_terminal_scan_repair; "
        "coinbase_verified_btc_completed_day_repair; "
        "partial_current_scan_only_with_explicit_validation_failures; "
        "last_successful_cache_on_failure"
    )
    for day, evidence in getattr(history_bootstrapper, "btc_day_repairs", {}).items():
        repair_dir = data_dir / "btc_day_repairs"
        repair_dir.mkdir(parents=True, exist_ok=True)
        (repair_dir / f"{day}.json").write_text(
            json.dumps(evidence, indent=2, allow_nan=False) + "\n", encoding="utf-8"
        )
    for config, history in staged:
        write_history(history_dir / f"{config.symbol}.csv", history)
    data_dir.mkdir(parents=True, exist_ok=True)
    # JSON NaN is not valid JSON. Refuse the whole staged refresh and leave the
    # last successful cache untouched when a provider returns a non-finite bar.
    serialized = json.dumps(
        payload, indent=2, ensure_ascii=False, allow_nan=False
    ) + "\n"
    (data_dir / "dashboard_latest.json").write_text(serialized, encoding="utf-8")
    scores_dir = intelligence_dir
    scores_dir.mkdir(parents=True, exist_ok=True)
    scores_serialized = json.dumps(
        portfolio_scores, indent=2, ensure_ascii=False, allow_nan=False
    ) + "\n"
    (scores_dir / "portfolio_scores_latest.json").write_text(
        scores_serialized, encoding="utf-8"
    )
    if (
        breakout_scan is not None
        and breakout_scan.get("publication_status") == "CURRENT"
    ):
        scan_serialized = json.dumps(
            breakout_scan, indent=2, ensure_ascii=False, allow_nan=False
        ) + "\n"
        scan_path.write_text(scan_serialized, encoding="utf-8")
    snapshot_date = max(date.fromisoformat(item.as_of) for item in records if item.as_of)
    snapshots = data_dir / "snapshots"
    snapshots.mkdir(parents=True, exist_ok=True)
    (snapshots / f"{snapshot_date.isoformat()}.json").write_text(
        serialized, encoding="utf-8"
    )
    print(serialized, end="")
    return payload


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--refresh-actions-group",
        choices=tuple(DASHBOARD_ACTION_REFRESH_GROUPS),
        help="Refresh one API-safe dashboard dividend/split group.",
    )
    parser.add_argument(
        "--refresh-us-scan",
        action="store_true",
        help="Refresh the same-cutoff US breakout scan and Daily Top 5.",
    )
    args = parser.parse_args()
    update(
        Path("."),
        os.environ.get("ALPHA_VANTAGE_API_KEY", ""),
        refresh_action_symbols=set(
            DASHBOARD_ACTION_REFRESH_GROUPS.get(
                args.refresh_actions_group, ()
            )
        ),
        refresh_us_scan=args.refresh_us_scan,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
