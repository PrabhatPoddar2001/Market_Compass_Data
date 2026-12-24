"""Market Wire: collects headlines from public RSS feeds and a few prices, and writes news.json.
Runs on GitHub for free, with Python's own library alone. A source that fails is skipped; earlier
headlines are kept for two days. Only the headline, its source and its link are stored."""
import email.utils, html, json, re, sys, time, urllib.parse, urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

UA = {"User-Agent": "Mozilla/5.0 (compatible; MarketWire/1.0; personal news reader)"}
NOW = time.time()
KEEP = 48 * 3600

# (address, source, region or None = work it out from the headline)
FEEDS = [
    ("https://www.business-standard.com/rss/markets-106.rss", "Business Standard", "India"),
    ("https://www.business-standard.com/rss/economy-102.rss", "Business Standard", "India"),
    ("https://www.business-standard.com/rss/companies-101.rss", "Business Standard", "India"),
    ("https://www.investing.com/rss/news_25.rss", "Investing.com", None),
    ("https://www.investing.com/rss/news_14.rss", "Investing.com", None),
    ("https://www.investing.com/rss/news_1062.rss", "Investing.com", None),
]
# key in the app: (Yahoo symbol, lowest and highest value that can be right)
PRICES = {"india": ("^NSEI", 8e3, 8e4), "sensex": ("^BSESN", 3e4, 3e5), "us": ("^GSPC", 2e3, 3e4),
          "europe": ("^STOXX", 200, 2e3), "japan": ("^N225", 1e4, 2e5), "china": ("000001.SS", 1e3, 2e4),
          "kt": ("^KS11", 1e3, 3e4), "inr": ("INR=X", 60, 140), "brent": ("BZ=F", 30, 250)}

WORDS = {
    "India": r"india|indian|sensex|nifty|rupee|\brbi\b|\bsebi\b|mumbai|delhi|adani|reliance industries|infosys|\btcs\b|hdfc|\bicici\b|tata ",
    "Asia": r"asia|china|chinese|beijing|hong kong|hang seng|japan|nikkei|\bboj\b|tokyo|korea|kospi|samsung|hynix|taiwan|tsmc|alibaba|tencent|toyota|sony|softbank|yuan|\byen\b",
    "Europe": r"europe|euro zone|eurozone|\becb\b|\beu\b|stoxx|germany|german|\bdax\b|france|french|cac 40|\buk\b|britain|british|ftse|bank of england|\bboe\b|italy|italian|spain|spanish|swiss|asml|novartis|volkswagen|airbus|siemens|unicredit",
    "US": r"\bu\.?s\.?\b|wall st|s&p 500|nasdaq|\bdow\b|\bfed\b|federal reserve|treasury|treasuries|american|congress|white house|nvidia|apple|microsoft|amazon|alphabet|google|\bmeta\b|tesla|micron|oracle|intel\b|openai|broadcom|jpmorgan|boeing|nike",
}
MONEY = r"stock|share|market|profit|revenue|earning|sales|quarter|forecast|guidance|outlook|bank|bond|yield|rate|inflation|econom|gdp|tariff|trade|export|import|deal|merger|acqui|stake|buyback|ipo|invest|fund|oil|gold|dollar|rupee|yuan|\byen\b|euro|fed\b|\becb\b|\brbi\b|chip|index|nifty|sensex|nasdaq|kospi|nikkei|jobs|spending|budget|debt|analyst|downgrade|upgrade|price target|beats|misses"


def get(url, tries=2):
    for n in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=20) as r:
                return r.read(3_000_000)
        except Exception:
            if n == tries - 1:
                raise
            time.sleep(2)


def clean(s):
    s = html.unescape(html.unescape(s or ""))
    return re.sub(r"\s+", " ", re.sub(r"<[^>]*>", " ", s)).strip()


def when(s):
    s = (s or "").strip()
    try:
        return email.utils.parsedate_to_datetime(s).timestamp()
    except Exception:
        pass
    try:  # Investing.com: "2026-12-19 16:54:21", in UTC
        return datetime.strptime(s, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
    except Exception:
        return None


def region(title):
    t = title.lower()
    for r in ("India", "Asia", "Europe", "US"):
        if re.search(WORDS[r], t):
            return r


def read(raw, source, fixed):
    out = []
    for it in ET.fromstring(raw).iter("item"):
        h, u, t = clean(it.findtext("title")), (it.findtext("link") or "").strip(), when(it.findtext("pubDate"))
        if not h or not u.startswith("https://") or not t or t > NOW + 900 or NOW - t > KEEP:
            continue
        r = fixed or region(h)
        if not r or (not fixed and not re.search(MONEY, h.lower())):
            continue
        a = clean(it.findtext("author"))
        out.append({"r": r, "h": h[:180], "s": f"Reuters via {source}" if a == "Reuters" else source, "u": u,
                    "t": datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")})
    return out


def nse():
    """NSE's own Nifty closes and holidays, from the daily job's data.json in this repository."""
    try:
        h = json.load(open("data.json", encoding="utf-8"))["india"]["history"]
        return dict(zip(h["dates"], h["close"]["Nifty 50"])), set(h.get("holidays", []))
    except Exception as e:
        print("no NSE closes:", e)
        return {}, set()


def before(day, holidays):
    d = datetime.strptime(day, "%Y-%m-%d") - timedelta(days=1)
    while d.weekday() > 4 or d.strftime("%Y-%m-%d") in holidays:
        d -= timedelta(days=1)
    return d.strftime("%Y-%m-%d")


def price(symbol, low, high, closes, holidays):
    """The latest price, and its move from the close of the session before. Yahoo's "previous close" can be
    days old, so the move comes from daily closes, and is left out when the session before is missing."""
    u = "https://query1.finance.yahoo.com/v8/finance/chart/" + urllib.parse.quote(symbol) + "?range=10d&interval=1d"
    r = json.loads(get(u))["chart"]["result"][0]
    m = r["meta"]
    v, t, off = m["regularMarketPrice"], m["regularMarketTime"], m.get("gmtoffset", 0)
    if not low < v < high:
        raise ValueError(f"odd price {v}")
    date = lambda x: datetime.fromtimestamp(x + off, timezone.utc).strftime("%Y-%m-%d")
    bars = {date(x): c for x, c in zip(r.get("timestamp", []), r["indicators"]["quote"][0]["close"]) if c}
    want = before(date(t), holidays)
    p = closes.get(want) or bars.get(want)
    out = {"v": round(v, 2), "t": datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    if p and abs(v / p - 1) < 0.25:
        out.update(p=round((v / p - 1) * 100, 2), from_close=round(p, 2), from_date=want)
    else:
        print("no close for", symbol, want, "- have", list(bars)[-4:])
    return out


def main(path, earlier=None):
    old = {}
    if earlier:
        try:
            old = json.loads(get(earlier, 1))
        except Exception as e:
            print("no earlier file:", e)
    items, fine = [], 0
    for u, s, r in FEEDS:
        try:
            got = read(get(u), s, r)
            fine += 1
            items += got
            print(f"{len(got):3} from {u}")
        except Exception as e:
            print("skipped", u, "-", type(e).__name__, e)
    cut = datetime.fromtimestamp(NOW - KEEP, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    items += [i for i in old.get("items", []) if isinstance(i, dict) and i.get("t", "") > cut]
    seen, out = set(), []
    for i in sorted(items, key=lambda i: i["t"], reverse=True):
        k = re.sub(r"\W+", "", i["h"].lower())[:60]
        if k not in seen and sum(o["r"] == i["r"] for o in out) < 60:
            seen.add(k)
            out.append(i)
    px = dict(old.get("px", {}))
    closes, holidays = nse()
    for k, a in PRICES.items():
        try:
            px[k] = price(*a, closes if k == "india" else {}, holidays if k in ("india", "sensex", "inr") else set())
        except Exception as e:
            print("no price", k, "-", type(e).__name__, e)
    stamp = datetime.fromtimestamp(NOW, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    json.dump({"at": stamp if fine else old.get("at", ""), "items": out, "px": px}, open(path, "w", encoding="utf-8"), ensure_ascii=False)
    print("PRICES", json.dumps(px))   # the scheduled story update reads the prices from this line of the log
    print(f"{fine} of {len(FEEDS)} feeds, {len(out)} headlines, {len(px)} prices")


if __name__ == "__main__":
    main(*sys.argv[1:3])
