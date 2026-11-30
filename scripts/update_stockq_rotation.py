"""Refresh the StockQ rotation radar cache used by the fund weekly report."""

from __future__ import annotations

import json
import re
import csv
import io
from math import isfinite
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.request import Request, urlopen

from onecool_os.market.stockq_rotation import (
    DatedValue,
    STOCKQ_MARKET_URL,
    build_rotation_radar,
    calculate_twd_returns,
    fetch_stockq_html,
    screen_markets,
)
from onecool_os.market.history_bootstrap import YahooHistoryBootstrapper
from onecool_os.market.etf_cta import DailyBar, ETFCTAError


TWD_SERIES = {
    # Asia-Pacific
    "台灣加權": ("^TWII", "TWDTWD=X"),
    # SSE's 000003 B-share index is USD-denominated, not CNY.
    "上海B股": ("000003.SS", "USDTWD=X"),
    "泰國": ("^SET.BK", "THBTWD=X"),
    "新加坡": ("^STI", "SGDTWD=X"),
    "日本": ("^N225", "JPYTWD=X"),
    "日經225": ("^N225", "JPYTWD=X"),
    "韓國": ("^KS11", "KRWTWD=X"),
    "南韓": ("^KS11", "KRWTWD=X"),
    "香港": ("^HSI", "HKDTWD=X"),
    "香港恆生": ("^HSI", "HKDTWD=X"),
    "澳洲": ("^AXJO", "AUDTWD=X"),
    "印度": ("^NSEI", "INRTWD=X"),
    "印尼": ("^JKSE", "IDRTWD=X"),
    "馬來西亞": ("^KLSE", "MYRTWD=X"),
    "菲律賓": ("PSEI.PS", "PHPTWD=X"),
    # Americas
    "S&P 500": ("^GSPC", "USDTWD=X"),
    "S&P500": ("^GSPC", "USDTWD=X"),
    "道瓊工業": ("^DJI", "USDTWD=X"),
    "那斯達克": ("^IXIC", "USDTWD=X"),
    "NASDAQ": ("^IXIC", "USDTWD=X"),
    "費城半導體": ("^SOX", "USDTWD=X"),
    "羅素2000": ("^RUT", "USDTWD=X"),
    "NBI生技": ("^NBI", "USDTWD=X"),
    "加拿大": ("^GSPTSE", "CADTWD=X"),
    # Same broad local indices as StockQ; never substitute country ETFs.
    "秘魯股市": ("^SPBLPGPT", "PENTWD=X"),
    "哥倫比亞": ("^COLCAP", "COPTWD=X"),
    "巴西股市": ("^BVSP", "BRLTWD=X"),
    "墨西哥": ("^MXX", "MXNTWD=X"),
    # Europe
    "荷蘭股市": ("^AEX", "EURTWD=X"),
    "波蘭股市": ("^WIG", "PLNTWD=X"),
    "波蘭": ("^WIG", "PLNTWD=X"),
    "英國": ("^FTSE", "GBPTWD=X"),
    "瑞士": ("^SSMI", "CHFTWD=X"),
    "瑞士股市": ("^SSMI", "CHFTWD=X"),
    "杜拜股市": ("DFMGI", "AEDTWD=X"),
    "紐西蘭": ("NZSE50FG", "NZDTWD=X"),
    "智利股市": ("IPSA", "CLPTWD=X"),
    "比利時": ("^BFX", "EURTWD=X"),
    "德國DAX": ("^GDAXI", "EURTWD=X"),
    "德國": ("^GDAXI", "EURTWD=X"),
    "法國CAC40": ("^FCHI", "EURTWD=X"),
    "法國": ("^FCHI", "EURTWD=X"),
    "奧地利": ("^ATX", "EURTWD=X"),
    "西班牙": ("^IBEX", "EURTWD=X"),
    "義大利": ("FTSEMIB.MI", "EURTWD=X"),
    "葡萄牙": ("PSI20.LS", "EURTWD=X"),
    "匈牙利": ("^BUX", "HUFTWD=X"),
    "匈牙利股市": ("^BUX", "HUFTWD=X"),
}

STOOQ_MARKET_FALLBACKS = {
    "^WIG": "wig",
    "^BUX": "bux",
}


def _fetch_stooq_daily(symbol: str) -> list[DailyBar]:
    """Fetch an adjusted index close from Stooq when Yahoo has no series."""

    stooq_symbol = STOOQ_MARKET_FALLBACKS[symbol]
    url = f"https://stooq.com/q/d/l/?s={stooq_symbol}&i=d"
    request = Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 OnecoolOS/1.0",
            "Accept": "text/csv,*/*;q=0.8",
        },
    )
    try:
        with urlopen(request, timeout=60) as response:  # noqa: S310
            document = response.read().decode("utf-8-sig")
    except Exception as exc:  # noqa: BLE001 - provider boundary.
        raise ETFCTAError(f"Stooq fallback failed for {symbol}.") from exc
    bars = []
    try:
        for row in csv.DictReader(io.StringIO(document)):
            close = float(row["Close"])
            bars.append(
                DailyBar(
                    trading_date=datetime.strptime(
                        row["Date"], "%Y-%m-%d"
                    ).date(),
                    open=float(row.get("Open") or close),
                    high=float(row.get("High") or close),
                    low=float(row.get("Low") or close),
                    close=close,
                    volume=int(float(row.get("Volume") or 0)),
                    adjusted_close=close,
                    source="stooq_index_fallback",
                )
            )
    except (KeyError, TypeError, ValueError) as exc:
        raise ETFCTAError(f"Stooq fallback is invalid for {symbol}.") from exc
    if len(bars) < 260:
        raise ETFCTAError(
            f"Stooq fallback for {symbol} returned only {len(bars)} rows."
        )
    bars.sort(key=lambda item: item.trading_date)
    return bars


STOCKQ_EXACT_INDEX_CHARTS = {
    "DFMGI": ("DFMGI", "杜拜指數"),
    "IPSA": ("IPSA", "智利指數"),
    "NZSE50FG": ("NZSE50FG", "紐西蘭指數"),
    "^SPBLPGPT": ("IGBVL", "秘魯指數"),
    "^COLCAP": ("COLCAP", "哥倫比亞指數"),
    "^MXX": ("MEXBOL", "墨西哥指數"),
}


def _parse_stockq_index_chart(text: str, symbol: str) -> list[DailyBar]:
    """Read published Price observations only; never interpolate chart gaps."""
    if symbol not in STOCKQ_EXACT_INDEX_CHARTS:
        raise ETFCTAError("Unapproved StockQ exact-index identity")
    if not (re.search(r"\['Time',\s*'Price',\s*'MA20'", text) or re.search(
        r"\[\{label:'Time',type:'date'\},\s*\{label:'Price',type:'number'\},\s*\{label:'MA20',type:'number'\}", text
    )):
        raise ETFCTAError("StockQ chart price-column identity unavailable")
    pattern = r"\[new Date\('([A-Za-z]{3} \d{1,2}, \d{4})'\),\s*([^,\]]+)"
    rows = re.findall(pattern, text)
    bars = []
    seen = set()
    for stamp, raw_price in rows:
        day = datetime.strptime(stamp, "%b %d, %Y").date()
        try:
            price = float(raw_price)
        except ValueError as exc:
            raise ETFCTAError("Missing or invalid StockQ Price") from exc
        if not isfinite(price) or price <= 0 or day in seen:
            raise ETFCTAError("Invalid or duplicate StockQ Price")
        seen.add(day)
        bars.append(DailyBar(day, price, price, price, price, 0,
            adjusted_close=price, source="stockq_exact_index_chart"))
    if len(bars) < 20 or [b.trading_date for b in bars] != sorted(seen):
        raise ETFCTAError("Insufficient or unordered StockQ Price observations")
    return bars


def _fetch_stockq_exact_index(symbol: str) -> list[DailyBar]:
    code, expected_heading = STOCKQ_EXACT_INDEX_CHARTS[symbol]
    page_url = f"https://www.stockq.org/index/{code}.php"
    def fetch(url):
        request = Request(url, headers={"User-Agent": "Mozilla/5.0", "Referer": page_url})
        with urlopen(request, timeout=20) as response:
            return response.read().decode("utf-8", errors="replace")
    page = fetch(page_url)
    if not re.search(r"<h1[^>]*>\s*" + re.escape(expected_heading) + r"\s*</h1>", page):
        raise ETFCTAError("StockQ exact-index page identity mismatch")
    url = f"https://www.stockq.org/index/chart-data.php?id={code}&type=sma&range=3m"
    bars = _parse_stockq_index_chart(fetch(url), symbol)
    today = datetime.now(timezone.utc).date()
    if bars[-1].trading_date > today or (today - bars[-1].trading_date).days > 7:
        raise ETFCTAError("StockQ exact-index chart is future-dated or stale")
    return bars


def _fetch_local_market(symbol: str, bootstrapper: YahooHistoryBootstrapper):
    if symbol in {"DFMGI", "NZSE50FG", "IPSA", "^MXX"}:
        return _fetch_stockq_exact_index(symbol), "STOCKQ_EXACT_INDEX_CHART_PUBLISHED_PRECISION"
    try:
        return bootstrapper.fetch_adjusted_daily(symbol), "YAHOO"
    except Exception as yahoo_error:
        if symbol in STOCKQ_EXACT_INDEX_CHARTS:
            return _fetch_stockq_exact_index(symbol), "STOCKQ_EXACT_INDEX_CHART_PUBLISHED_PRECISION"
        if symbol == "000003.SS":
            return _fetch_tencent_shanghai_b(), "TENCENT_EXACT_INDEX_FALLBACK"
        if symbol not in STOOQ_MARKET_FALLBACKS:
            raise yahoo_error
        return _fetch_stooq_daily(symbol), "STOOQ_FALLBACK"


def _parse_tencent_shanghai_b(payload: dict) -> list[DailyBar]:
    if payload.get("code") != 0:
        raise ETFCTAError("Tencent Shanghai B response failed.")
    item = payload.get("data", {}).get("sh000003", {})
    quote = item.get("qt", {}).get("sh000003", [])
    if len(quote) < 3 or quote[2] != "000003" or "B" not in str(quote[1]).replace("Ｂ", "B"):
        raise ETFCTAError("Tencent Shanghai B identity mismatch.")
    bars = []
    seen = set()
    for row in item.get("day", []):
        day = date.fromisoformat(row[0])
        o, c, h, lo, v = map(float, row[1:6])
        if (day in seen or not all(isfinite(x) for x in (o, c, h, lo, v))
                or min(o, c, h, lo) <= 0 or v < 0
                or lo > min(o, c) or h < max(o, c)):
            raise ETFCTAError("Invalid or duplicate Shanghai B observation.")
        seen.add(day)
        bars.append(DailyBar(trading_date=day, open=o, close=c, high=h,
                             low=lo, volume=int(v), adjusted_close=c,
                             source="tencent_exact_sh000003_index"))
    if len(bars) < 260 or [b.trading_date for b in bars] != sorted(seen):
        raise ETFCTAError("Shanghai B history insufficient or out of order.")
    return bars


def _fetch_tencent_shanghai_b() -> list[DailyBar]:
    url = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param=sh000003,day,,,320,qfq"
    request = Request(url, headers={"User-Agent": "OnecoolOS/1.0 exact index history"})
    with urlopen(request, timeout=20) as response:
        return _parse_tencent_shanghai_b(json.loads(response.read().decode("utf-8")))

# Yahoo does not consistently publish every direct TWD cross.  These pairs
# produce TWD per unit of local currency through a same-date USD bridge.
TRIANGULAR_TWD_FX = {
    "CLPTWD=X": (("USDCLP=X", "USDTWD=X", True),),
    "AEDTWD=X": (("USDAED=X", "USDTWD=X", True),),
    "NZDTWD=X": (("NZDUSD=X", "USDTWD=X", False),),
    "BRLTWD=X": (
        ("USDBRL=X", "USDTWD=X", True),
        ("BRLUSD=X", "USDTWD=X", False),
    ),
    "PENTWD=X": (("USDPEN=X", "USDTWD=X", True),),
    "COPTWD=X": (("USDCOP=X", "USDTWD=X", True),),
    "MXNTWD=X": (("USDMXN=X", "USDTWD=X", True),),
    # Try local-currency-per-USD pairs first because Yahoo publishes these
    # more consistently.  The third field means the first series must be
    # inverted before multiplying by USD/TWD.
    "PLNTWD=X": (
        ("USDPLN=X", "USDTWD=X", True),
        ("PLNUSD=X", "USDTWD=X", False),
    ),
    "HUFTWD=X": (
        ("USDHUF=X", "USDTWD=X", True),
        ("HUFUSD=X", "USDTWD=X", False),
    ),
}

REQUIRED_TWD_FX_SYMBOLS = {
    "AEDTWD=X", "NZDTWD=X",
    "PLNTWD=X", "USDTWD=X", "EURTWD=X", "GBPTWD=X",
    "AUDTWD=X", "CADTWD=X", "CHFTWD=X", "INRTWD=X",
    "IDRTWD=X", "MYRTWD=X", "PHPTWD=X",
    "THBTWD=X", "SGDTWD=X", "JPYTWD=X", "KRWTWD=X", "HKDTWD=X",
    "HUFTWD=X", "MXNTWD=X",
}


def _dated_values(bars: list) -> list[DatedValue]:
    return [
        DatedValue(item.trading_date, item.adjusted_close or item.close)
        for item in bars
    ]


def _fetch_twd_fx(
    fx_symbol: str, bootstrapper: YahooHistoryBootstrapper
) -> tuple[list[DatedValue], str]:
    """Fetch direct TWD FX, then use a same-date USD bridge if unavailable."""

    try:
        return _dated_values(bootstrapper.fetch_adjusted_daily(fx_symbol)), "DIRECT"
    except Exception as direct_error:
        bridges = TRIANGULAR_TWD_FX.get(fx_symbol)
        if not bridges:
            raise direct_error
        bridge_errors = []
        for local_usd_symbol, usd_twd_symbol, invert_local in bridges:
            try:
                local_series = {
                    item.trading_date: item.adjusted_close or item.close
                    for item in bootstrapper.fetch_adjusted_daily(local_usd_symbol)
                }
                usd_twd = {
                    item.trading_date: item.adjusted_close or item.close
                    for item in bootstrapper.fetch_adjusted_daily(usd_twd_symbol)
                }
                common_dates = sorted(local_series.keys() & usd_twd.keys())
                if len(common_dates) < 2:
                    raise RuntimeError("fewer than two same-date observations")
                values = []
                for day in common_dates:
                    local_usd = (
                        1 / local_series[day] if invert_local else local_series[day]
                    )
                    values.append(DatedValue(day, local_usd * usd_twd[day]))
                operator = "1/" if invert_local else ""
                return (
                    values,
                    f"TRIANGULAR:{operator}{local_usd_symbol}*{usd_twd_symbol}",
                )
            except Exception as exc:
                bridge_errors.append(
                    f"{local_usd_symbol}: {type(exc).__name__}"
                )
        raise RuntimeError(
            f"No same-date USD bridge is available for {fx_symbol}: "
            + ", ".join(bridge_errors)
        ) from direct_error


def _twd_returns_for_pass_markets(
    market_html: str,
    as_of: str | None,
    bootstrapper: YahooHistoryBootstrapper,
) -> dict[str, dict]:
    results = {}
    cutoff = (
        datetime.fromisoformat(as_of).date()
        if as_of
        else datetime.now(timezone.utc).date()
    )
    for market in screen_markets(market_html):
        if market.stage1 != "PASS":
            continue
        if market.market not in TWD_SERIES:
            results[market.market] = {
                period: {
                    "start_date": None, "end_date": None,
                    "local_return_pct": None, "fx_return_pct": None,
                    "twd_return_pct": None, "status": "UNKNOWN",
                    "reason": "Exact local-market/currency history mapping unavailable; no proxy substitution.",
                }
                for period in ("1w", "1m")
            }
            continue
        market_symbol, fx_symbol = TWD_SERIES[market.market]
        try:
            local, local_method = _fetch_local_market(
                market_symbol, bootstrapper
            )
        except Exception as exc:  # Provider failure must not erase the radar.
            results[market.market] = {
                period: {
                    "start_date": None,
                    "end_date": None,
                    "local_return_pct": None,
                    "fx_return_pct": None,
                    "twd_return_pct": None,
                    "status": "UNKNOWN",
                    "reason": (
                        "Local market series update failed: "
                        f"{type(exc).__name__}"
                    ),
                }
                for period in ("1w", "1m")
            }
            continue
        try:
            if fx_symbol == "TWDTWD=X":
                # The exact Taiwan index is already denominated in TWD.
                # Identity FX uses its actual dates, never a fabricated pair.
                fx = [DatedValue(item.trading_date, 1.0) for item in local]
                fx_method = "IDENTITY_TWD"
            else:
                fx, fx_method = _fetch_twd_fx(fx_symbol, bootstrapper)
        except Exception as exc:  # Provider failure must not erase the radar.
            results[market.market] = {
                period: {
                    "start_date": None,
                    "end_date": None,
                    "local_return_pct": None,
                    "fx_return_pct": None,
                    "twd_return_pct": None,
                    "status": "UNKNOWN",
                    "reason": (
                        "Same-date FX update failed: "
                        f"{type(exc).__name__}"
                    ),
                }
                for period in ("1w", "1m")
            }
            continue
        results[market.market] = calculate_twd_returns(
            _dated_values(local),
            fx,
            as_of=cutoff,
        )
        for period in results[market.market].values():
            period["fx_method"] = fx_method
            period["local_market_method"] = local_method
    return results


def update(
    root: Path, *, bootstrapper: YahooHistoryBootstrapper | None = None
) -> dict:
    market_html = fetch_stockq_html(STOCKQ_MARKET_URL)
    match = re.search(
        r"<b>一日</b>.*?([0-9]{2}/[0-9]{2})",
        market_html,
        flags=re.DOTALL,
    )
    as_of = None
    if match:
        month, day = match.group(1).split("/")
        as_of = f"{datetime.now(timezone.utc).year}-{month}-{day}"
    twd_returns = _twd_returns_for_pass_markets(
        market_html, as_of, bootstrapper or YahooHistoryBootstrapper()
    )
    payload = build_rotation_radar(
        market_html,
        fetch_stockq_html,
        as_of=as_of,
        twd_returns=twd_returns,
    )
    destination = root / "data" / "market" / "stockq_rotation" / "rotation_latest.json"
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps(payload, ensure_ascii=False))
    return payload


if __name__ == "__main__":
    update(Path("."))
