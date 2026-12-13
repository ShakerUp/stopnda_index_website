import csv
import logging
import math
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parent
LOGGER = logging.getLogger(__name__)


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


def fetch_yahoo_symbol(yf, instrument, start, end, today):
    ticker = yf.Ticker(instrument["yahoo_symbol"])
    first = min(start, today) - timedelta(days=14)
    last = min(end, today) + timedelta(days=1)
    history = ticker.history(start=first.isoformat(), end=last.isoformat(),
                             auto_adjust=False, actions=True, timeout=7, raise_errors=True)
    currency = ticker.get_history_metadata().get("currency")
    rows = []
    closes = {}
    prior = None
    for timestamp, bar in history.sort_index().iterrows():
        session = timestamp.date()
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
    except ImportError as exc:
        raise ValueError("yfinance is not installed") from exc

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
        raise ValueError("Yahoo Finance returned no watchlist data")
    return rows, closes, failures, unavailable_schedules, len(watchlist)


def read_announcements(start, end, closes):
    config = os.getenv("DIVIDENDS_ANNOUNCEMENTS_CSV")
    if not config:
        return []
    rows = []
    with Path(config).open(encoding="utf-8-sig", newline="") as file:
        for entry in csv.DictReader(file):
            ex_date = date.fromisoformat(entry["ex_date"])
            if not start <= ex_date <= end:
                continue
            ticker, mic = entry["ticker"].strip().upper(), entry["mic"].strip().upper()
            currency = entry["currency"].strip()
            amount = float(entry["amount"]) if entry["amount"].strip() else None
            source_url = entry["source_url"].strip()
            parsed = urlsplit(source_url)
            if (not ticker or len(mic) != 4 or entry["asset_type"] not in {"stock", "etf", "other"}
                    or parsed.scheme != "https" or not parsed.hostname
                    or (amount is not None and (not math.isfinite(amount) or amount <= 0 or not currency))):
                raise ValueError("Invalid dividend announcement")
            history = closes.get((mic, ticker), {})
            session = max((key for key in history if key < ex_date.isoformat()), default=None)
            rows.append({
                "ticker": ticker, "mic": mic, "market": entry.get("market"),
                "name": entry.get("name"), "country": entry.get("country"), "region": entry.get("region"),
                "asset_type": entry["asset_type"], "ex_dividend_date": ex_date.isoformat(),
                "cash_amount": amount, "currency": currency, "source": "Объявление эмитента",
                "source_url": source_url, "reference_close": history.get(session),
            })
    return rows
