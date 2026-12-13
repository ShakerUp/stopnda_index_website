import json
import math
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import Request, urlopen


FINVIZ = "Finviz"
FINVIZ_URL = "https://finviz.com/calendar/dividends"
ISHARES = "Расписание iShares"
ISHARES_PATH = Path(__file__).with_name("dividend_ishares_schedule.json")
MONTHS = dict(zip("Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split(), range(1, 13)))


def fetch_finviz_day(day):
    from bs4 import BeautifulSoup

    date_key = day.isoformat()
    display_date = f"{list(MONTHS)[day.month - 1]} {day.day}, {day.year}"
    events = []
    seen = set()
    for page in range(1, 21):
        source_url = f"{FINVIZ_URL}?{urlencode({'dateFrom': date_key, 'page': page})}"
        request = Request(source_url, headers={"Accept": "text/html", "User-Agent": "Mozilla/5.0"})
        try:
            with urlopen(request, timeout=5) as response:
                soup = BeautifulSoup(response.read(), "html.parser")
        except OSError:
            if events:
                return events, False
            raise
        heading = soup.find("title")
        if heading is None or heading.get_text(strip=True) != "Dividends Calendar":
            raise ValueError("Unexpected Finviz response")
        rows = soup.select("tr.dividends_table-row")
        if page > 1 and not rows:
            return events, False
        for row in rows:
            cells = row.find_all("td", recursive=False)
            if len(cells) < 4 or cells[2].get_text(" ", strip=True) != display_date:
                raise ValueError("Finviz did not return the requested ex-date")
            symbol_link = cells[0].find("a", href=True)
            ticker = symbol_link.get_text(strip=True) if symbol_link else ""
            if not re.fullmatch(r"[A-Z0-9][A-Z0-9.\-]{0,15}", ticker):
                continue
            raw_amount = cells[3].get_text(strip=True).replace(",", "")
            amount = float(raw_amount[1:]) if re.fullmatch(r"\$\d+(?:\.\d+)?", raw_amount) else None
            if amount is not None and (amount <= 0 or not math.isfinite(amount)):
                amount = None
            key = (ticker, amount)
            if key in seen:
                continue
            seen.add(key)
            events.append({
                "ticker": ticker, "name": cells[1].get_text(" ", strip=True), "region": "US",
                "ex_dividend_date": date_key, "cash_amount": amount,
                "currency": "USD" if amount is not None else None,
                "source": FINVIZ, "source_url": source_url,
            })
        next_page = soup.find("a", title="Go to next page")
        if next_page is None or next_page.has_attr("disabled"):
            return events, True
        params = parse_qs(urlsplit(next_page["href"]).query)
        if params.get("page") != [str(page + 1)] or params.get("dateFrom") != [date_key]:
            raise ValueError("Unexpected Finviz pagination")
    return events, False


def fetch_finviz_calendar(start, end):
    def fetch(day):
        try:
            return fetch_finviz_day(day)
        except (ImportError, OSError, KeyError, TypeError, ValueError):
            return None

    days = [start + timedelta(days=offset) for offset in range((end - start).days + 1)]
    weekdays = [day for day in days if day.weekday() < 5]
    with ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(fetch, weekdays))
    unavailable = results.count(None)
    if weekdays and unavailable == len(weekdays):
        raise ValueError("Finviz calendar unavailable")
    available = [result for result in results if result is not None]
    incomplete = sum(not complete for _, complete in available)
    return [event for events, _ in available for event in events], unavailable + incomplete


def read_ishares_schedule(start, end):
    with ISHARES_PATH.open(encoding="utf-8") as file:
        schedule = json.load(file)
    start_key, end_key = start.isoformat(), end.isoformat()
    return [
        {
            "ticker": ticker, "region": "US", "asset_type": "etf", "ex_dividend_date": ex_date,
            "source": ISHARES, "source_url": f"{schedule['source_url']}#page={group['page']}",
            "scheduled": True,
        }
        for group in schedule["groups"]
        for ex_date in group["ex_dates"] if start_key <= ex_date <= end_key
        for ticker in group["tickers"]
    ]
