#!/usr/bin/env python3
"""Refresh data/prices.json from the upstream market feeds.

Runs on GitHub Actions every 15 minutes. On success it rewrites
data/prices.json; failed sections keep their previous values so the site
never goes blank. Exits non-zero only when no quotes could be produced at
all, which prevents a broken file from being committed.
"""
import datetime
import email.utils
import json
import os
import re
import sys
import urllib.parse
import urllib.request
import xml.etree.ElementTree
from html import unescape

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data", "prices.json")
SYMBOLS = {"dollar": "price_dollar_rl", "euro": "price_eur", "gold": "geram18"}
# Primary source: arzdigital.com converter pairs (1 unit of the quote currency
# in toman). TGJU stays as the automatic fallback.
ARZ_PAIRS = {
    "dollar": ("united-states-dollar", "USD"),
    "euro": ("euro", "EUR"),
    "gold": ("gold-gerami-18", "GOLD18"),
}
ARZ_RATE_RE = re.compile(
    r"1\s*</span>\s*(USD|EUR|GOLD18)\s*</td>\s*<td[^>]*>\s*(?:<span[^>]*>)?([\d,]+(?:\.\d+)?)\s*(?:</span>)?\s*IRT",
    re.I,
)
UA = {"user-agent": "Mozilla/5.0 (compatible; TradeJournal/1.0)", "accept": "application/json"}


def fetch(url, timeout=40):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def previous():
    try:
        with open(DATA, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


out = previous()
out.setdefault("quotes", {})
out.setdefault("rates", {})
out.setdefault("events", [])
ok = False
quotes_source = "call.tgju.org"
today = datetime.datetime.now(datetime.timezone.utc).date().isoformat()

# 1a) Primary: arzdigital.com converter pairs (free-market prices in toman).
try:
    quotes = {}
    for kind, (slug, unit) in ARZ_PAIRS.items():
        html = fetch(f"https://arzdigital.com/wp-json/arz/v1/converter-pair?base=ir-toman&quote={slug}").get("rateTablesHtml", "") or ""
        match = ARZ_RATE_RE.search(html)
        if not match or match.group(1).upper() != unit:
            raise ValueError(f"rate row for {unit} not found on arzdigital")
        toman = float(match.group(2).replace(",", ""))
        if not toman > 0:
            raise ValueError(f"bad arzdigital toman for {kind}: {toman}")
        quotes[kind] = {"toman": toman, "publishedAt": today}
    out["quotes"] = quotes
    quotes_source = "arzdigital.com"
    ok = True
    print("quotes OK (arzdigital):", {k: v["toman"] for k, v in quotes.items()})
except Exception as error:
    print("arzdigital quotes FAILED, falling back to TGJU:", error)

# 1b) Fallback: TGJU live quotes (same parsing as the app: rial / 10 = toman).
if not ok:
    try:
        current = fetch("https://call.tgju.org/ajax.json")["current"]
        for kind, symbol in SYMBOLS.items():
            item = current.get(symbol) or {}
            price = float(str(item.get("p", "")).replace(",", "").strip())
            stamp = str(item.get("ts", ""))[:10]
            if not (price > 0 and re.fullmatch(r"\d{4}-\d{2}-\d{2}", stamp)):
                raise ValueError(f"bad quote for {symbol}: p={item.get('p')!r} ts={item.get('ts')!r}")
            datetime.date.fromisoformat(stamp)  # sanity check
            out["quotes"][kind] = {"toman": price / 10, "publishedAt": stamp}
        ok = True
        print("quotes OK (tgju):", {k: v["toman"] for k, v in out["quotes"].items()})
    except Exception as error:
        print("quotes FAILED:", error)

# 2) Global exchange rates (open.er-api.com, passed through as-is).
try:
    rates = fetch("https://open.er-api.com/v6/latest/USD")
    if rates.get("result") == "success" and rates.get("rates", {}).get("EUR"):
        out["rates"] = {"result": "success", "time_last_update_utc": rates.get("time_last_update_utc"), "rates": rates["rates"]}
        ok = True
        print("rates OK:", len(rates["rates"]), "currencies")
except Exception as error:
    print("rates FAILED:", error)

# 2b) Foreign-currency rates to toman (91 fiats) from the arzdigital market
# API — the same numbers arzdigital.com/currencies shows. Compact rows keep
# the snapshot small; the app reads live first and this snapshot as fallback.
try:
    raw = fetch("https://lake.arzdigital.com/web/api/v1/pub/fiats?limit=100").get("data") or []
    fiats = []
    for item in raw:
        try:
            symbol = str(item.get("symbol") or "").strip().upper()
            toman = float(item.get("toman"))
            usd = float(item.get("usd"))
            if not symbol or not toman > 0 or usd < 0:
                continue
            change = item.get("price_change_percent_irt_24h")
            fiats.append({
                "s": symbol,
                "n": str(item.get("fa_name") or item.get("name") or symbol).strip(),
                "t": round(toman, 2),
                "u": round(usd, 6),
                "c": round(float(change), 2) if isinstance(change, (int, float)) else None,
            })
        except Exception:
            continue
    if len(fiats) >= 50:
        out["fiats"] = fiats
        out["fiatsUpdatedAt"] = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        ok = True
        print("fiats OK:", len(fiats), "currencies")
    else:
        print("fiats SKIPPED: too few rows", len(fiats))
except Exception as error:
    print("fiats FAILED:", error)

# 2c) Top-100 cryptocurrencies to toman (arzdigital coins API, rank order,
# BTC first — the 100 main coins; the full endpoint serves 1000 but only
# the top 100 are kept). Rendered by the app's crypto section straight
# from the snapshot, so future coin-list changes are data-only and go
# live without an app update.
COIN_ROWS = 100
try:
    raw = fetch("https://lake.arzdigital.com/web/api/v1/pub/coins?limit=100").get("data") or []
    coins = []
    for item in raw:
        try:
            symbol = str(item.get("symbol") or "").strip().upper()
            toman = float(item.get("toman"))
            usd = float(item.get("usd"))
            if not symbol or not toman > 0 or usd < 0:
                continue
            change = item.get("price_change_percent_irt_24h")
            try:
                rank = int(item.get("rank"))
            except Exception:
                rank = 999999
            coins.append({
                "s": symbol,
                "n": str(item.get("fa_name") or item.get("name") or symbol).strip(),
                "t": round(toman, 2),
                "u": round(usd, 6),
                "c": round(float(change), 2) if isinstance(change, (int, float)) else None,
                "r": rank,
            })
        except Exception:
            continue
    coins.sort(key=lambda row: row.get("r") or 999999)
    coins = coins[:COIN_ROWS]
    if coins:
        out["coins"] = coins
        out["coinsUpdatedAt"] = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        ok = True
        print("coins OK:", len(coins), "coins — first:", ", ".join(f"{c['s']}@{c['r']}" for c in coins[:5]))
    else:
        print("coins SKIPPED: no usable rows")
except Exception as error:
    print("coins FAILED:", error)

# 2d) Trading news headlines (RSS: ForexLive, Investing.com forex, CNBC forex).
# Rows are compact: t=title, l=link, s=source, d=published (epoch seconds),
# fa=Persian translation of the title (best effort, falls back to English).
# The app renders this list straight from the snapshot, so the section stays
# live without app updates. Titles are translated to Persian with the free
# Google translate endpoint; a translation cache inside the previous snapshot
# keeps each run to translating only the newest headlines.
NEWS_ROWS = 30
NEWS_FEEDS = [
    ("ForexLive", "https://www.forexlive.com/feed/news"),
    ("Investing.com", "https://www.investing.com/rss/news_1.rss"),
    ("CNBC", "https://www.cnbc.com/id/20910258/device/rss/rss.html"),
]


def translate_fa(text, cache):
    if not text:
        return None
    if text in cache:
        return cache[text]
    try:
        url = (
            "https://translate.googleapis.com/translate_a/single?client=gtx"
            "&sl=en&tl=fa&dt=t&q=" + urllib.parse.quote(text)
        )
        req = urllib.request.Request(url, headers=UA)
        with urllib.request.urlopen(req, timeout=20) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        translated = "".join(part[0] for part in payload[0] if part and part[0]).strip()
        if translated and len(translated) > 2:
            cache[text] = translated
            return translated
    except Exception as error:
        print("translate FAILED:", error)
    return None


try:
    seen, items = set(), []
    for source, feed_url in NEWS_FEEDS:
        try:
            req = urllib.request.Request(feed_url, headers=UA)
            with urllib.request.urlopen(req, timeout=40) as resp:
                feed = xml.etree.ElementTree.fromstring(resp.read())
            for node in feed.findall(".//item"):
                title = unescape((node.findtext("title") or "").strip())
                link = unescape((node.findtext("link") or "").strip())
                pub = (node.findtext("pubDate") or "").strip()
                if not title or not link or title.lower() in seen:
                    continue
                stamp = None
                try:
                    stamp = email.utils.parsedate_to_datetime(pub)
                except Exception:
                    try:
                        stamp = datetime.datetime.strptime(pub, "%Y-%m-%d %H:%M:%S").replace(tzinfo=datetime.timezone.utc)
                    except Exception:
                        stamp = None
                if stamp is None:
                    continue
                seen.add(title.lower())
                items.append({"t": title, "l": link, "s": source, "d": int(stamp.timestamp())})
        except Exception as error:
            print(f"news feed {source} FAILED:", error)
    items.sort(key=lambda i: i["d"], reverse=True)
    if items:
        # Persian titles: reuse translations stored in the previous snapshot,
        # translate only new titles (kept even when a headline rotates out so
        # reappearing stories do not cost a new request).
        fa_cache = {row["t"]: row.get("fa") for row in (out.get("news") or []) if isinstance(row, dict) and row.get("fa")}
        for item in items[:NEWS_ROWS]:
            fa = translate_fa(item["t"], fa_cache)
            if fa:
                item["fa"] = fa
        out["news"] = items[:NEWS_ROWS]
        out["newsUpdatedAt"] = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        ok = True
        translated = sum(1 for i in items[:NEWS_ROWS] if "fa" in i)
        print("news OK:", len(items), "headlines,", translated, "translated — latest:", items[0]["t"][:60])
    else:
        print("news SKIPPED: no usable headlines")
except Exception as error:
    print("news FAILED:", error)

# 2e) Forex/commodity/index futures quotes (Yahoo Finance chart API, free &
# key-less). Compact rows: s=contract symbol, n=Persian name, p=price,
# c=change % vs previous close. The app renders them straight from the
# snapshot, so contract-list changes stay data-only.
FUTURES_ROWS = [
    ("GC=F", "طلا فیوچر (اونس)"),
    ("SI=F", "نقره فیوچر"),
    ("HG=F", "مس فیوچر"),
    ("PL=F", "پلاتین فیوچر"),
    ("CL=F", "نفت وایت فیوچر"),
    ("BZ=F", "نفت برنت فیوچر"),
    ("NG=F", "گاز طبیعی فیوچر"),
    ("6E=F", "یورو/دلار فیوچر"),
    ("6B=F", "پوند/دلار فیوچر"),
    ("6J=F", "ین/دلار فیوچر"),
    ("6A=F", "دلار استرالیا فیوچر"),
    ("6C=F", "دلار کانادا فیوچر"),
    ("6S=F", "فرانک سوئیس فیوچر"),
    ("6N=F", "دلار نیوزیلند فیوچر"),
    ("DX-Y.NYB", "شاخص دلار آمریکا (DXY)"),
    ("ES=F", "اس اند پی ۵۰۰ فیوچر"),
    ("NQ=F", "نزدک ۱۰۰ فیوچر"),
    ("YM=F", "داوجونز فیوچر"),
    ("BTC=F", "بیت‌کوین فیوچر (CME)"),
]

# v1.16: journal-only quote rows (j:1). The app hides them from the Markets
# tile list and uses them for the live floating P/L + the close-dialog's
# «استفاده از قیمت لحظه‌ای» across the whole symbol catalog (spot FX codes,
# CME palladium, world indices, crypto spots and popular US stocks). Data-only:
# changes here go live without an app update.
JOURNAL_ROWS = [
    ("EURUSD=X", 1), ("GBPUSD=X", 1), ("USDJPY=X", 1), ("USDCHF=X", 1),
    ("AUDUSD=X", 1), ("USDCAD=X", 1), ("NZDUSD=X", 1),
    ("EURGBP=X", 1), ("EURJPY=X", 1), ("EURCHF=X", 1), ("EURAUD=X", 1),
    ("EURCAD=X", 1), ("EURNZD=X", 1), ("GBPJPY=X", 1), ("GBPCHF=X", 1),
    ("GBPAUD=X", 1), ("GBPCAD=X", 1), ("GBPNZD=X", 1), ("AUDJPY=X", 1),
    ("AUDCHF=X", 1), ("AUDCAD=X", 1), ("AUDNZD=X", 1), ("NZDJPY=X", 1),
    ("NZDCHF=X", 1), ("NZDCAD=X", 1), ("CADJPY=X", 1), ("CADCHF=X", 1),
    ("CHFJPY=X", 1), ("USDTRY=X", 1), ("USDMXN=X", 1), ("USDZAR=X", 1),
    ("USDSGD=X", 1), ("USDSEK=X", 1), ("USDNOK=X", 1), ("USDDKK=X", 1),
    ("USDPLN=X", 1), ("USDHUF=X", 1), ("USDCZK=X", 1), ("USDHKD=X", 1),
    ("USDCNH=X", 1), ("USDTHB=X", 1), ("USDINR=X", 1), ("USDBRL=X", 1),
    ("EURTRY=X", 1), ("EURPLN=X", 1), ("EURSEK=X", 1), ("EURNOK=X", 1),
    ("EURHUF=X", 1), ("EURCZK=X", 1), ("EURSGD=X", 1), ("EURZAR=X", 1),
    ("GBPTRY=X", 1), ("GBPZAR=X", 1), ("GBPSGD=X", 1), ("AUDSGD=X", 1),
    ("NZDSGD=X", 1), ("SGDJPY=X", 1), ("ZARJPY=X", 1), ("MXNJPY=X", 1),
    ("PA=F", 1),
    ("^FTSE", 1), ("^GDAXI", 1), ("^FCHI", 1), ("^STOXX50E", 1),
    ("^IBEX", 1), ("FTSEMIB.MI", 1), ("^N225", 1), ("^HSI", 1),
    ("^AXJO", 1), ("^RUT", 1), ("^VIX", 1),
    ("BTC-USD", 1), ("ETH-USD", 1), ("XRP-USD", 1), ("LTC-USD", 1),
    ("BCH-USD", 1), ("ADA-USD", 1), ("SOL-USD", 1), ("DOGE-USD", 1),
    ("DOT-USD", 1), ("LINK-USD", 1), ("BNB-USD", 1), ("AVAX-USD", 1),
    ("TRX-USD", 1), ("TON-USD", 1), ("XLM-USD", 1), ("ATOM-USD", 1),
    ("AAPL", 1), ("MSFT", 1), ("TSLA", 1), ("NVDA", 1), ("AMZN", 1),
    ("GOOGL", 1), ("META", 1), ("NFLX", 1), ("AMD", 1), ("INTC", 1),
    ("BA", 1), ("JPM", 1), ("V", 1), ("MA", 1), ("WMT", 1), ("KO", 1),
    ("MCD", 1), ("NKE", 1), ("XOM", 1), ("PFE", 1), ("DIS", 1),
    ("BABA", 1), ("ORCL", 1), ("CRM", 1), ("UBER", 1), ("COIN", 1),
    ("MSTR", 1), ("PYPL", 1),
]
try:
    prev_futures = {row.get("s"): row for row in (out.get("futures") or []) if isinstance(row, dict) and row.get("s")}
    futures = []
    fetched = 0
    for sym, fa_name in FUTURES_ROWS:
        try:
            req = urllib.request.Request(
                f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?interval=1d&range=5d",
                headers=UA,
            )
            with urllib.request.urlopen(req, timeout=30) as resp:
                meta = json.loads(resp.read().decode("utf-8"))["chart"]["result"][0]["meta"]
            price = float(meta.get("regularMarketPrice") or 0)
            prev = float(meta.get("chartPreviousClose") or 0)
            if not price > 0:
                raise ValueError(f"no price for {sym}")
            change = round((price - prev) / prev * 100, 2) if prev > 0 else None
            futures.append({"s": sym, "n": fa_name, "p": round(price, 6), "c": change})
            fetched += 1
        except Exception as error:
            print(f"futures {sym} FAILED:", error)
    # Journal rows (j:1): fall back to the previous snapshot row when a request
    # is throttled, so a live quote never disappears from prices.json.
    for sym, _flag in JOURNAL_ROWS:
        row = None
        try:
            req = urllib.request.Request(
                f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?interval=1d&range=5d",
                headers=UA,
            )
            with urllib.request.urlopen(req, timeout=30) as resp:
                meta = json.loads(resp.read().decode("utf-8"))["chart"]["result"][0]["meta"]
            price = float(meta.get("regularMarketPrice") or 0)
            prev = float(meta.get("chartPreviousClose") or 0)
            if not price > 0:
                raise ValueError(f"no price for {sym}")
            change = round((price - prev) / prev * 100, 2) if prev > 0 else None
            row = {"s": sym, "n": sym, "p": round(price, 6), "c": change, "j": 1}
            fetched += 1
        except Exception as error:
            row = prev_futures.get(sym)
        if row:
            futures.append(row)
        else:
            print(f"journal quote {sym} FAILED:", error)
    if len(futures) >= 5:
        out["futures"] = futures
        out["futuresUpdatedAt"] = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        ok = True
        print("futures OK:", len(futures), "rows", fetched, "fresh — e.g.", futures[0]["n"], futures[0]["p"])
    else:
        print("futures SKIPPED: too few contracts", len(futures))
except Exception as error:
    print("futures FAILED:", error)

# 3) Weekly economic calendar (ForexFactory this-week JSON, filtered like the app).
try:
    events = fetch("https://nfs.faireconomy.media/ff_calendar_thisweek.json")
    items = [i for i in events if isinstance(i, dict) and isinstance(i.get("title"), str) and isinstance(i.get("country"), str) and isinstance(i.get("impact"), str) and isinstance(i.get("date"), str)]
    out["events"] = items
    ok = True
    print("events OK:", len(items), "items")
except Exception as error:
    print("events FAILED:", error)

if not out["quotes"]:
    print("NO QUOTES AT ALL - refusing to write a broken file")
    sys.exit(1)

out["updatedAt"] = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
out["sources"] = {"quotes": quotes_source, "rates": "open.er-api.com", "events": "nfs.faireconomy.media", "fiats": "lake.arzdigital.com", "coins": "lake.arzdigital.com", "news": "forexlive.com · investing.com · cnbc.com", "futures": "finance.yahoo.com"}
os.makedirs(os.path.dirname(DATA), exist_ok=True)
with open(DATA, "w", encoding="utf-8") as f:
    json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
print("written", DATA, os.path.getsize(DATA), "bytes")
sys.exit(0 if ok else 1)
