import csv
import json
import logging
import math
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


ROOT = Path(__file__).resolve().parent
LOGGER = logging.getLogger(__name__)
BINANCE_CALENDAR_URL = "https://www.binance.com/en/stocks/calendar"
BINANCE_CSV = ROOT / "binance_dividends.csv"


def yahoo_enabled():
    return os.getenv("DIVIDENDS_YAHOO_ENABLED", "1").strip().lower() in {"1", "true", "yes"}


def read_watchlist():
    path = Path(os.getenv("DIVIDENDS_WATCHLIST_CSV") or ROOT / "dividend_watchlist.csv")
    with path.open(encoding="utf-8-sig", newline="") as file:
        rows = list(csv.DictReader(file))
    if not rows or len(rows) > 100:
        raise ValueError("Expected 1 to 100 watchlist entries")
    symbols = set()
    listings = set()
    for row in rows:
        listing = (row["mic"], row["ticker"])
        if (not all(row.get(field) for field in ("yahoo_symbol", "ticker", "mic", "region"))
                or row["asset_type"] not in {"stock", "etf", "other"}
                or row["yahoo_symbol"] in symbols or listing in listings):
            raise ValueError("Invalid or duplicate watchlist entry")
        symbols.add(row["yahoo_symbol"])
        listings.add(listing)
    return rows


def yahoo_chart(symbol, first, last):
    params = urlencode({
        "period1": int(datetime.combine(first, datetime.min.time(), timezone.utc).timestamp()),
        "period2": int(datetime.combine(last, datetime.max.time(), timezone.utc).timestamp()),
        "interval": "1d", "events": "div",
    })
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{quote(symbol, safe='')}?{params}"
    request = Request(url, headers={"Accept": "application/json", "User-Agent": "Mozilla/5.0"})
    with urlopen(request, timeout=5) as response:
        chart = json.load(response)["chart"]
    if not chart.get("result"):
        raise ValueError("Yahoo Finance chart is unavailable")
    result = chart["result"][0]
    meta = result["meta"]
    try:
        market_tz = ZoneInfo(meta["exchangeTimezoneName"])
    except (KeyError, ZoneInfoNotFoundError):
        market_tz = timezone(timedelta(seconds=meta["gmtoffset"]))
    bars = {}
    timestamps = result.get("timestamp", [])
    for timestamp, close in zip(timestamps, result["indicators"]["quote"][0]["close"]):
        session = datetime.fromtimestamp(timestamp, market_tz).date()
        bars[session] = {"Close": close}
    for dividend in result.get("events", {}).get("dividends", {}).values():
        session = datetime.fromtimestamp(dividend["date"], market_tz).date()
        bar = bars.setdefault(session, {})
        bar["Dividends"] = bar.get("Dividends", 0) + dividend["amount"]
    return sorted(bars.items()), meta.get("currency")


def fetch_yahoo_symbol(yf, instrument, start, end, today):
    symbol = instrument["yahoo_symbol"]
    ticker = yf.Ticker(symbol) if yf is not None else None
    first = min(start, today) - timedelta(days=14)
    last = min(end, today) + timedelta(days=1)
    try:
        bars, currency = yahoo_chart(symbol, first, last)
    except (OSError, KeyError, TypeError, ValueError, IndexError):
        if ticker is None:
            raise
        history = ticker.history(start=first.isoformat(), end=last.isoformat(),
                                 auto_adjust=False, actions=True, timeout=7, raise_errors=True)
        bars = ((timestamp.date(), bar) for timestamp, bar in history.sort_index().iterrows())
        currency = ticker.get_history_metadata().get("currency")
    rows = []
    closes = {}
    prior = None
    for session, bar in bars:
        amount = bar.get("Dividends", 0)
        if start <= session <= end and amount is not None and math.isfinite(amount) and amount > 0:
            rows.append({
                **instrument, "ex_dividend_date": session.isoformat(), "cash_amount": float(amount),
                "currency": currency, "source": "Yahoo Finance", "reference_close": prior,
            })
        close = bar.get("Close")
        # A current-session bar may still change. Use completed prior dates.
        if session < today and close is not None and math.isfinite(close) and close > 0 and currency:
            prior = {"price": float(close), "currency": currency, "as_of": session.isoformat()}
        closes[session.isoformat()] = prior

    if end >= today and ticker is None:
        return rows, closes, True
    if end >= today:
        try:
            ex_date = ticker.calendar.get("Ex-Dividend Date")
            if isinstance(ex_date, datetime):
                ex_date = ex_date.date()
            if (isinstance(ex_date, date) and max(start, today) <= ex_date <= end
                    and not any(row["ex_dividend_date"] == ex_date.isoformat() for row in rows)):
                rows.append({
                    **instrument, "ex_dividend_date": ex_date.isoformat(), "source": "Yahoo Finance",
                })
        except Exception as exc:
            LOGGER.debug("Yahoo calendar unavailable for %s: %s", instrument["yahoo_symbol"], type(exc).__name__)
            return rows, closes, True
    return rows, closes, False


def fetch_yahoo_calendar(start, end):
    try:
        import yfinance as yf
    except ImportError:
        LOGGER.info("yfinance is unavailable; using Yahoo Finance chart and issuer schedules")
        yf = None

    watchlist = read_watchlist()
    today = date.today()
    rows, closes, failures, unavailable_schedules = [], {}, [], []

    def fetch(instrument):
        symbol = instrument["yahoo_symbol"]
        try:
            return instrument, fetch_yahoo_symbol(yf, instrument, start, end, today)
        except Exception as exc:
            LOGGER.debug("Yahoo data unavailable for %s: %s", symbol, type(exc).__name__)
            return instrument, None

    with ThreadPoolExecutor(max_workers=5) as pool:
        for instrument, result in pool.map(fetch, watchlist):
            if result is None:
                failures.append(instrument["yahoo_symbol"])
                continue
            instrument_rows, history_closes, schedule_failed = result
            rows.extend(instrument_rows)
            closes[(instrument["mic"], instrument["ticker"])] = history_closes
            if schedule_failed:
                unavailable_schedules.append(instrument["yahoo_symbol"])
    if len(failures) == len(watchlist):
        LOGGER.warning("Both Yahoo Finance history paths failed for all %d watchlist listings", len(watchlist))
        raise ValueError("Yahoo Finance returned no watchlist data")
    return rows, closes, failures, unavailable_schedules, len(watchlist)


def read_events_file(path, start, end, closes, source):
    rows = []
    with Path(path).open(encoding="utf-8-sig", newline="") as file:
        for entry in csv.DictReader(file):
            ex_date = date.fromisoformat(entry["ex_date"])
            if not start <= ex_date <= end:
                continue
            ticker, mic = entry["ticker"].strip().upper(), entry["mic"].strip().upper()
            currency = entry["currency"].strip()
            amount = float(entry["amount"]) if entry["amount"].strip() else None
            date_status = (entry.get("date_status") or "").strip()
            source_url = (BINANCE_CALENDAR_URL if source == "Binance Stock Calendar"
                          else entry["source_url"].strip())
            parsed = urlsplit(source_url)
            if (not ticker or len(mic) != 4 or entry["asset_type"] not in {"stock", "etf", "other"}
                    or date_status not in {"", "estimated", "conditional"}
                    or parsed.scheme != "https" or not parsed.hostname
                    or (amount is not None and (not math.isfinite(amount) or amount <= 0 or not currency))):
                raise ValueError("Invalid dividend announcement")
            history = closes.get((mic, ticker), {})
            session = max((key for key in history if key < ex_date.isoformat()), default=None)
            rows.append({
                "ticker": ticker, "mic": mic, "market": entry.get("market"),
                "name": entry.get("name"), "country": entry.get("country"), "region": entry.get("region"),
                "asset_type": entry["asset_type"], "ex_dividend_date": ex_date.isoformat(),
                "cash_amount": amount, "currency": currency, "source": source,
                "source_url": source_url, "reference_close": history.get(session),
                "scheduled": amount is None, "date_status": date_status or None,
            })
    return rows


def read_announcements(start, end, closes):
    path = os.getenv("DIVIDENDS_ANNOUNCEMENTS_CSV") or ROOT / "dividend_announcements.csv"
    return read_events_file(path, start, end, closes, "Объявление эмитента")


def read_binance_calendar(start, end, closes):
    if not BINANCE_CSV.is_file():
        return []
    events = read_events_file(BINANCE_CSV, start, end, closes, "Binance Stock Calendar")
    return [{**event, "source": "Binance CSV"} for event in events]
