"""Pre-publish checker for the Market Compass page. Standard library only.

    python dashboard/check.py [page.html] [--data data.json] [--json]

Reads the page's own data objects and visible text and compares them with data.json.
  ERROR  the page contradicts the data file or itself: do not publish until fixed
  WARN   may be right, but needs a look (old wording, a value the file cannot confirm)
Exit code: 0 no errors, 1 errors, 2 the page or data file could not be read.

It proves the page agrees with the file, not that the file or the news commentary is right.
A page is judged as of its own LAST session, so a newer data file does not make it wrong;
checks that need the file of the same session are then listed as skipped.
"""
import argparse
import html
import json
import re
import sys
from datetime import date, timedelta

MON = {m: i + 1 for i, m in enumerate("Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split())}
DATE = r"(\d{1,2}) (Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*(?: (20\d\d))?"
WORDNUM = {w: i for i, w in enumerate("zero one two three four five six seven eight nine ten".split())}
TOL, FX_TOL = 0.0005, 0.003       # Yahoo revises currency closes slightly after the day

# name in the text or strip -> key of the close history built in Truth
ALIASES = {"Nifty 50": "nifty 50", "Nifty": "nifty 50", "India VIX": "india vix", "S&P 500": "S&P 500",
           "Sensex": "Sensex", "Nikkei 225": "Nikkei 225", "Nikkei": "Nikkei 225", "KOSPI": "KOSPI",
           "TAIEX": "TAIEX", "Shanghai Composite": "Shanghai Composite", "Shanghai Comp.": "Shanghai Composite",
           "Shanghai": "Shanghai Composite", "DAX": "DAX", "USD/INR": "USD/INR", "Brent": "Brent",
           "WTI": "WTI", "COMEX gold": "Gold"}
REL = {"US": "S&P 500", "India": "Sensex", "Japan": "Nikkei 225", "Taiwan": "TAIEX", "South Korea": "KOSPI",
       "Germany": "DAX", "China": "Shanghai Composite"}


# ---------------------------------------------------------------- reading the page
TOKEN = re.compile(r"""\s+|//[^\n]*|/\*.*?\*/|(?P<s>"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')"""
                   r"""|(?P<n>-?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)|(?P<w>[A-Za-z_$][\w$]*)|(?P<p>[\[\]{}:,])""", re.S)


def js_literal(src, pos):
    """The JavaScript array or object literal starting at pos, as Python data. Code is never run."""
    return scan_literal(src, pos)[0]


def literal_end(src, pos):
    return scan_literal(src, pos)[1]


def scan_literal(src, pos):
    out, depth = [], 0
    while True:
        m = TOKEN.match(src, pos)
        if not m:
            raise ValueError(f"unreadable near {src[pos:pos + 30]!r}")
        pos = m.end()
        if m["s"]:
            body = m["s"][1:-1].replace("\\'", "'")
            if m["s"][0] == "'":
                body = re.sub(r'(?<!\\)"', '\\"', body)
            out.append('"' + body + '"')
        elif m["n"]:
            out.append(repr(float(m["n"])) if "." in m["n"] else m["n"])
        elif m["w"]:
            out.append({"true": "true", "false": "false", "null": "null", "undefined": "null"}
                       .get(m["w"], '"' + m["w"] + '"'))
        elif m["p"]:
            if m["p"] in "]}" and out[-1] == ",":
                out.pop()
            out.append(m["p"])
            depth += (m["p"] in "[{") - (m["p"] in "]}")
            if depth == 0:
                return json.loads("".join(out), strict=False), pos


def text_of(fragment):
    s = re.sub(r"<(script|style)\b.*?</\1>", "", fragment, flags=re.S)
    s = re.sub(r"</(p|div|h\d|li|td|th|tr|summary|dd|dt)>", "\n", s)
    s = html.unescape(re.sub(r"<[^>]+>", "", s)).replace("\u2212", "-").replace("\u00a0", " ")
    return re.sub(r"[ \t]+", " ", s)


def nice(iso):
    d = date.fromisoformat(iso)
    return f"{d.day} {list(MON)[d.month - 1]}"


class Page:
    def __init__(self, src):
        self.src = src
        m = re.search(r"\bvar LAST\s*=\s*'(\d{4}-\d\d-\d\d)'", src)
        if not m:
            raise ValueError("the page has no LAST session date")
        self.last = m[1]
        self.missing = []
        self.body = re.sub(r"<(script|style)\b.*?</\1>", lambda k: " " * len(k[0]), src, flags=re.S)
        cut = self.body.find('id="sources"', self.body.find('id="equities"'))
        self.main = self.body[:cut] if cut > 0 else self.body     # without the run log and citations
        self.fresh = []                                          # (position, is_on, text)
        for m in re.finditer(r'<p class="fresh"[^>]*>(.*?)</p>', self.main, re.S):
            self.fresh.append((m.start(), 'class="on"' in m[1], text_of(m[1]).strip()))

    def obj(self, name):
        m = re.search(r"(?:\bvar\s|[,;{}]|^)\s*" + name + r"\s*=\s*(?=[\[{])", self.src, re.M)
        try:
            return js_literal(self.src, m.end())
        except (AttributeError, ValueError, KeyError) as e:
            self.missing.append(f"{name} ({'not found' if m is None else e})")
            return None

    def day(self, text, which=-1):
        """The date written in text, as ISO, in the year that puts it nearest the page's session."""
        found = re.findall(DATE, text)
        return self.iso(*found[which]) if found else None

    def iso(self, d, mon, y=""):
        ref = date.fromisoformat(self.last)
        opts = []
        for yr in ([int(y)] if y else [ref.year - 1, ref.year, ref.year + 1]):
            try:
                opts.append(date(yr, MON[mon], int(d)))
            except ValueError:
                pass
        return min(opts, key=lambda x: abs(x - ref)).isoformat() if opts else None

    def fresh_for(self, elem_id):
        """The freshness line that governs an element: the nearest one above it."""
        pos = self.main.find(f'id="{elem_id}"')
        before = [f for f in self.fresh if f[0] < pos]
        return before[-1] if pos >= 0 and before else None

    def fresh_day(self, line):
        days = [self.iso(*d) for d in re.findall(DATE, re.split(r"next:", line)[0])]
        days = [d for d in days if d]
        return max(days) if days else None


# ---------------------------------------------------------------- what the data file says
def nse(name):
    n = re.sub(r"^nifty (?!50$)|\s+index$", "", name.lower())
    return n


class Truth:
    def __init__(self, d):
        self.d, self.h = d, {}
        rel = d.get("relative_daily") or {}
        for k, name in REL.items():
            self.add(name, rel.get("d", []), (rel.get("idx") or {}).get(k, []))
        sp = (d.get("spinr_history") or {}).get("rows", [])
        carried = {(c["date"], c["item"]) for c in (d.get("spinr_history") or {}).get("carried", [])}
        self.spinr = {r[0]: r[1:] for r in sp}
        cur = (d.get("fx") or {}).get("USD/INR")
        for day, item in carried:                    # a carried rupee value gives way to a newer fx close
            if item == "usdinr" and day in self.spinr and cur and cur["date"] <= day:
                self.spinr[day] = self.spinr[day][:2] + [cur["close"]]
        for name, v in (d.get("global_indices") or {}).items():
            self.h.setdefault(name, {})[v["date"]] = v["close"]
        for group in ("fx", "commodities"):
            for name, v in (d.get(group) or {}).items():
                h = self.h.setdefault(name, {})
                h[v["date"]] = v["close"]
                h.setdefault("prev", {})[v["date"]] = v.get("prev_close")
        ind = d["india"]
        self.session = ind["session"]
        hist = ind["history"]
        self.sessions = hist["dates"]
        self.pe = {nse(k): dict(zip(hist["dates"], v)) for k, v in hist["pe"].items()}
        for name, v in hist["close"].items():
            self.add(nse(name), hist["dates"], v)
        for name, v in ind["indices"].items():
            self.h.setdefault(nse(name), {})[self.session] = v["close"]
            self.h[nse(name)].setdefault("prev", {})[self.session] = v["close"] - v["pts_chg"] \
                if v.get("pts_chg") is not None else None

    def add(self, name, dates, values):
        h, prev = self.h.setdefault(name, {}), None
        for dt, v in zip(dates, values):
            if v is not None and v != prev:      # an identical close is a holiday or a carried value
                h[dt] = v
            prev = v

    def closes(self, name):
        return {k: v for k, v in self.h.get(name, {}).items() if k != "prev" and v is not None}

    def best(self, name, upto):
        days = [k for k in self.closes(name) if k <= upto]
        return max(days) if days else None

    def level(self, name, page_day):
        """ERROR when the file is a sound reference; WARN for a late value or an unsettled commodity price."""
        v = self.d["global_indices"].get(name) or self.d["fx"].get(name) or {}
        if v.get("stale") and v["date"] < page_day:
            return "WARN"
        return "WARN" if "last trade" in (self.d["commodities"].get(name) or {}).get("basis", "") else "ERROR"

    def move(self, name, day):
        c = self.closes(name)
        prev = (self.h[name].get("prev") or {}).get(day)
        if prev is None:
            older = [k for k in c if k < day]
            prev = c[max(older)] if older else None
        return (c[day] / prev - 1) * 100 if prev and day in c else None


def load_data(path, closes_path=None):
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if closes_path:
        with open(closes_path, encoding="utf-8") as f:
            apply_closes(data, json.load(f))
    return data


def apply_closes(d, closes):
    """Put closes taken from dated reports into the data, only where the file's own value is behind the last
    session or, for a commodity, was not a settlement price (which can also mix two contract months)."""
    country = {v: k for k, v in REL.items()}
    for name, c in closes.items():
        group = next((g for g in ("global_indices", "commodities") if name in d[g]), "fx")
        v = d[group].get(name)
        if v is None:
            raise ValueError(f"closes: {name} is not in the data file")
        if not re.match(r"https://[^/\s]+/\S+", c.get("source", "")):
            raise ValueError(f"closes: {name} has no source link")
        date.fromisoformat(c["date"])
        unsettled = "last trade" in v.get("basis", "")
        if group == "commodities" and not unsettled:
            raise ValueError(f"closes: {name} is a settlement price in the file, so that value stands")
        if unsettled and not c.get("prev_close"):
            raise ValueError(f"closes: {name} needs prev_close for the same contract month")
        if c["date"] < v["date"] or (c["date"] == v["date"] and not unsettled):
            raise ValueError(f"closes: {name} {c['date']} is not newer than the file's {v['date']}")
        if c["date"] > max(d["india"]["session"], d["us_session"]["date"]):
            raise ValueError(f"closes: {name} {c['date']} is later than the last session")
        old, new = v["close"], float(c["close"])
        if abs(new / old - 1) > 0.08:
            raise ValueError(f"closes: {name} {new:,.2f} is more than 8% from the file's {old:,.2f}")
        if c.get("prev_close") and abs(c["prev_close"] / old - 1) > 0.08:
            raise ValueError(f"closes: {name} previous close {c['prev_close']:,.2f} does not fit the file")
        v.update(close=new, date=c["date"], prev_close=c.get("prev_close") or old, source=c["source"])
        v["pct_chg"] = round((new / v["prev_close"] - 1) * 100, 2)
        v.pop("stale", None)
        if unsettled:
            v["basis"] = "official settlement, from a dated report"
        if name in country:
            y = d.get("ytd", {}).get(name)
            if y:
                fx_part = (1 + y["ytd_usd_pct"] / 100) / (1 + y["ytd_local_pct"] / 100)
                local = new / y["start_close"]
                y.update(close=new, date=c["date"], ytd_local_pct=round((local - 1) * 100, 2),
                         ytd_usd_pct=round((local * fx_part - 1) * 100, 2))
            land = "United States" if country[name] == "US" else country[name]
            cap = d.get("market_caps", {}).get(land)
            if cap:
                for part in cap["parts"]:
                    if part.get("index") == v["ticker"]:
                        cap["usd_tn"] = round(cap["usd_tn"] + part["usd_tn"] * (new / part["index_now"] - 1), 2)
                        part.update(usd_tn=round(part["usd_tn"] * new / part["index_now"], 3), index_now=new,
                                    index_date=c["date"])
                        cap["as_of"] = c["date"]
                share = d.get("india_world_share")
                if land == "India" and share:
                    share.update(india_usd_tn=cap["usd_tn"], pct=round(cap["usd_tn"] / share["world_usd_tn"] * 100, 2))
            r = d.get("relative_daily") or {"d": []}
            for i, x in enumerate(r["d"]):
                if x >= c["date"]:
                    r["idx"][country[name]][i] = new
        if name in ("Sensex", "USD/INR"):
            for row in (d.get("spinr_history") or {}).get("rows", []):
                if row[0] >= c["date"]:
                    row[2 if name == "Sensex" else 3] = new


# ---------------------------------------------------------------- the checks
class Checker:
    def __init__(self, page_src, data):
        self.p, self.t, self.d = Page(page_src), Truth(data), data
        self.found, self.count, self.skipped = [], 0, []
        # the file holds the same India session as the page
        self.same = self.t.session == self.india_day()

    def india_day(self):
        days = [s for s in self.t.sessions + [self.t.session] if s <= self.p.last]
        return max(days) if days else self.p.last

    def say(self, level, where, msg):
        if (level, where, msg) not in self.found:
            self.found.append((level, where, msg))

    def expect(self, ok, level, where, msg):
        self.count += 1
        if not ok:
            self.say(level, where, msg)
        return ok

    def near(self, a, b, tol=TOL, dp=2):
        return a is not None and b is not None and abs(a - b) <= max(abs(b) * tol, 0.51 * 10 ** -dp)

    def value(self, where, label, name, shown, day, dp=2, behind=True):
        """A close shown on the page with a date, against the file's close for that date."""
        c, tol = self.t.closes(name), FX_TOL if "/" in name else TOL
        if not c or shown is None:
            return self.expect(False, "WARN", where, f"{label}: nothing in the data file to check it against")
        best = self.t.best(name, self.p.last)
        if day in c:
            if self.near(shown, c[day], tol, dp):
                self.expect(True, "", "", "")
            else:
                other = [k for k in sorted(c, reverse=True)[:15] if self.near(shown, c[k], TOL, dp)]
                hint = f"; {shown:,.{dp}f} is the {nice(other[0])} close" if other else ""
                if self.t.level(name, self.p.last) == "WARN":
                    hint += " (an unsettled price: confirm with a closing report)"
                self.expect(False, self.t.level(name, self.p.last), where, f"{label}: page shows {shown:,.{dp}f} for {nice(day)}, "
                                                   f"file says {c[day]:,.{dp}f}{hint}")
        else:
            self.expect(False, "WARN", where, f"{label}: the file has no close for {nice(day)}, so "
                                              f"{shown:,.{dp}f} needs another source")
        if behind and best and day < best:
            self.expect(False, "ERROR", where, f"{label}: page stops at {nice(day)}, but the file has "
                                               f"{nice(best)} ({c[best]:,.{dp}f})")

    def run(self):
        for step in (self.structure, self.dates, self.strip, self.tiles, self.india, self.world, self.ai,
                     self.macro, self.series, self.flows, self.wording, self.prose, self.health):
            step()
        for m in self.p.missing:
            self.say("ERROR", "Page data", f"could not read {m}, so its checks did not run")
        return self

    # -- page rules
    def structure(self):
        s = self.p.src
        self.expect("@font-face" not in s, "ERROR", "Page rules", "embedded font (@font-face) blocks public sharing")
        self.expect(not re.search(r"""(?:src|href)=["']data:|url\(["']?data:""", s), "ERROR", "Page rules",
                    "embedded file (data: address) blocks public sharing")
        n = len(re.findall(r"<details\b[^>]*\sopen\b", self.p.body))
        self.expect(n == 0, "ERROR", "Page rules", f"{n} dropdown(s) start open")

    def dates(self):
        p = self.p
        us = (self.d.get("us_session") or {}).get("date", "")
        newest = max(self.t.session, us)
        self.expect(p.last >= newest, "WARN", "Dates",
                    f"the data file has a newer session ({nice(newest)}) than the page ({nice(p.last)})")
        for m in re.finditer(r'<span class="asof">(.*?)</span>', p.main):
            t = text_of(m[1])
            if p.day(t):
                want = self.india_day() if "NSE" in t else p.last
                self.expect(p.day(t) == want, "ERROR", "Dates", f"section header says \"{t}\", expected {nice(want)}")
        names = "Mon Tue Wed Thu Fri Sat Sun".split()
        text = text_of(p.main)
        for m in re.finditer(r"\b(Mon|Tue|Wed|Thu|Fri|Sat|Sun)(?:day|sday|nesday|rsday|urday)?,? " + DATE, text):
            iso = p.iso(m[2], m[3], m[4] or "")
            if iso:
                right = names[date.fromisoformat(iso).weekday()]
                self.expect(right == m[1], "ERROR", "Dates", f"\"{m[0]}\" is wrong: that date is a {right}")

    # -- figures
    def strip(self):
        block = self.p.main[self.p.main.find('class="strip"'):]
        cells = re.findall(r'<div class="k">(.*?)</div><div class="v">(.*?)</div><div class="s">(.*?)</div>', block)[:8]
        self.expect(len(cells) == 8, "ERROR", "Top strip", f"expected 8 key numbers, found {len(cells)}")
        for k, v, s in cells:
            k, v, s = text_of(k).strip(), text_of(v), text_of(s)
            num = float(re.sub(r"[^\d.]", "", v) or 0)
            day = self.p.day(s)
            if not day:
                self.say("ERROR", "Top strip", f"{k}: no date")
                continue
            if k == "US 10Y":
                self.yield_value("Top strip", "US 10Y", "10Y", num, day)
                continue
            if k not in ALIASES:
                continue                    # MCX gold is not in the data file
            self.value("Top strip", k, ALIASES[k], num, day)
            if "last trade" in (self.d["commodities"].get(ALIASES[k]) or {}).get("basis", ""):
                self.say("WARN", "Top strip", f"{k}: the file's price is a last trade, not a settlement, and its move may "
                                              "mix two contract months. Confirm both with a closing report (closes.json)")
            shown, real = re.search(r"([+-]\d+\.\d+)%", s), self.t.move(ALIASES[k], day)
            if real is not None and (shown or "unch" in s):
                pct = float(shown[1]) if shown else 0.0
                self.expect(abs(pct - real) <= (0.2 if "/" in k else 0.06), self.t.level(ALIASES[k], self.p.last), "Top strip",
                            f"{k}: page shows {pct:+.2f}% for {nice(day)}, file says {real:+.2f}%")

    def yield_value(self, where, label, tenor, shown, day):
        y = self.d["treasury_yields"]
        rows = {r["date"]: r[tenor] for r in (y["previous"], y["latest"]) if r.get(tenor) is not None}
        if day in rows:
            self.expect(abs(rows[day] - shown) < 0.006, "ERROR", where,
                        f"{label}: page shows {shown:.2f}% for {nice(day)}, file says {rows[day]:.2f}%")
        best = max([r for r in rows if r <= self.p.last], default=None)
        if best and day < best:
            self.expect(False, "ERROR", where, f"{label}: page stops at {nice(day)}, file has {nice(best)}")

    def tiles(self):
        for r in self.p.obj("FX") or []:
            mult = 100 if r[0] == "JPY/INR" else 1
            day, c = self.p.day(text_of(r[2])), self.t.closes(r[0])
            if day in c:
                self.expect(self.near(r[1], c[day] * mult, FX_TOL), "ERROR", "Rupee tiles",
                            f"{r[0]}: page shows {r[1]} for {nice(day)}, file says {c[day] * mult:.2f}")
            self.expect(r[3][0] <= r[1] <= r[3][1], "WARN", "Rupee tiles", f"{r[0]}: {r[1]} is outside its 52-week range")
        yl, ys = self.p.obj("YL"), self.p.obj("YS")
        if yl and ys:
            for s, tenor in zip(ys, ("3M", "5Y", "10Y", "30Y")):
                self.expect(len(s[2]) == len(yl), "ERROR", "Treasury yields",
                            f"{s[0]} has {len(s[2])} points for {len(yl)} dates")
                if self.p.day(yl[-1]):
                    self.yield_value("Treasury yields", s[0], tenor, s[2][-1], self.p.day(yl[-1]))

    def india(self):
        day = self.india_day()
        for r in self.p.obj("IDX") or []:
            self.value("Index tiles", r[0], nse(r[0]), r[1], day)
            real = self.t.move(nse(r[0]), day)
            if r[3] is not None and real is not None:
                self.expect(abs(r[3] - real) < 0.02, "ERROR", "Index tiles",
                            f"{r[0]}: page shows {r[3]:+.2f}%, file says {real:+.2f}%")
        vix, pe = self.p.obj("VIX"), self.p.obj("PE")
        hold, win = self.p.obj("HOLD"), self.p.obj("HOLDWIN")
        if vix:
            vday = self.p.day(vix["curD"])
            if vday in self.t.closes("india vix"):
                self.value("India VIX", "India VIX", "india vix", vix["cur"], vday)
        for r in pe or []:
            have = self.t.pe.get(nse(r[0]), {}).get(day)
            self.expect(have is None or abs(r[1] - have) < 0.011, "ERROR", "Valuations",
                        f"{r[0]}: page P/E {r[1]}, file says {have}")
        if win:
            self.expect(self.p.day(win["end"]) == day, "ERROR", "Holdings",
                        f"window ends {win['end']}, expected {nice(day)}")
        if not self.same:
            self.skipped.append("P/E medians, VIX range, holdings and 52-week ranges")
            return
        ind = self.d["india"]
        val = {nse(k): v for k, v in ind.get("valuation", {}).items()}
        for r in pe or []:
            v = val.get(nse(r[0]), {})
            for i, yrs in ((2, "1y"), (3, "5y"), (4, "10y")):
                if v.get(f"pe_{yrs}_complete") and r[i] is not None:
                    self.expect(abs(r[i] - v[f"pe_{yrs}_median"]) < 0.011, "ERROR", "Valuations",
                                f"{r[0]}: page {yrs} median {r[i]}, file says {v[f'pe_{yrs}_median']}")
        stats = self.d.get("india_vix_52w") or {}
        for k, f in (("min", "min"), ("q1", "q1"), ("med", "median"), ("q3", "q3"), ("max", "max")):
            if vix and stats.get(f) is not None:
                self.expect(abs(vix[k] - stats[f]) < 0.011, "ERROR", "India VIX",
                            f"52-week {f}: page {vix[k]}, file says {stats[f]}")
        for r in hold or []:
            v = ind["holdings"].get(r[1])
            if not v:
                self.say("WARN", "Holdings", f"{r[0]}: not in the data file")
                continue
            for shown, key, what in ((r[2], "close", "close"), (r[3], "ret_3m_pct", "3-month return"),
                                     (r[4], "ret_6m_pct", "6-month return")):
                self.expect(self.near(shown, v[key]), "ERROR", "Holdings",
                            f"{r[0]} {what}: page {shown}, file says {v[key]}")
        hl = {nse(k): v for k, v in (ind.get("year_high_low") or {}).items()}
        for r in self.p.obj("IDX") or []:
            v = hl.get(nse(r[0]))
            if v and r[4] and r[5]:
                self.expect(self.near(r[4], v["yearLow"]) and self.near(r[5], v["yearHigh"]), "ERROR", "Index tiles",
                            f"{r[0]} 52-week range: page {r[4]}-{r[5]}, file says {v['yearLow']}-{v['yearHigh']}")

    def world(self):
        p = self.p
        fl, mc, ish = p.obj("FL"), p.obj("MC"), p.obj("ISH")
        behind = []
        for r in fl or []:
            m = re.search(r"^(.*?) ([\d,.]+) → ([\d,.]+) \((.*?)\)", r[3])
            if not m or m[1] not in ALIASES:
                self.say("WARN", "Year to date", f"{r[0]}: could not read \"{r[3]}\"")
                continue
            a, b, day = float(m[2].replace(",", "")), float(m[3].replace(",", "")), p.day(m[4])
            self.value("Year to date", m[1], ALIASES[m[1]], b, day, behind=False)
            best = self.t.best(ALIASES[m[1]], p.last)
            if best and day < best:
                behind.append(f"{r[0]} {nice(day)} (file has {nice(best)})")
            self.expect(abs((b / a - 1) * 100 - r[1]) < 0.02, "ERROR", "Year to date",
                        f"{r[0]}: {a:,.2f} to {b:,.2f} is {(b / a - 1) * 100:+.2f}%, page says {r[1]:+.2f}%")
        self.expect(not behind, "ERROR", "Year to date", "older closes used: " + ", ".join(behind))
        if fl:
            line = self.near_text("c-flow", r"YTD in dollars:.*")
            for r in fl:
                m = re.search(re.escape(r[0]) + r" ([+-]\d+\.\d)%", line)
                if m:
                    self.expect(abs(float(m[1]) - r[2]) < 0.06, "ERROR", "Year to date",
                                f"summary says {r[0]} {m[1]}%, its table says {r[2]:+.2f}%")
        for name, rows, elem in (("Year to date", fl, "c-flow"), ("Market size", mc, "c-mcap")):
            f = p.fresh_for(elem)
            head = p.fresh_day(f[2]) if f else None
            old = [r[0] for r in rows or [] if head and p.day(r[3]) and p.day(r[3]) < head
                   and f"{r[0]} {nice(p.day(r[3]))}" not in f[2]]
            self.expect(not old, "ERROR", name, f"heading says {nice(head) if head else '?'} closes, but "
                                                f"{len(old)} of {len(rows or [])} rows are older: {', '.join(old)}")
        file_mc = self.d.get("market_caps") or {}
        late = 0
        for r in mc or []:
            v = file_mc.get(r[0])
            if v and v["as_of"] <= p.last:
                self.expect(abs(v["usd_tn"] - r[1]) < 0.02, "ERROR", "Market size",
                            f"{r[0]}: page ${r[1]}T, file says ${v['usd_tn']}T ({nice(v['as_of'])})")
            else:
                late += 1
        if late:
            self.skipped.append(f"market size for {late} countries whose file value is newer than the page")
        if ish:
            m = re.search(r"\$([\d.]+)T of \$([\d.]+)T", ish[-1][2])
            if m:
                self.expect(abs(float(m[1]) / float(m[2]) * 100 - ish[-1][1]) < 0.02, "ERROR", "India's world share",
                            f"${m[1]}T of ${m[2]}T is not {ish[-1][1]}%")
                ind = next((r[1] for r in mc or [] if r[0] == "India"), None)
                self.expect(ind is None or abs(ind - float(m[1])) < 0.02, "ERROR", "India's world share",
                            f"India's market is ${m[1]}T here but ${ind}T in the market-size chart")
            f = p.fresh_for("ishare")
            a, b = p.day(ish[-1][0]), p.fresh_day(f[2]) if f else None
            self.expect(not (a and b) or a == b, "ERROR", "India's world share",
                        f"heading says {nice(b or p.last)}, tile says {nice(a or p.last)}")

    def near_text(self, elem_id, pattern):
        """Text matching pattern in the block just above an element."""
        pos = self.p.main.find(f'id="{elem_id}"')
        start = self.p.main.rfind("<h3", 0, pos)
        m = re.search(pattern, text_of(self.p.main[start:pos])) if pos > 0 else None
        return m[0] if m else ""

    def ai(self):
        rows, caps = self.p.obj("AI"), self.d.get("ai_market_caps") or {}
        if not rows:
            return
        head, exp = sum(r[2] for r in rows) / 1000, sum(r[2] * r[4] for r in rows) / 1000
        m = re.search(r"\$([\d.]+)T of \$([\d.]+)T", self.near_text("c-ai-seg", r"About.*") or
                      text_of(self.p.main[max(0, self.p.main.find('id="c-ai-seg"') - 2500):self.p.main.find('id="c-ai-seg"')]))
        if m:
            self.expect(abs(float(m[1]) - exp) < 0.011 and abs(float(m[2]) - head) < 0.011, "ERROR", "AI complex",
                        f"summary says ${m[1]}T of ${m[2]}T, the chart's own figures add up to ${exp:.2f}T of ${head:.2f}T")
        else:
            self.say("WARN", "AI complex", "could not find the \"$X of $Y\" summary")
        for r in rows:
            self.expect(r[5] <= r[4] <= r[6], "ERROR", "AI complex", f"{r[1]}: central share is outside its low-high range")
        f = self.p.fresh_for("c-ai-seg")
        day = self.p.fresh_day(f[2]) if f else None
        file_day = max((v["date"] for v in caps.values() if v["date"] <= self.p.last), default=None)
        if day and file_day and day < file_day:
            self.expect(False, "ERROR", "AI complex", f"section stops at {nice(day)}, but the file has {nice(file_day)}")
            return
        bad = [f"{r[1]} {r[2]} vs {caps[r[1]]['market_cap_usd_bn']}" for r in rows if r[1] in caps
               and caps[r[1]]["date"] <= self.p.last and not self.near(r[2], caps[r[1]]["market_cap_usd_bn"], 0.003, 1)]
        self.expect(not bad, "ERROR", "AI complex", f"{len(bad)} market caps differ from the file ($B): {'; '.join(bad[:4])}")

    def macro(self):
        cpi, rows = self.d.get("cpi") or {}, self.p.obj("INF") or []
        for r in rows:
            m = re.match(r"(\w{3}) (\d{4})", r[2])
            want = (cpi.get("calendar", {}).get(r[0]) or {}).get("expected_latest_month")
            if m and want:
                have = f"{m[2]}-{MON[m[1]]:02d}"
                self.expect(have >= want, "WARN", "Inflation", f"{r[0]}: page has {have}, {want} should be out")
            us = cpi.get("us") or {}
            if r[0] == "United States" and us.get("month") and m and f"{m[2]}-{MON[m[1]]:02d}" == us["month"]:
                self.expect(abs(r[1] - us["headline_yoy"]) < 0.051, "ERROR", "Inflation",
                            f"US headline: page {r[1]}%, file says {us['headline_yoy']}%")
        line = self.near_text("infl", r"\w+: India .*")
        for r in rows:
            name = "US" if r[0] == "United States" else r[0]
            m = re.search(r"\b" + name + r" (-?\d+\.\d+)%", line)
            if m:
                self.expect(float(m[1]) == r[1], "ERROR", "Inflation", f"summary says {name} {m[1]}%, its tile says {r[1]}%")

    # -- histories behind the charts
    def series(self):
        t = self.t
        nsh = {"n50": "nifty 50", "bank": "bank"}
        for name, label in (("SPH", "12-month return chart"), ("RELW", "Six-country chart"), ("NSH", "Holdings history"),
                            ("SECD", "Sector history"), ("IDXH", "Index history"), ("PED", "P/E history"),
                            ("AIT", "AI trend"), ("HA", "Hard assets"), ("FLW", "FII/DII history"),
                            ("RESW", "FX reserves history")):
            o = self.p.obj(name)
            if not o:
                continue
            d = o["d"]
            cols = {}
            for k, v in o.items():
                if k in ("d", "dia", "approx", "note"):
                    continue
                cols.update({k: v} if isinstance(v, list) else v if isinstance(v, dict) else {})
            self.expect(all(a < b for a, b in zip(d, d[1:])), "ERROR", label, "dates are repeated or out of order")
            for k, v in cols.items():
                self.expect(len(v) == len(d), "ERROR", label, f"{k} has {len(v)} values for {len(d)} dates")
            if name in ("NSH", "SECD", "IDXH", "PED", "FLW"):
                want = self.india_day()
                if name == "FLW":                         # NSE's flow figures can come out after its closes
                    got = [v["date"] for v in (self.d["india"].get("fii_dii") or {}).values() if isinstance(v, dict)]
                    want = max([x for x in got if x <= want], default=d[-1])
                self.expect(d[-1] >= want, "ERROR", label, f"stops at {nice(d[-1])}, but the file has {nice(want)}")
                gaps = [x for x in t.sessions[-15:] if d[0] < x < d[-1] and x not in set(d)]
                self.expect(not gaps, "WARN", label, f"{len(gaps)} NSE session(s) missing, latest {gaps[-1] if gaps else ''}")
            bad = []
            if name == "SPH":
                for i, x in enumerate(d):
                    row = t.spinr.get(x)
                    for key, item, j in (("sp", "S&P 500", 0), ("sx", "Sensex", 1), ("fx", "USD/INR", 2)):
                        if row and row[j] and not self.near(o[key][i], row[j], FX_TOL if key == "fx" else TOL):
                            bad.append((x, f"{item} {nice(x)}: page {o[key][i]:,.2f}, file {row[j]:,.2f}"))
                self.count += len(d) * 3
            elif name in ("NSH", "SECD", "IDXH"):
                for k, v in cols.items():
                    c = t.closes(nsh.get(k, nse(k)))
                    for x, y in zip(d, v):
                        if y is not None and x in c:
                            self.count += 1
                            if not self.near(y, c[x]):
                                bad.append((x, f"{k} {nice(x)}: page {y:,.2f}, file {c[x]:,.2f}"))
            elif name == "PED":
                for k, v in cols.items():
                    c, e = t.closes(nse(k)), t.pe.get(nse(k), {})
                    for x, y in zip(d, v):
                        for shown, real, what in ((y[0], e.get(x), "P/E"), (y[1], c.get(x), "close")) if y else ():
                            if shown and real:
                                self.count += 1
                                if not self.near(shown, real):
                                    bad.append((x, f"{k} {what} {nice(x)}: page {shown}, file {real}"))
            bad.sort(reverse=True)
            self.expect(not bad, "ERROR", label, f"{len(bad)} past value(s) differ from the file, e.g. "
                                                 + "; ".join(b[1] for b in bad[:3]))
            if name == "NSH":
                for k, v in cols.items():
                    for i in range(max(1, len(v) - 2), len(v)):
                        if k != "vix" and v[i] and v[i - 1] and abs(v[i] / v[i - 1] - 1) > 0.10:
                            self.expect(False, "WARN", label, f"{k} moved {(v[i] / v[i - 1] - 1) * 100:+.1f}% on "
                                                              f"{nice(d[i])}: check for a split or a wrong price")

    def flows(self):
        w, m = self.p.obj("FLW"), self.p.obj("FLM")
        if not w or not m:
            return
        for i, x in enumerate(w["d"]):
            for b, s, n, who in (("fb", "fs", "fn", "FII"), ("db", "ds", "dn", "DII")):
                if None not in (w[b][i], w[s][i], w[n][i]):
                    real = w[b][i] - w[s][i]                # sources round to whole crores
                    self.expect(abs(real - w[n][i]) < 2, "ERROR", "FII/DII flows",
                                f"{who} {nice(x)}: net shown as {w[n][i]:,.0f} crore, but bought minus sold is {real:,.0f}")
        for i, x in enumerate(w["d"]):
            self.expect(w["fn"][i] is None or w["fn"][i] != w["dn"][i], "ERROR", "FII/DII flows",
                        f"{nice(x)}: FII and DII show the same net figure, so one was probably copied")
        for who, k in (("FII", "f"), ("DII", "d")):
            v = (self.d["india"].get("fii_dii") or {}).get(who)
            if v and v["date"] in w["d"]:
                have = w[k + "n"][w["d"].index(v["date"])]
                self.expect(self.near(have, v["net_cr"]), "ERROR", "FII/DII flows",
                            f"{who} {nice(v['date'])}: page {have}, file says {v['net_cr']}")
            tot = sum(n for x, n in zip(w["d"], w[k + "n"]) if x.startswith(m["m"][-1]) and n is not None)
            self.expect(abs(tot - m[k + "n"][-1]) < 2, "ERROR", "FII/DII flows",
                        f"{who} {m['m'][-1]}: days add up to {tot:,.0f} crore, monthly chart says {m[k + 'n'][-1]:,.0f}")
            year = m["m"][-1][:4]
            ytd = tot + sum(v for x, v in zip(m["m"][:-1], m[k + "n"]) if x.startswith(year))
            f, at = self.p.fresh_for("flow-last"), self.p.main.find('id="flow-last"')
            lede = text_of(self.p.main[f[0]:at]) if f else ""
            for m2 in re.finditer(r"\b(?:to|through) " + DATE, lede):
                iso = self.p.iso(m2[1], m2[2], m2[3] or "")
                self.expect(iso >= w["d"][-1], "ERROR", "FII/DII flows",
                            f"summary gives totals \"{m2[0]}\", but the figures run to {nice(w['d'][-1])}")
            boxes = text_of(self.p.main)
            for pattern, real, unit, tol in ((who + r" net, \w+ \(so far\)\s*([+-])₹([\d,.]+) cr", tot, "crore", 2),
                                             (who + r" net, 20\d\d to date\s*([+-])₹([\d,.]+) L cr", ytd / 1e5,
                                              "lakh crore", 0.0101)):
                box = re.search(pattern, boxes)
                if not box:
                    self.say("WARN", "FII/DII flows", f"{who}: could not find the box for {unit} totals")
                    continue
                shown = float(box[1] + box[2].replace(",", ""))
                self.expect(abs(shown - real) <= tol, "ERROR", "FII/DII flows",
                            f"{who} box says {shown:+,g} {unit}, its figures add up to {round(real, 2):+,g}")

    # -- words against figures
    def wording(self):
        p = self.p
        for _, on, line in p.fresh:
            day = p.fresh_day(line)
            if on and re.search(r"\bdaily\b", line, re.I) and "Checked" not in line and day:
                self.expect(day >= min(p.last, self.india_day()), "WARN", "Freshness lines",
                            f"\"{line}\" says updated today but its date is before {nice(p.last)}")
        text = text_of(p.main)
        ages = [(m[1], re.sub(r"\s+", " ", text[max(0, m.start() - 50):m.end()]).strip())
                for m in re.finditer(r"\b(\w+) sessions? stale", text)]
        nums = {WORDNUM.get(a.lower(), int(a) if a.isdigit() else a) for a, _ in ages}
        self.expect(len(nums) < 2, "ERROR", "Wording", "the page gives different ages for the same stale price: "
                    + " / ".join(f"\"...{c}\"" for _, c in ages))
        # notes that still describe an older close than their section's heading
        for i, (pos, on, line) in enumerate(p.fresh):
            head = p.fresh_day(line)
            end = p.fresh[i + 1][0] if i + 1 < len(p.fresh) else len(p.main)
            if not (on and head and re.search(r"\bdaily\b", line, re.I)):
                continue
            section, old = text_of(p.main[pos:end]), []
            for m in re.finditer(DATE + r",? (?:NSE |US |provisional )?(?:close|session|settlement)", section):
                iso = p.iso(m[1], m[2], m[3] or "")
                lead = section[max(0, m.start() - 9):m.start()]
                if iso and head > iso >= (date.fromisoformat(head) - timedelta(days=14)).isoformat() \
                        and not re.search(r"(from|since) (the )?$", lead, re.I):
                    old.append(re.sub(r"\s+", " ", section[max(0, m.start() - 45):m.end() + 5]).strip())
            title = text_of(re.findall(r"<h3[^>]*>(.*?)</h3>", p.main[:pos], re.S)[-1]).strip()
            self.expect(not old, "WARN", "Old notes", f"{title}: heading says {nice(head)}, but the text says "
                        + " / ".join(f"\"...{o}\"" for o in dict.fromkeys(old[:3])))
        # "(base → now)" levels in notes, against the index level used for the estimate
        for country, v in (self.d.get("market_caps") or {}).items():
            for part in v["parts"]:
                name = next((n for n, g in (self.d["global_indices"]).items() if g["ticker"] == part.get("index")), None)
                if not part.get("index_base") or not name:
                    continue
                for m in re.finditer(re.escape(f"{part['index_base']:,.2f}") + r" → ([\d,]+\.\d+)", text):
                    now, best = float(m[1].replace(",", "")), self.t.best(name, p.last)
                    self.expect(self.near(now, self.t.closes(name)[best]), "ERROR", "Old notes",
                                f"market-size method uses {name} {now:,.2f}; the {nice(best)} close is "
                                f"{self.t.closes(name)[best]:,.2f}")

    def prose(self):
        """Index and commodity levels quoted in the news cards and summaries."""
        parts = [text_of(m) for m in re.findall(r'<div><h4>(.*?)</div>', self.p.main, re.S)]
        parts += [text_of(m) for m in re.findall(r'<p class="lede"[^>]*>(.*?)</p>', self.p.main, re.S)]
        names = sorted(ALIASES, key=len, reverse=True)
        alias = re.compile("|".join(r"(?<![\w&])" + re.escape(n) + r"(?!\w)(?! (?:IT|Bank|Next|Midcap|Smallcap|Microcap)\b)"
                                    for n in names))
        level = re.compile(r"(?<![\d,.])[$₹]?(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+\.\d+)(?![\d%]|[.,]\d)")
        for part in parts:
            hits = list(alias.finditer(part))
            for i, h in enumerate(hits):
                end = hits[i + 1].start() if i + 1 < len(hits) else len(part)
                near = re.split(r"\.\s|\n|;", part[h.end():min(end, h.end() + 110)])[0]
                name = ALIASES[h[0]]
                c = self.t.closes(name)
                best = self.t.best(name, self.p.last)
                m = level.search(near)
                if not m or not best or re.search(r"\b(median|percentile|range|record|average|low|high) (of |at )?$",
                                                  near[:m.start()]):
                    continue
                shown = float(m[1].replace(",", ""))
                if abs(shown / c[best] - 1) > 0.3:
                    continue                           # not this market's level
                dp = len(m[1].split(".")[1]) if "." in m[1] else 0
                tol = FX_TOL if "/" in name else 0.00005
                recent = [k for k in sorted(c, reverse=True) if k <= self.p.last][:15]
                match = next((k for k in recent if self.near(shown, c[k], tol, dp)), None)
                where = "News and summaries"
                if match is None:
                    self.expect(False, self.t.level(name, self.p.last), where, f"{h[0]} {m[1]} is not a recent close in the file "
                                                       f"({nice(best)}: {c[best]:,.2f})")
                    continue
                dated = nice(match) in part
                self.expect(match == best, "WARN" if dated else "ERROR", where,
                            f"{h[0]} {m[1]} is the {nice(match)} close; the file has {nice(best)} ({c[best]:,.2f})")
                pct = re.search(r"\b(rose|gained|added|climbed|jumped|up|fell|lost|dropped|slid|eased|down)\b"
                                r"[^%\d]{0,25}(\d+\.\d+)%", near)
                real = self.t.move(name, match)
                if pct and real is not None and "/" not in name:
                    sign = -1 if pct[1] in ("fell", "lost", "dropped", "slid", "eased", "down") else 1
                    self.expect(abs(sign * float(pct[2]) - real) < 0.06, "ERROR", where,
                                f"{h[0]} \"{pct[0]}\": the file's move on {nice(match)} is {real:+.2f}%")

    def health(self):
        chips = {c[0]: c for c in self.p.obj("HEALTH") or []}
        if not self.same:
            self.skipped.append("data-health row")
            return
        for chip, key in (("FX", "fx"), ("Commodities", "commodities"), ("Treasury curve", "treasury_yields"),
                          ("US & global closes", "global_indices"), ("AI market caps", "ai_market_caps"),
                          ("Hard assets", "hard_assets_weekly"), ("Diamonds", "diamonds_ir42100")):
            st = (self.d["health"].get(key) or {}).get("status")
            if chip in chips and st:
                self.expect(not (chips[chip][1] == "g" and st != "ok"), "WARN", "Data health",
                            f"{chip} is green, but the data file marks it {st}")


def main():
    ap = argparse.ArgumentParser(description="Check the Market Compass page before publishing.")
    ap.add_argument("page", nargs="?", default="dashboard/index.html")
    ap.add_argument("--data", default="data.json")
    ap.add_argument("--closes", help="the same closes file that refresh.py was given")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    a = ap.parse_args()
    try:
        with open(a.page, encoding="utf-8") as f:
            page = f.read()
        data = load_data(a.data, a.closes)
        c = Checker(page, data).run()
    except (OSError, ValueError, KeyError, TypeError, IndexError) as e:
        print(f"CHECK DID NOT RUN: {type(e).__name__}: {e}", file=sys.stderr)
        return 2
    errors = [f for f in c.found if f[0] == "ERROR"]
    warns = [f for f in c.found if f[0] == "WARN"]
    if a.json:
        print(json.dumps({"session": c.p.last, "data_generated": data.get("generated_at_ist"), "checks": c.count,
                          "errors": [f[1:] for f in errors], "warnings": [f[1:] for f in warns],
                          "skipped": c.skipped}, ensure_ascii=False, indent=1))
        return 1 if errors else 0
    print(f"Page session {c.p.last}; data file {data.get('generated_at_ist')} IST; {c.count:,} checks")
    for title, items in (("ERRORS (fix before publishing)", errors), ("WARNINGS (look at these)", warns)):
        if items:
            print(f"\n{title}: {len(items)}")
            for _, where, msg in items:
                print(f"  [{where}] {msg}")
    if c.skipped:
        print("\nNot checked, because the data file is newer than the page: " + "; ".join(c.skipped))
    print("\n" + ("DO NOT PUBLISH" if errors else "OK TO PUBLISH" + (" after a look at the warnings" if warns else "")))
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
