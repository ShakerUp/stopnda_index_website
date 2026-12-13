import asyncio
import csv
import json
import math
import os
import re
import time
from collections import defaultdict
from datetime import date, timedelta
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request, urlopen

from dividends_binance import SOURCE as BINANCE_SOURCE, fetch_binance_calendar
from dividends_free import fetch_yahoo_calendar, read_announcements, read_binance_calendar, yahoo_enabled
from dividends_market import FINVIZ, ISHARES, fetch_finviz_calendar, read_ishares_schedule


MASSIVE = "https://api.massive.com"
TWELVE_DATA = "https://api.twelvedata.com"
EXCHANGES = ("Binance", "Gate", "OKX", "Bitget", "Bybit")
REQUEST_ERRORS = (OSError, ValueError, KeyError, TypeError)
US_MICS = {"XNYS", "XNAS", "XNGS", "XNCM", "XNMS", "ARCX", "XASE", "BATS", "BATY", "IEXG", "OTCM", "OOTC", "PINX", "OTCQ", "OTCB"}
REGION_BY_MIC = {
    **dict.fromkeys(US_MICS, "US"),
    "XKRX": "KR", "XKOS": "KR", "XKON": "KR", "XHKG": "HK",
    "XJPX": "JP", "XTKS": "JP", "XSHG": "CN", "XSHE": "CN", "XTAI": "TW",
    "XNSE": "IN", "XBOM": "IN", "XTSE": "CA", "XLON": "GB", "XPAR": "FR",
    "XETR": "DE", "XASX": "AU", "XSES": "SG",
}
FUTURES_ALIASES = {
    ("KR", "SAMSUNG"): "005930", ("KR", "SKHYNIX"): "000660", ("KR", "HYUNDAI"): "005380",
    ("KR", "KODEX200"): "069500", ("HK", "TENCENT"): "00700", ("HK", "XIAOMI"): "01810",
    ("JP", "TOYOTA"): "7203",
}
STOCK_TYPES = {"common stock", "preferred stock", "reit", "american depositary receipt",
               "global depositary receipt", "depositary receipt"}


class DividendDataUnavailable(Exception):
    pass


def get_json(url, params=None, headers=None):
    if params:
        url += "?" + urlencode(params)
    request = Request(url, headers={"Accept": "application/json", **(headers or {})})
    with urlopen(request, timeout=7) as response:
        return json.load(response)


def massive_pages(path, params, key):
    url = MASSIVE + path
    for _ in range(24):
        # A pagination link must never send the credential to a different host.
        parsed = urlsplit(url)
        if (parsed.scheme, parsed.netloc, parsed.path) != ("https", "api.massive.com", path):
            raise ValueError("Invalid Massive pagination URL")
        payload = get_json(url, params, {"Authorization": f"Bearer {key}"})
        if payload["status"] != "OK":
            raise ValueError("Massive returned an error")
        yield from payload.get("results", [])
        url = payload.get("next_url")
        if not url:
            return
        params = None
    raise ValueError("Massive pagination limit exceeded")


class FeedCache:
    def __init__(self, ttl, max_entries=1):
        self.ttl = ttl
        self.max_entries = max_entries
        self.entries = {}
        self.lock = asyncio.Lock()

    async def get(self, key, fetch):
        async with self.lock:
            now = time.monotonic()
            cached = self.entries.get(key)
            if cached and now < cached[0]:
                return cached[1], cached[2]
            try:
                data = await asyncio.to_thread(fetch)
            except REQUEST_ERRORS:
                if cached and cached[1] is not None and now - cached[3] < 86400:
                    self.entries[key] = (now + 60, cached[1], "stale", cached[3])
                    return cached[1], "stale"
                self.entries[key] = (now + 60, None, "unavailable", now)
            else:
                self.entries[key] = (now + self.ttl, data, "live", now)
            if len(self.entries) > self.max_entries:
                oldest = min((entry for entry in self.entries if entry != key),
                             key=lambda entry: self.entries[entry][3])
                del self.entries[oldest]
            return self.entries[key][1:3]


dividend_cache = FeedCache(1800, max_entries=18)
world_dividend_cache = FeedCache(1800, max_entries=18)
yahoo_dividend_cache = FeedCache(1800, max_entries=6)
binance_dividend_cache = FeedCache(3600)
finviz_dividend_cache = FeedCache(3600, max_entries=12)
world_reference_caches = {path: FeedCache(43200) for path in ("/stocks", "/etf")}
ticker_cache = FeedCache(43200)
exchange_caches = {name: FeedCache(3600) for name in EXCHANGES}
close_cache = FeedCache(900, max_entries=512)


def fetch_dividends(start, end, key):
    params = {
        "ex_dividend_date.gte": start.isoformat(),
        "ex_dividend_date.lte": end.isoformat(),
        "limit": 5000,
    }
    return list(massive_pages("/stocks/v1/dividends", params, key))


def twelve_request(path, key, params=None):
    return get_json(TWELVE_DATA + path, params, {"Authorization": f"apikey {key}"})


def fetch_dividend_close(ticker, mic, us_listing, world_key, massive_key):
    if us_listing and massive_key:
        try:
            path = f"/v2/aggs/ticker/{quote(ticker, safe='')}/prev"
            payload = get_json(MASSIVE + path, {"adjusted": "false"},
                               {"Authorization": f"Bearer {massive_key}"})
            bar = next(iter(payload.get("results", [])), None)
            if bar and bar.get("T") == ticker:
                return {"price": float(bar["c"]), "currency": "USD", "as_of": None}
        except REQUEST_ERRORS:
            pass
    if world_key and (mic or us_listing):
        params = {"symbol": ticker}
        params.update({"mic_code": mic} if mic else {"country": "US"})
        bar = twelve_request("/eod", world_key, params)
        response_mic = bar.get("mic_code")
        same_listing = response_mic == mic if mic else response_mic in US_MICS
        if bar.get("symbol") == ticker and same_listing:
            return {"price": float(bar["close"]), "currency": bar["currency"], "as_of": bar["datetime"]}
    raise ValueError("Closing price unavailable")


async def load_dividend_close(ticker, mic, us_listing):
    if mic:
        us_listing = mic in US_MICS
    world_key = os.getenv("TWELVE_DATA_API_KEY", "").strip()
    massive_key = os.getenv("MASSIVE_API_KEY", "").strip()
    result, status = await close_cache.get(
        (ticker, mic, us_listing),
        lambda: fetch_dividend_close(ticker, mic, us_listing, world_key, massive_key),
    )
    if not result or not math.isfinite(result["price"]) or result["price"] <= 0:
        raise DividendDataUnavailable("Цена закрытия недоступна.")
    return {**result, "status": status}


def fetch_world_dividends(start, end, key):
    rows = []
    previous_batch = None
    params = {"start_date": start.isoformat(), "end_date": end.isoformat(), "outputsize": 500}
    for page in range(1, 101):
        batch = twelve_request("/dividends_calendar", key, {**params, "page": page})
        if not isinstance(batch, list):
            raise ValueError("Twelve Data returned an error")
        if batch == previous_batch:
            raise ValueError("Twelve Data repeated a calendar page")
        previous_batch = batch
        for entry in batch:
            mic = (entry.get("mic_code") or "").upper()
            ticker = entry["symbol"]
            rows.append({
                "ticker": ticker, "mic": mic, "market": entry.get("exchange"),
                "ex_dividend_date": entry["ex_date"], "cash_amount": entry.get("amount"),
                "currency": entry.get("currency"),
                "source": "Twelve Data",
            })
        if len(batch) < params["outputsize"]:
            return rows
    raise ValueError("Twelve Data pagination limit exceeded")


def fetch_world_reference(path, key):
    payload = twelve_request(path, key)
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise ValueError("Twelve Data reference unavailable")
    return {
        (row["mic_code"].upper(), row["symbol"]): {
            "name": row.get("name"), "country": row.get("country"),
            "currency": row.get("currency"),
            "asset_type": "etf" if path == "/etf" or (row.get("type") or "").lower() == "etf"
            else "stock" if (row.get("type") or "").lower() in STOCK_TYPES else "other",
        }
        for row in payload["data"]
        if row.get("mic_code") and row.get("symbol")
    }


def listing_key(region, ticker):
    if region == "HK" and ticker.isascii() and ticker.isdecimal():
        ticker = ticker.zfill(5)
    return region, ticker.upper()


def futures_ticker(region, base, isin=None):
    base = base.upper()
    if region == "KR" and isin and re.fullmatch(r"KR7[0-9A-Z]{6}[0-9]{3}", isin):
        return isin[3:9]
    if region == "HK":
        numeric = re.fullmatch(r"(?:HK)?(\d{1,5})(?:HKD)?", base)
        if numeric:
            return numeric.group(1).zfill(5)
        if (region, base.removesuffix("HKD")) in FUTURES_ALIASES:
            return FUTURES_ALIASES[(region, base.removesuffix("HKD"))]
    if region == "JP" and re.fullmatch(r"\d{4}T", base):
        return base[:-1]
    return FUTURES_ALIASES.get((region, base), base)


def fetch_tickers():
    url = "https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqtraded.txt"
    with urlopen(url, timeout=7) as response:
        rows = csv.DictReader(response.read().decode("utf-8-sig").splitlines(), delimiter="|")
    markets = {
        "Q": "Nasdaq", "N": "NYSE", "P": "NYSE Arca", "A": "NYSE American",
        "Z": "Cboe BZX", "V": "IEX", "M": "NYSE Texas",
    }
    tickers = {}
    for row in rows:
        if row.get("Test Issue") != "N" or row.get("ETF") not in {"Y", "N"}:
            continue
        name = row["Security Name"].strip()
        description = name.lower()
        if row["ETF"] == "Y":
            asset_type = "etf"
        elif any(term in description for term in ("warrant", " - right", " - unit", " notes", " debentures")):
            asset_type = "other"
        else:
            asset_type = "stock"
        tickers[row["Symbol"]] = {
            "name": name, "asset_type": asset_type,
            "market": markets.get(row["Listing Exchange"], row["Listing Exchange"]),
        }
    if not tickers:
        raise ValueError("Nasdaq symbol directory is empty")
    return tickers


def fetch_binance():
    rows = get_json("https://fapi.binance.com/fapi/v1/exchangeInfo")["symbols"]
    regions = {"EQUITY": "US", "ETF": "US", "HK_EQUITY": "HK",
               "KR_EQUITY": "KR", "CN_EQUITY": "CN", "TW_EQUITY": "TW"}
    return [
        (regions[row["underlyingType"]], futures_ticker(regions[row["underlyingType"]], row["baseAsset"]),
         row["symbol"], "Бессрочный фьючерс")
        for row in rows
        if row.get("status") == "TRADING" and row.get("contractType") == "TRADIFI_PERPETUAL"
        and row.get("underlyingType") in regions
    ]


def fetch_gate():
    rows = get_json("https://api.gateio.ws/api/v4/futures/usdt/contracts")
    if not isinstance(rows, list) or not any("contract_type" in row for row in rows):
        raise ValueError("Gate futures catalog unavailable")
    return [
        ("", row["name"].removesuffix("_USDT"), row["name"], "Бессрочный фьючерс")
        for row in rows
        if row.get("contract_type") in {"stocks", "stock", "etf"}
        and not row.get("in_delisting") and row.get("status") == "trading"
        and row["name"].endswith("_USDT")
    ]


def fetch_okx():
    rows = get_json("https://www.okx.com/api/v5/public/instruments", {"instType": "SWAP"})
    if rows["code"] != "0":
        raise ValueError("OKX returned an error")
    return [
        ("", row["instId"].split("-")[0], row["instId"], "Бессрочный своп")
        for row in rows["data"]
        if str(row.get("instCategory")) == "3" and row.get("state") == "live"
    ]


def fetch_bitget():
    url = "https://api.bitget.com/api/v3/market/instruments"
    rows = get_json(url, {"category": "USDT-FUTURES"})
    if rows["code"] != "00000":
        raise ValueError("Bitget returned an error")
    return [
        (row["marketRegion"], futures_ticker(row["marketRegion"], row["baseCoin"], row.get("isin")),
         row["symbol"], "Фьючерс")
        for row in rows["data"]
        if (row.get("instrumentType") or row.get("symbolType", "")).lower() in {"stock", "etf"}
        and row.get("marketRegion") and row.get("status") == "online"
    ]


def fetch_bybit():
    url = "https://api.bybit.com/v5/market/instrument-summary"
    params = {"category": "linear", "limit": 1000}
    for _ in range(20):
        payload = get_json(url, params)
        if payload["retCode"] != 0:
            raise ValueError("Bybit returned an error")
        data = payload["result"]
        for row in data["list"]:
            if (row.get("symbolType", "").lower() in {"stock", "etf"}
                    and row.get("marketRegion") and row.get("underlyingTicker")):
                yield row["marketRegion"], row["underlyingTicker"], row["symbol"], "Бессрочный фьючерс"
        cursor = data.get("nextPageCursor")
        if not cursor:
            return
        params["cursor"] = cursor
    raise ValueError("Bybit pagination limit exceeded")


EXCHANGE_FEEDS = dict(zip(EXCHANGES, (fetch_binance, fetch_gate, fetch_okx, fetch_bitget, fetch_bybit)))


def build_events(rows, tickers, world_reference, instruments, start, end):
    events = []
    seen = set()
    start_key, end_key = start.isoformat(), end.isoformat()
    source_priority = {"Объявление эмитента": 0, BINANCE_SOURCE: 1, "Massive": 2,
                       "Twelve Data": 3, "Binance CSV": 4, "Yahoo Finance": 5,
                       FINVIZ: 6, ISHARES: 7}
    chosen_sources = {}
    official_dates = defaultdict(set)
    for row in rows:
        if row.get("date_status") or not row.get("ticker") or not row.get("ex_dividend_date"):
            continue
        region = event_region(row)
        key = ("US" if region == "US" else row.get("mic") or row.get("market"), row["ticker"])
        official_dates[key].add(row["ex_dividend_date"])
    ordered = sorted(rows, key=lambda row: (
        bool(row.get("date_status")), row.get("cash_amount") is None,
        source_priority[row.get("source", "Massive")]
    ))
    for row in ordered:
        ticker = row.get("ticker")
        ex_date = row.get("ex_dividend_date")
        if not ticker or not ex_date or not start_key <= ex_date <= end_key:
            continue
        source = row.get("source", "Massive")
        mic = row.get("mic")
        region = event_region(row)
        listing = ("US" if region == "US" else mic or row.get("market"), ticker)
        contracts = instruments.get(listing_key(region, ticker)) if region else None
        if not contracts:
            continue
        if row.get("date_status") in {"estimated", "conditional"}:
            window = 3 if row["date_status"] == "estimated" else 1
            forecast_date = date.fromisoformat(ex_date)
            if any((forecast_date + timedelta(days=offset)).isoformat() in official_dates[listing]
                   for offset in range(-window, window + 1)):
                continue
        listing_date = (*listing, ex_date)
        if chosen_sources.setdefault(listing_date, source) != source:
            continue
        amount = row.get("cash_amount")
        if not isinstance(amount, (int, float)) or not math.isfinite(amount):
            amount = None
        reference = world_reference.get((mic, ticker), {})
        if region == "US":
            reference = {**tickers.get(ticker, {}), **{key: value for key, value in reference.items() if value}}
        currency = row.get("currency")
        market = row.get("market") or reference.get("market") or mic
        event_id = (row.get("source"), row.get("id")) if row.get("id") else (
            market, mic, ticker, ex_date, row.get("pay_date"), amount, currency, row.get("distribution_type")
        )
        if event_id in seen:
            continue
        seen.add(event_id)
        events.append({
            "ticker": ticker, "name": row.get("name") or reference.get("name"),
            "asset_type": row.get("asset_type") or reference.get("asset_type", "other"),
            "market": market, "mic": mic, "region": region,
            "country": row.get("country") or reference.get("country"),
            "ex_date": ex_date, "amount": amount, "currency": currency,
            "pay_date": row.get("pay_date"),
            "listing_currency": reference.get("currency"),
            "distribution_type": row.get("distribution_type"),
            "source": source, "source_url": row.get("source_url"), "scheduled": bool(row.get("scheduled")),
            "date_status": row.get("date_status"),
            "reference_close": row.get("reference_close"),
            "instruments": contracts,
        })
    return sorted(events, key=lambda event: (event["ex_date"], event["ticker"], event["market"] or ""))


def event_region(row):
    return row.get("region") or ("US" if row.get("source", "Massive") == "Massive" else REGION_BY_MIC.get(row.get("mic")))


def match_futures(listings, us_tickers):
    identities = defaultdict(set)
    for (region, base), ticker in FUTURES_ALIASES.items():
        identities[base].add(listing_key(region, ticker))
    for pairs, _ in listings:
        for region, ticker, symbol, _ in pairs or ():
            if region:
                base = symbol.replace("-", "").replace("_", "").removesuffix("USDT")
                identities[base].add(listing_key(region, ticker))
    instruments = defaultdict(list)
    for name, (pairs, _) in zip(EXCHANGES, listings):
        for region, ticker, symbol, kind in sorted(set(pairs or ())):
            if region:
                key = listing_key(region, ticker)
            else:
                candidates = set(identities[ticker])
                if ticker in us_tickers:
                    candidates.add(listing_key("US", ticker))
                if len(candidates) != 1:
                    continue
                key = next(iter(candidates))
            instruments[key].append({"exchange": name, "symbol": symbol, "kind": kind})
    return instruments


async def load_calendar(start: date, end: date):
    massive_key = os.getenv("MASSIVE_API_KEY", "").strip()
    world_key = os.getenv("TWELVE_DATA_API_KEY", "").strip()
    providers = {}
    if massive_key:
        providers["Massive"] = dividend_cache.get((start, end), lambda: fetch_dividends(start, end, massive_key))
    if world_key:
        providers["Twelve Data"] = world_dividend_cache.get(
            (start, end), lambda: fetch_world_dividends(start, end, world_key)
        )
    binance_result, finviz_result, *paid = await asyncio.gather(
        binance_dividend_cache.get("calendar", fetch_binance_calendar),
        finviz_dividend_cache.get((start, end), lambda: fetch_finviz_calendar(start, end)),
        *providers.values(),
    )
    binance_calendar, binance_status = binance_result
    binance_rows, binance_failures = binance_calendar or ([], 0)
    responses = dict(zip(providers, paid))
    rows = [row for result, _ in responses.values() for row in result or ()]
    finviz_calendar, finviz_status = finviz_result
    finviz_rows, finviz_failures = finviz_calendar or ([], 0)
    rows.extend(finviz_rows)
    source_status = {name: responses.get(name, (None, "disabled"))[1] for name in ("Massive", "Twelve Data")}
    yahoo, yahoo_status = None, "disabled"
    if yahoo_enabled() and source_status["Twelve Data"] != "live":
        yahoo, yahoo_status = await yahoo_dividend_cache.get(
            (start, end), lambda: fetch_yahoo_calendar(start, end)
        )
    source_status["Yahoo Finance"] = yahoo_status
    source_status[BINANCE_SOURCE] = binance_status
    source_status[FINVIZ] = finviz_status
    yahoo_rows, closes, unavailable_symbols, unavailable_schedules, watchlist_size = yahoo or ([], {}, [], [], 0)
    rows.extend(yahoo_rows)
    for row in binance_rows:
        history = closes.get((row["mic"], row["ticker"]), {})
        prior_session = max((session for session in history if session < row["ex_dividend_date"]), default=None)
        rows.append({**row, "reference_close": history.get(prior_session)})
    try:
        announcements = await asyncio.to_thread(read_announcements, start, end, closes)
    except REQUEST_ERRORS:
        announcements = None
    source_status["Объявления эмитентов"] = "unavailable" if announcements is None else "live"
    rows.extend(announcements or ())
    try:
        ishares = await asyncio.to_thread(read_ishares_schedule, start, end)
    except REQUEST_ERRORS:
        ishares = None
    source_status[ISHARES] = "unavailable" if ishares is None else "live"
    rows.extend(ishares or ())
    try:
        binance_events = await asyncio.to_thread(read_binance_calendar, start, end, closes)
    except REQUEST_ERRORS:
        binance_events = None
    source_status["Binance CSV"] = (
        "unavailable" if binance_events is None else "live" if binance_events else "disabled"
    )
    rows.extend(binance_events or ())
    if (yahoo is None and binance_calendar is None and finviz_calendar is None and not rows
            and all(result is None for result, _ in responses.values())):
        raise DividendDataUnavailable(
            "Не удалось получить события с Binance или из других источников за этот период."
        )

    reference, *listings = await asyncio.gather(
        ticker_cache.get("tickers", fetch_tickers),
        *(exchange_caches[name].get(name, lambda feed=feed: list(feed())) for name, feed in EXCHANGE_FEEDS.items()),
    )
    world_reference = {}
    world_reference_status = {}
    if any(row.get("source") == "Twelve Data" for row in rows):
        catalogs = await asyncio.gather(*(
            cache.get(path, lambda path=path: fetch_world_reference(path, world_key))
            for path, cache in world_reference_caches.items()
        ))
        for path, (catalog, status) in zip(world_reference_caches, catalogs):
            world_reference.update(catalog or {})
            world_reference_status[path] = status
    tickers, ticker_status = reference
    exchange_status = {name: status for name, (_, status) in zip(EXCHANGES, listings)}
    instruments = match_futures(listings, tickers or {})
    events = build_events(rows, tickers or {}, world_reference, instruments, start, end)
    return {
        "events": events,
        "source_status": source_status, "ticker_status": ticker_status,
        "world_reference_status": world_reference_status, "exchange_status": exchange_status,
        "watchlist_size": watchlist_size, "unavailable_symbols": unavailable_symbols,
        "unavailable_schedules": unavailable_schedules,
        "announcements_count": len(announcements or ()),
        "binance_count": sum(event["source"] == BINANCE_SOURCE for event in events),
        "binance_failures": binance_failures,
        "finviz_failures": finviz_failures,
    }
