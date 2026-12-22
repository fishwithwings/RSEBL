"""
RSEBL Scraper
Scrapes stock prices, historical data, and news from rsebl.org.bt
Saves results to:
  data/stocks.json   - current prices
  data/history.json  - per-stock historical prices
  data/news.json     - news and announcements
"""

import json
import math
import os
import re
from datetime import datetime, timezone

from playwright.sync_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeout, sync_playwright

DATA_DIR = os.path.join(os.path.dirname(__file__), "..", "data")
BASE_URL = "https://rsebl.org.bt"
SERVICES_URL = "https://www.services.rsebl.org.bt/agm"

KNOWN_SYMBOLS = [
    "BNBL", "RICB", "GICB", "BIL", "TBL", "BFAL", "BCCL",
    "BTCL", "BPCL", "KCL", "BBPL", "BSRM", "DPNBL", "BODB",
    "STCBL", "DWAL", "BFSL", "JMCL",
]


# ─── Helpers ─────────────────────────────────────────────────────────────────

def parse_number(value):
    """Return a number, or None for blanks and placeholders such as "N/A"."""
    if value is None:
        return None
    clean = str(value).replace(",", "").replace("Nu.", "").replace("%", "").strip()
    try:
        number = float(clean)
    except ValueError:
        return None
    return round(number, 2) if math.isfinite(number) else None


def page_json(page, path, url_part, timeout=30000):
    """Open a page and return the JSON it loads from a URL containing url_part."""
    with page.expect_response(
        lambda r: url_part in r.url and r.status == 200, timeout=timeout
    ) as info:
        page.goto(f"{BASE_URL}{path}", wait_until="domcontentloaded", timeout=timeout)
    return info.value.json()


def deduplicate_daily(entries):
    """Keep one (last) price per calendar date, sorted ascending."""
    daily = {}
    for e in entries:
        if not e.get("date") or not e.get("close"):
            continue
        date_key = str(e["date"])[:10]
        try:
            daily[date_key] = float(e["close"])
        except (ValueError, TypeError):
            pass
    return [{"date": k, "close": v} for k, v in sorted(daily.items())]


# ─── Stocks (screener page) ───────────────────────────────────────────────────

def scrape_stocks(page):
    """Every listed share, from the data the screener page is sent.

    The visible table is not reliable to read: it is redrawn while the page
    loads and shows 15 rows at a time, which used to save an empty list on some
    days and the first page twice on others.
    """
    response = page.goto(f"{BASE_URL}/screener", wait_until="domcontentloaded", timeout=30000)
    return parse_rsc_stocks(response.text())


def parse_rsc_stocks(html):
    stocks = {}
    for item in rsc_objects(html):
        symbol = item.get("symbol")
        if not isinstance(symbol, str) or "regularMarketPrice" not in item or "marketCap" not in item:
            continue
        price = parse_number(item["regularMarketPrice"])
        eps = parse_number(item.get("trailingEps"))
        stocks[symbol] = {
            "symbol":     symbol,
            "name":       item.get("shortName"),
            # Shown as N/A by the exchange when there are no earnings.
            "pe_ratio":   round(price / eps, 2) if price and eps else None,
            "price":      price,
            "change":     parse_number(item.get("regularMarketChange")),
            "change_pct": parse_number(item.get("regularMarketChangePercent")),
            "volume":     parse_number(item.get("lastTradedVol")),
            "value":      parse_number(item.get("lastTradedVal")),
            "market_cap": parse_number(item["marketCap"]),
        }
    return [stocks[symbol] for symbol in sorted(stocks)]


# ─── BSI index ────────────────────────────────────────────────────────────────

def scrape_bsi(page):
    """The index value the exchange's own /bsi page loads."""
    try:
        data = page_json(page, "/bsi", "/api/v2/bsi")
        return parse_number(data[0]["index"])
    except (PlaywrightError, ValueError, KeyError, IndexError, TypeError) as e:
        print(f"WARNING: Could not read the BSI: {e}")
        return None


# ─── Historical prices ────────────────────────────────────────────────────────

def scrape_history(page):
    """
    Extract per-stock price history from the homepage RSC payload.
    The Next.js homepage embeds ~75k date/close entries across all stocks
    in self.__next_f.push([1, "..."]) script tags.
    """
    histories = {}

    # Step 1: Try JavaScript evaluation via React fiber tree
    print("  Trying JS fiber evaluation...")
    try:
        page.goto(BASE_URL, wait_until="networkidle", timeout=60000)
    except PlaywrightTimeout:
        try:
            page.goto(BASE_URL, wait_until="domcontentloaded", timeout=30000)
        except PlaywrightTimeout:
            print("  Could not load homepage.")
            return histories

    try:
        fiber_result = page.evaluate("""
            () => {
                const results = {};
                function traverse(fiber, depth) {
                    if (!fiber || depth > 80) return;
                    try {
                        const props = fiber.memoizedProps || {};
                        // Look for a prop that is an array of {date, close} objects
                        // paired with a script/symbol prop
                        const sym = props.script || props.symbol || props.ticker || null;
                        for (const key of Object.keys(props)) {
                            const val = props[key];
                            if (
                                Array.isArray(val) && val.length > 10 &&
                                val[0] && typeof val[0] === 'object' &&
                                val[0].date && val[0].close
                            ) {
                                if (sym) results[sym] = val;
                            }
                        }
                    } catch(e) {}
                    traverse(fiber.child, depth + 1);
                    traverse(fiber.sibling, depth + 1);
                }
                // Walk all DOM roots
                const allEls = document.querySelectorAll('[id], [data-symbol], [data-script]');
                allEls.forEach(el => {
                    const key = Object.keys(el).find(k => k.startsWith('__reactFiber'));
                    if (key) traverse(el[key], 0);
                });
                return results;
            }
        """)
        if fiber_result:
            for sym, arr in fiber_result.items():
                if sym in KNOWN_SYMBOLS or len(sym) <= 6:
                    histories[sym] = deduplicate_daily(arr)
                    print(f"    {sym}: {len(histories[sym])} days (fiber)")
    except Exception as e:
        print(f"  Fiber eval failed: {e}")

    if histories:
        return histories

    # Step 2: Fallback — parse raw RSC payload from the HTML
    print("  Falling back to RSC HTML parsing...")
    try:
        html = page.content()
        histories = parse_rsc_history(html)
    except Exception as e:
        print(f"  RSC parse failed: {e}")

    return histories


def rsc_objects(html):
    """Yield every JSON object in the data a Next.js page embeds in its HTML.

    History arrays can exceed 400 KB. Never truncate them or infer ownership
    from a nearby symbol: both can silently drop or misattribute price data.
    """
    chunks = []
    for match in re.finditer(
        r'self\.__next_f\.push\(\s*\[\s*1\s*,\s*("(?:[^"\\]|\\.)*")\s*\]\s*\)',
        html,
    ):
        try:
            chunks.append(json.loads(match.group(1)))
        except json.JSONDecodeError:
            continue
    full_rsc = "".join(chunks)
    print(f"  RSC payload: {len(full_rsc):,} chars")

    def walk(value):
        if isinstance(value, dict):
            yield value
            value = value.values()
        elif not isinstance(value, list):
            return
        for child in value:
            if isinstance(child, (dict, list)):
                yield from walk(child)

    # Flight JSON records are newline-delimited hexadecimal IDs followed by a
    # colon. Other record types (module metadata, text, etc.) are ignored.
    for match in re.finditer(r"^[0-9a-fA-F]+:(.*)$", full_rsc, re.MULTILINE):
        try:
            yield from walk(json.loads(match.group(1)))
        except (json.JSONDecodeError, RecursionError):
            continue


def parse_rsc_history(html):
    """Associate each complete history with the symbol in its own record."""
    histories = {}
    for item in rsc_objects(html):
        symbol = item.get("symbol") or item.get("script") or item.get("ticker")
        entries = item.get("history")
        if isinstance(symbol, str) and isinstance(entries, list):
            daily = deduplicate_daily([entry for entry in entries if isinstance(entry, dict)])
            if daily and len(daily) > len(histories.get(symbol, [])):
                histories[symbol] = daily
    for symbol, daily in histories.items():
        print(f"    {symbol}: {len(daily)} days (RSC)")
    return histories


def scrape_missing_histories(page, symbols):
    """Histories for shares the homepage leaves out, from each share's own page."""
    histories = {}
    for symbol in symbols:
        try:
            points = page_json(page, f"/stocks/{symbol}", f"/fetch-price-movement/{symbol}")
            daily = deduplicate_daily([
                {"date": datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat(), "close": close}
                for ms, close in points
            ])
        except (PlaywrightError, ValueError, TypeError) as e:
            print(f"WARNING: No history for {symbol}: {e}")
            continue
        if daily:
            histories[symbol] = daily
            print(f"    {symbol}: {len(daily)} days (share page)")
    return histories


# ─── News & Announcements ─────────────────────────────────────────────────────

def scrape_news(page):
    """Announcements from the feed the exchange's news page loads, newest first."""
    try:
        items = page_json(page, "/news-and-announcements", "/api/fetch-news")
        news = [{
            "title": item["title"].strip(),
            "date": item.get("created_at"),
            "url": f"{SERVICES_URL}/storage/{item['file_path']}" if item.get("file_path")
                   else f"{BASE_URL}/news-and-announcements",
        } for item in items if (item.get("title") or "").strip()]
    except (PlaywrightError, ValueError, KeyError, AttributeError, TypeError) as e:
        print(f"WARNING: Could not read announcements: {e}")
        return []
    news.sort(key=lambda item: item["date"] or "", reverse=True)
    return news[:40]


# ─── Save helpers ─────────────────────────────────────────────────────────────

def load_json(filename):
    try:
        with open(os.path.join(DATA_DIR, filename), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_json(filename, data):
    os.makedirs(DATA_DIR, exist_ok=True)
    path = os.path.join(DATA_DIR, filename)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    print(f"  Saved {path}")


# ─── Main ─────────────────────────────────────────────────────────────────────

def main():
    timestamp = datetime.now(timezone.utc).isoformat()

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent="Mozilla/5.0 (compatible; RSEBLTracker/1.0)"
        )
        page = context.new_page()

        print("Scraping BSI index...")
        bsi = scrape_bsi(page)
        print(f"  BSI: {bsi}")

        print("Scraping stocks...")
        stocks = scrape_stocks(page)
        print(f"  Found {len(stocks)} securities")

        print("Scraping historical prices...")
        histories = scrape_history(page)
        print(f"  Got history for {len(histories)} stocks")

        missing = [s["symbol"] for s in stocks if s["symbol"] not in histories]
        if histories and missing:
            histories.update(scrape_missing_histories(page, missing))
            # Keep yesterday's chart for a share whose page did not load today.
            previous = load_json("history.json").get("history", {})
            for symbol in missing:
                if symbol not in histories and symbol in previous:
                    histories[symbol] = previous[symbol]

        print("Scraping news & announcements...")
        news = scrape_news(page)
        print(f"  Found {len(news)} items")

        browser.close()

    if not histories:
        raise RuntimeError("No stock histories extracted; refusing to overwrite market data.")

    if not stocks:
        raise RuntimeError("No securities found; refusing to overwrite market data.")

    # A page that did not load must not blank or falsify what visitors see.
    if not news:
        news = load_json("news.json").get("news", [])

    save_json("stocks.json", {
        "updated_at": timestamp,
        "bsi": bsi,
        "stocks": stocks,
    })

    save_json("history.json", {
        "updated_at": timestamp,
        "history": histories,
    })

    save_json("news.json", {
        "updated_at": timestamp,
        "news": news,
    })

    print("Done.")


if __name__ == "__main__":
    main()

