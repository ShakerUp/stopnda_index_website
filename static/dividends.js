const byId = (id) => document.getElementById(id);
const element = (tag, text, className) => {
  const node = document.createElement(tag);
  if (text) node.textContent = text;
  if (className) node.className = className;
  return node;
};

const now = new Date();
const firstOfMonth = (year, month) => new Date(year, month, 1, 12);
const dateKey = (date) => [
  date.getFullYear(),
  String(date.getMonth() + 1).padStart(2, "0"),
  String(date.getDate()).padStart(2, "0"),
].join("-");
const monthFormat = new Intl.DateTimeFormat("ru", { month: "long", year: "numeric" });
const dayFormat = new Intl.DateTimeFormat("ru", { dateStyle: "long" });
const amountFormat = new Intl.NumberFormat("ru", { maximumFractionDigits: 8 });
const percentFormat = new Intl.NumberFormat("ru", { style: "percent", maximumFractionDigits: 3 });
const categories = { stock: "Акция", etf: "ETF", other: "Другой актив / без категории" };
const distributions = { special: "Разовая выплата", supplemental: "Дополнительная выплата", irregular: "Нерегулярная выплата" };
const filters = ["ticker", "type", "market", "exchange"].map(byId);
const dialog = byId("day-dialog");
let month = firstOfMonth(now.getFullYear(), now.getMonth());
let days = [];
let calendar;
let request;
let statusMessage = "";
let chips = new Map();
const closingPrices = new Map();

function amountLabel(event) {
  if (event.amount == null) return "—";
  return [amountFormat.format(event.amount), event.currency].filter(Boolean).join(" ");
}

function priceKey(event) {
  return JSON.stringify([event.ticker, event.mic || "", event.region === "US"]);
}

function cachedClose(key) {
  const cached = closingPrices.get(key);
  if (cached && Date.now() - cached.received < (cached.close.status === "stale" ? 60000 : 900000)) {
    return cached.close;
  }
  closingPrices.delete(key);
}

function inMajorUnits(amount, currency) {
  const subunits = { GBp: "GBP", GBX: "GBP", ZAc: "ZAR", ZAC: "ZAR", ILA: "ILS" };
  return subunits[currency] ? [amount / 100, subunits[currency]] : [amount, currency];
}

function payoutRatio(event, close) {
  const currency = event.currency || event.listing_currency;
  if (!close || event.amount == null || !currency || !close.currency) return null;
  const [amount, payoutUnit] = inMajorUnits(event.amount, currency);
  const [price, priceUnit] = inMajorUnits(close.price, close.currency);
  return payoutUnit === priceUnit ? amount / price : null;
}

function chipValue(event, close) {
  if (event.date_status === "estimated") return "прогноз";
  if (event.date_status === "conditional") return "если будет";
  if (event.scheduled) return "по плану";
  const ratio = payoutRatio(event, close);
  if (ratio == null) return amountLabel(event);
  return `${event.currency ? "" : "≈ "}${percentFormat.format(ratio)}`;
}

async function showRatio(event, output, button) {
  const key = priceKey(event);
  button.disabled = true;
  output.textContent = "Загружаем цену закрытия…";
  try {
    let close = event.reference_close || cachedClose(key);
    if (!close) {
      const params = new URLSearchParams({
        ticker: event.ticker, mic: event.mic || "", us_listing: String(event.region === "US"),
      });
      const response = await fetch(`/api/dividends/close?${params}`);
      close = await response.json();
      if (!response.ok) throw new Error();
      closingPrices.set(key, { close, received: Date.now() });
    }
    const ratio = payoutRatio(event, close);
    if (ratio == null) {
      output.textContent = "Валюта выплаты и валюта котировки не сопоставимы.";
      button.hidden = true;
      return;
    }
    const basis = [amountFormat.format(close.price), close.currency, close.as_of].filter(Boolean).join(" · ");
    const estimate = event.currency ? "" : " · оценка в валюте листинга";
    const cached = close.status === "stale" ? " · цена из кеша" : "";
    output.textContent = `${chipValue(event, close)} от цены закрытия (${basis})${estimate}${cached}`;
    button.hidden = true;
    for (const [chip, payout] of chips.get(key) || []) {
      chip.textContent = chipValue(payout, payout.reference_close || cachedClose(key));
    }
  } catch {
    output.textContent = "Не удалось получить цену закрытия. Попробуйте позже.";
  } finally {
    button.disabled = false;
  }
}

function marketKey(event) {
  return event.market?.trim().toUpperCase() || "";
}

function updateMarkets(events) {
  const select = byId("market");
  const selected = select.value;
  const options = new Map(events.filter(marketKey).map((event) => [marketKey(event), event.market]));
  if (selected && !options.has(selected)) options.set(selected, selected);
  const all = element("option", "Все рынки листинга");
  all.value = "";
  const items = [...options].sort((a, b) => a[1].localeCompare(b[1]));
  select.replaceChildren(all, ...items.map(([key, name]) => {
    const option = element("option", name);
    option.value = key;
    return option;
  }));
  select.value = selected;
}

function showDay(day, events) {
  byId("day-title").textContent = `Экс-дата · ${dayFormat.format(day)}`;
  const details = events.map((event) => {
    const article = element("article", "", "event-detail");
    const label = [event.ticker, event.name].filter(Boolean).join(" · ");
    article.append(element("strong", label));
    article.append(element("p", [categories[event.asset_type], event.market, event.country, distributions[event.distribution_type]].filter(Boolean).join(" · ")));
    const dateNote = {
      estimated: "Прогноз экс-даты. Эмитент пока не подтвердил её.",
      conditional: "Дата из расписания на случай дополнительного распределения. Выплата не объявлена.",
    }[event.date_status];
    article.append(element("p", dateNote || (event.scheduled ? "Экс-дата по расписанию. Сумма выплаты не подтверждена." :
      event.amount == null ? "Нет данных о сумме выплаты" : `Выплата на одну бумагу · ${amountLabel(event)}`)));
    if (event.pay_date) {
      article.append(element("p", `Дата выплаты · ${dayFormat.format(new Date(event.pay_date + "T12:00:00"))}`));
    }
    if (event.amount != null && !event.currency) {
      article.append(element("p", event.listing_currency
        ? `Источник не указал валюту выплаты. Валюта листинга: ${event.listing_currency}`
        : "Источник не указал валюту выплаты"));
    }
    if (event.amount != null && (event.currency || event.listing_currency) && (event.mic || event.region === "US")) {
      const ratioButton = element("button", "Рассчитать % от цены");
      ratioButton.type = "button";
      const ratioOutput = element("p");
      ratioOutput.setAttribute("role", "status");
      ratioButton.addEventListener("click", () => showRatio(event, ratioOutput, ratioButton));
      article.append(ratioButton, ratioOutput);
      if (event.reference_close || cachedClose(priceKey(event))) showRatio(event, ratioOutput, ratioButton);
    }
    if (event.instruments.length) {
      const list = element("ul");
      for (const { exchange, symbol, kind } of event.instruments) {
        list.append(element("li", `${exchange} · ${symbol} · ${kind}`));
      }
      article.append(list);
    }
    if (event.source_url) {
      const link = element("a", event.date_status === "estimated" ? "Источник прогноза" : event.source);
      link.href = event.source_url;
      article.append(link);
    } else if (event.source) {
      article.append(element("p", `Источник выплаты · ${event.source}`));
    }
    return article;
  });
  byId("day-events").replaceChildren(...details);
  dialog.showModal();
}

function render() {
  const [query, type, market, exchange] = filters.map((input) => input.value.trim());
  const search = query.toLowerCase();
  const grouped = new Map();
  let visible = 0;
  for (const event of calendar?.events || []) {
    if (type && event.asset_type !== type) continue;
    if (search && ![event.ticker, event.name].some((value) => value?.toLowerCase().includes(search))) continue;
    if (market && marketKey(event) !== market) continue;
    if (exchange && !event.instruments.some((instrument) => instrument.exchange === exchange)) continue;
    if (!grouped.has(event.ex_date)) grouped.set(event.ex_date, []);
    grouped.get(event.ex_date).push(event);
    if (event.ex_date.slice(0, 7) === dateKey(month).slice(0, 7)) visible++;
  }

  const messages = [statusMessage];
  if (calendar) {
    messages.push(visible ? `${visible} событий по бумагам с фьючерсами за месяц` :
      "По доступным каталогам нет событий для бумаг с фьючерсами");
    const limited = Object.entries(calendar.exchange_status).filter(([, state]) => state !== "live");
    if (limited.length) {
      messages.push(`Каталоги бирж недоступны или из кеша: ${limited.map(([name]) => name).join(", ")}`);
    }
    if (calendar.ticker_status !== "live") messages.push("Справочник тикеров недоступен или из кеша");
    const sources = calendar.source_status;
    if (calendar.watchlist_size) messages.push(`Yahoo Finance · список из ${calendar.watchlist_size} бумаг`);
    if (calendar.unavailable_symbols?.length) messages.push(`Нет данных по ${calendar.unavailable_symbols.length} бумагам списка`);
    if (calendar.unavailable_schedules?.length) messages.push(`Будущие даты недоступны по ${calendar.unavailable_schedules.length} бумагам списка`);
    if (sources["Twelve Data"] === "unavailable") messages.push("Twelve Data недоступен");
    if (sources["Yahoo Finance"] === "unavailable") messages.push("Yahoo Finance недоступен");
    if (sources["Объявления эмитентов"] === "unavailable") messages.push("Не удалось прочитать файл объявлений");
    if (sources["Binance Stock Calendar"] === "unavailable") messages.push("Лента выплат Binance недоступна");
    if (calendar.binance_count) messages.push(`Binance: ${calendar.binance_count} выплат`);
    if (calendar.binance_failures) messages.push(`Binance не ответил по ${calendar.binance_failures} тикерам`);
    if (sources["Binance CSV"] === "unavailable") messages.push("Не удалось прочитать импорт Binance");
    if (sources.Finviz === "unavailable") messages.push("Рыночный календарь США недоступен");
    if (calendar.finviz_failures) messages.push(`Рыночный календарь США неполон за ${calendar.finviz_failures} дн.`);
    if (sources["Расписание iShares"] === "unavailable") messages.push("Расписание iShares недоступно");
    if (calendar.announcements_count && !calendar.watchlist_size
        && sources["Massive"] !== "live" && sources["Twelve Data"] !== "live") {
      messages.push("Показаны объявления и расписания эмитентов");
    }
    if (!calendar.watchlist_size && sources["Twelve Data"] !== "live" && sources["Twelve Data"] !== "stale" && sources["Massive"] === "live") {
      messages.push("Автоматический календарь · рынок США");
    }
    if (sources["Massive"] === "unavailable") messages.push("Дополнительный источник по США недоступен");
    const cached = Object.entries(sources).filter(([, state]) => state === "stale");
    if (cached.length) messages.push(`Выплаты из кеша: ${cached.map(([name]) => name).join(", ")}`);
    if (Object.values(calendar.world_reference_status).some((state) => state !== "live")) {
      messages.push("Международный справочник бумаг доступен частично или из кеша");
    }
  }
  byId("status").textContent = messages.filter(Boolean).join(" · ");
  chips = new Map();
  byId("calendar").replaceChildren(...days.map((day) => {
    const key = dateKey(day);
    const cell = element("div", "", "calendar-day");
    if (day.getMonth() !== month.getMonth()) cell.classList.add("outside");
    if (key === dateKey(now)) cell.classList.add("current");
    const number = element("time", String(day.getDate()), "day-number");
    number.dateTime = key;
    cell.append(number);
    const events = (grouped.get(key) || []).sort((a, b) => (
      Number(b.instruments.length > 0) - Number(a.instruments.length > 0)
      || Number(b.amount != null) - Number(a.amount != null)
      || a.ticker.localeCompare(b.ticker)
    ));
    for (const event of events.slice(0, 3)) {
      const button = element("button", "", `event-chip ${event.asset_type}`);
      button.type = "button";
      button.append(element("strong", event.asset_type === "etf" ? `ETF ${event.ticker}` : event.ticker));
      const key = priceKey(event);
      const value = element("span", chipValue(event, event.reference_close || cachedClose(key)), "amount");
      button.append(value);
      if (!chips.has(key)) chips.set(key, []);
      chips.get(key).push([value, event]);
      button.title = [event.name, event.market, ...new Set(event.instruments.map(({ exchange }) => exchange))].filter(Boolean).join(" · ");
      button.addEventListener("click", () => showDay(day, [event]));
      cell.append(button);
    }
    if (events.length > 3) {
      const more = element("button", `+ ещё ${events.length - 3}`, "more");
      more.type = "button";
      more.addEventListener("click", () => showDay(day, events));
      cell.append(more);
    }
    return cell;
  }));
}

async function loadMonth() {
  request?.abort();
  const controller = new AbortController();
  request = controller;
  calendar = null;
  statusMessage = "Загрузка календаря…";
  byId("retry").hidden = true;
  byId("month").textContent = monthFormat.format(month);
  byId("previous").disabled = month.getFullYear() === 2000 && month.getMonth() === 0;
  byId("next").disabled = month.getFullYear() === 2100 && month.getMonth() === 11;
  const mondayOffset = (month.getDay() + 6) % 7;
  const lastDay = new Date(month.getFullYear(), month.getMonth() + 1, 0).getDate();
  const cellCount = Math.ceil((mondayOffset + lastDay) / 7) * 7;
  days = Array.from({ length: cellCount }, (_, index) =>
    new Date(month.getFullYear(), month.getMonth(), 1 - mondayOffset + index, 12)
  );
  render();
  const start = dateKey(days.find((day) => day.getFullYear() >= 2000));
  const end = dateKey(days.filter((day) => day.getFullYear() <= 2100).pop());
  const params = new URLSearchParams({ start, end });
  try {
    const response = await fetch(`/api/dividends?${params}`, { signal: controller.signal });
    const data = await response.json();
    if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : "");
    if (request !== controller) return;
    calendar = data;
    updateMarkets(calendar.events);
    statusMessage = "";
  } catch (error) {
    if (request !== controller || error.name === "AbortError") return;
    statusMessage = error instanceof SyntaxError ? "Календарь недоступен." : error.message || "Календарь недоступен.";
    byId("retry").hidden = false;
  }
  render();
}

function moveMonth(offset) {
  month = firstOfMonth(month.getFullYear(), month.getMonth() + offset);
  loadMonth();
}

filters.forEach((input) => input.addEventListener(input.type === "search" ? "input" : "change", render));
byId("previous").addEventListener("click", () => moveMonth(-1));
byId("next").addEventListener("click", () => moveMonth(1));
byId("today").addEventListener("click", () => {
  month = firstOfMonth(now.getFullYear(), now.getMonth());
  loadMonth();
});
byId("retry").addEventListener("click", loadMonth);
loadMonth();
