import json
import logging
import math
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from dividends_free import read_watchlist


SOURCE = "Binance Stock Calendar"
CALENDAR_URL = "https://www.binance.com/en/stocks/calendar"
CORPORATE_ACTIONS_URL = "https://www.binance.com/bapi/equity/v1/public/equity/corporate-actions"
LOGGER = logging.getLogger(__name__)

# Binance lists these underlying-to-token mappings in its 11 December 2026 bStocks notice.
# The notice's token snapshot time is not used as the equity's ex-date.
BSTOCKS = {
    "ARTY": "ARTYB", "CRM": "CRMB", "EWJ": "EWJB", "EWT": "EWTB", "EWY": "EWYB",
    "EWZ": "EWZB", "EWZS": "EWZSB", "IGV": "IGVB", "IWM": "IWMB", "META": "METAB",
    "SOXX": "SOXXB", "SPY": "SPYB",
}


def fetch_binance_dividends(instrument):
    ticker = instrument["ticker"]
    request = Request(f"{CORPORATE_ACTIONS_URL}?{urlencode({'symbol': ticker})}",
                      headers={"Accept": "application/json"})
    with urlopen(request, timeout=5) as response:
        payload = json.load(response)
    if payload.get("code") != "000000" or not payload.get("success"):
        raise ValueError("Binance corporate actions are unavailable")
    events = []
    for action in payload["data"]["actions"]:
        if (action.get("symbol") != ticker or action.get("activity") != "DIVIDENDS"
                or action.get("type") != "cash_dividend" or not action.get("exDate")):
            continue
        try:
            ex_date = date.fromisoformat(action["exDate"]).isoformat()
            amount = float(action["rate"])
        except (KeyError, TypeError, ValueError):
            continue
        if not math.isfinite(amount) or amount <= 0:
            continue
        pay_date = action.get("payableDate")
        try:
            pay_date = date.fromisoformat(pay_date).isoformat() if pay_date else None
        except (TypeError, ValueError):
            pay_date = None
        events.append({
            **instrument, "id": action.get("actionId"), "source": SOURCE, "source_url": CALENDAR_URL,
            "ex_dividend_date": ex_date, "cash_amount": amount, "currency": "USD", "pay_date": pay_date,
        })
    return events


def fetch_binance_calendar():
    # This stock feed covers US-listed instruments. Other markets may reuse the same ticker.
    watchlist = [instrument for instrument in read_watchlist() if instrument["region"] == "US"]

    def fetch(instrument):
        try:
            return fetch_binance_dividends(instrument)
        except (OSError, KeyError, TypeError, ValueError) as exc:
            LOGGER.debug("Binance calendar unavailable for %s: %s", instrument["ticker"], type(exc).__name__)
            return None

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(fetch, watchlist))
    failures = results.count(None)
    if watchlist and failures == len(watchlist):
        raise ValueError("Binance corporate actions failed for the watchlist")
    return [event for result in results if result for event in result], failures
