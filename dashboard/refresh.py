"""Fill every mechanical figure of the Market Compass page from data.json. Standard library only.

    python dashboard/refresh.py page.html --data data.json [--closes closes.json] --out new.html

Copies closes, returns, P/Es, flows, yields, currencies, market sizes and chart histories, works out the
totals, and sets the dates and freshness lines that go with them. It writes no commentary and never
invents a number: a value the file lacks stays as it was, with its own date, and is listed at the end.
What a person or agent still has to write is listed too. Run check.py on the result.

closes.json holds closes from dated reports, for values the file has late or commodity prices it has unsettled:
    {"Sensex": {"date": "2026-12-28", "close": 82519.5, "source": "https://..."}}
"""
import argparse
import html
import json
import re
import sys
from datetime import date, timedelta

import check
from check import ALIASES, REL, nice, nse, text_of

FXK = {"India": "INR", "China": "CNY", "Japan": "JPY", "Taiwan": "TWD", "South Korea": "KRW", "Germany": "EUR"}


def months_back(iso, n):
    d = date.fromisoformat(iso)
    y, m = divmod(d.year * 12 + d.month - 1 - n, 12)
    last = (date(y + (m + 1) // 12, (m + 1) % 12 + 1, 1) - timedelta(days=1)).day
    return date(y, m + 1, min(d.day, last)).isoformat()


def at_or_before(dates, iso):
    return max((x for x in dates if x <= iso), default=None)


def pct_html(p, dp=2):
    if abs(p) < 0.5 * 10 ** -dp:
        return "unch."
    return f'<span class="{"up" if p > 0 else "down"}">{"+" if p > 0 else "&minus;"}{abs(p):.{dp}f}%</span>'


class Refresh:
    def __init__(self, src, data):
        self.src, self.d, self.ind = src, data, data["india"]
        self.done, self.kept = [], []
        us = (data.get("us_session") or {}).get("date", "")
        if data.get("us_session", {}).get("complete") is False:
            us = ""
        self.session = self.ind["session"]
        old = check.Page(src).last
        self.last = max(self.session, us)
        if self.last < old:
            raise ValueError(f"the data file ends {self.last}, but the page already shows {old}")
        self.src = re.sub(r"(\bvar LAST\s*=\s*')\d{4}-\d\d-\d\d'", rf"\g<1>{self.last}'", src, count=1)
        self.truth = check.Truth(data)

    # -- editing helpers
    def page(self):
        return check.Page(self.src)

    def get(self, name):
        p = self.page()
        v = p.obj(name)
        if v is None:
            raise ValueError(f"page data {p.missing[0]}")
        return v

    def put(self, name, value):
        m = re.search(r"(?:\bvar\s|[,;{}]|^)\s*" + name + r"\s*=\s*(?=[\[{])", self.src, re.M)
        end = check.literal_end(self.src, m.end())
        text = json.dumps(value, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
        self.src = self.src[:m.end()] + text + self.src[end:]

    def in_main(self, change):
        """Apply change(text) to the page body without the run log and citations."""
        body = re.sub(r"<(script|style)\b.*?</\1>", lambda k: " " * len(k[0]), self.src, flags=re.S)
        cut = body.find('id="sources"', body.find('id="equities"'))
        cut = cut if cut > 0 else len(self.src)
        self.src = change(self.src[:cut]) + self.src[cut:]

    def fresh(self, elem_id, day, text):
        """Set the freshness line above an element. Green only when it reaches the last session."""
        f = self.page().fresh_for(elem_id)
        if not f:
            self.kept.append(f"freshness line of {elem_id}: not found")
            return
        end = self.src.index("</p>", f[0])
        cad = re.search(r'<span class="cad">.*?</span>', self.src[f[0]:end])
        on = day >= min(self.last, self.session)
        self.src = (self.src[:f[0]] + f'<p class="fresh"><i{" class=" + chr(34) + "on" + chr(34) if on else ""}></i>'
                    f'<b>{"Updated today" if on else "Last reading"}</b> {cad[0] if cad else ""} &middot; {text}'
                    + self.src[end:])

    def run(self):
        for step in (self.strip, self.dates, self.india, self.histories, self.holdings, self.flows, self.world,
                     self.returns, self.relative, self.ai, self.yields, self.rupee, self.weekly, self.notes):
            try:
                step()
                self.done.append(step.__doc__)
            except (KeyError, ValueError, TypeError, IndexError, AttributeError) as e:
                self.kept.append(f"{step.__doc__}: NOT refreshed ({type(e).__name__}: {e})")
        return self

    # -- the parts
    def strip(self):
        """Top strip"""
        t = self.truth
        keys = {"US 10Y": None, **{k: ALIASES[k] for k in ("Nifty 50", "India VIX", "S&P 500", "USD/INR", "Brent", "WTI")}}
        for k, name in keys.items():
            cell = re.compile(r'(<div class="k">' + re.escape(html.escape(k, quote=False)) +
                              r'</div><div class="v">).*?</div><div class="s">.*?</div>')
            if k == "US 10Y":
                y = self.d["treasury_yields"]
                day, bp = y["latest"]["date"], round((y["latest"]["10Y"] - y["previous"]["10Y"]) * 100)
                move = f'{"+" if bp > 0 else "&minus;"}{abs(bp)} bp' if bp else "unch."
                val = f'{y["latest"]["10Y"]:.2f}%'
            else:
                day = t.best(name, self.last)
                val = ("$" if k in ("Brent", "WTI") else "") + f"{t.closes(name)[day]:,.2f}"
                p = t.move(name, day)
                move = pct_html(p) if p is not None else ""
            if "last trade" in (self.d["commodities"].get(name) or {}).get("basis", ""):
                self.kept.append(f"{k}: a last trade, not a settlement, and its move may mix two contract months. Find "
                                 "the settlement and the same contract's previous one in a closing report, put them in "
                                 f'closes.json as "{name}" with prev_close, and run this again')
            val = f"<b>{val}</b>" if day == self.last else val
            new = f"{val}</div><div class=\"s\">{move} &middot; {nice(day)}</div>"
            self.src, n = cell.subn(lambda m: m[1] + new, self.src, count=1)
            if not n:
                raise ValueError(f"no tile for {k}")

    def dates(self):
        """Section date headers"""
        def full(iso):
            return f"{date.fromisoformat(iso):%a} {nice(iso)} {iso[:4]}"

        def change(s):
            s = re.sub(r'(<span class="asof">Last close: )[^<]*', lambda m: m[1] + full(self.last), s)
            return re.sub(r'(<span class="asof">Last completed NSE session: )[^<]*',
                          lambda m: m[1] + full(self.session), s)
        self.in_main(change)

    def india(self):
        """Index tiles, India VIX, P/E and medians"""
        idx = {nse(k): v for k, v in self.ind["indices"].items()}
        hl = {nse(k): v for k, v in (self.ind.get("year_high_low") or {}).items()}
        val = {nse(k): v for k, v in (self.ind.get("valuation") or {}).items()}
        rows = self.get("IDX")
        for r in rows:
            v = idx[nse(r[0])]
            r[1:4] = [v["close"], v["pts_chg"], v["pct_chg"]]
            if nse(r[0]) in hl:
                r[4:6] = [hl[nse(r[0])]["yearLow"], hl[nse(r[0])]["yearHigh"]]
        self.put("IDX", rows)
        vix, now, st = self.get("VIX"), idx["india vix"], self.d.get("india_vix_52w") or {}
        for k, f in (("min", "min"), ("q1", "q1"), ("med", "median"), ("q3", "q3"), ("max", "max"), ("n", "n")):
            if st.get(f) is not None:
                if k in ("min", "max") and st[f] != vix[k]:
                    self.kept.append(f"VIX {k}D: the 52-week {k} changed to {st[f]}, so its date needs a look")
                vix[k] = st[f]
        vix.update(cur=now["close"], dlo=now["low"], dhi=now["high"], curD=f"{nice(self.session)} {self.session[:4]}")
        self.put("VIX", vix)
        pe = self.get("PE")
        for r in pe:
            v = val[nse(r[0])]
            r[1] = idx[nse(r[0])]["pe"]
            for i, yrs in ((2, "1y"), (3, "5y"), (4, "10y")):
                if v.get(f"pe_{yrs}_complete"):
                    r[i] = v[f"pe_{yrs}_median"]
        self.put("PE", pe)
        self.fresh("idx", self.session, nice(self.session))
        self.fresh("c-pe", self.session, nice(self.session))

    def histories(self):
        """Sector, index and P/E histories"""
        h = self.ind["history"]
        close = {nse(k): dict(zip(h["dates"], v)) for k, v in h["close"].items()}
        pes = {nse(k): dict(zip(h["dates"], v)) for k, v in h["pe"].items()}
        close["healthcare"] = close.get("healthcare") or close.get("healthcare index", {})
        if self.session != h["dates"][-1]:
            raise ValueError(f"history ends {h['dates'][-1]}, session is {self.session}")
        for name in ("SECD", "IDXH"):
            o = self.get(name)
            days = sorted(set(o["d"]) | {x for x in h["dates"] if x >= o["d"][0]})
            for k, v in o["c"].items():
                old, new = dict(zip(o["d"], v)), close[nse(k)]
                o["c"][k] = [new[x] if new.get(x) is not None else old.get(x) for x in days]
            o["d"] = days
            self.put(name, o)
            if name == "SECD":
                secd = o
        ped = self.get("PED")
        days = sorted(set(ped["d"]) | {x for x in h["dates"] if x >= ped["d"][0]})
        for k, v in ped["s"].items():
            old = dict(zip(ped["d"], v))
            new = {x: [pes[nse(k)].get(x), close[nse(k)].get(x)] for x in h["dates"]} if nse(k) in pes else {}
            ped["s"][k] = [new[x] if new.get(x) and None not in new[x] else old.get(x) for x in days]
        ped["d"] = days
        self.put("PED", ped)
        sx, end = self.get("SECX"), secd["d"][-1]
        sx["end"] = end
        sx["st"] = {w: at_or_before(secd["d"], months_back(end, n)) for w, n in (("1Y", 12), ("6M", 6), ("3M", 3))}
        at = [secd["d"].index(sx["st"][w]) for w in ("1Y", "6M", "3M")] + [-1]
        sx["c"] = {k: [secd["c"][k][i] for i in at] for k in sx["c"]}
        self.put("SECX", sx)
        self.fresh("sec-seg", end, f"to <b>{nice(end)}</b>")

    def holdings(self):
        """Major holdings"""
        v, m3, m6 = self.ind["holdings"], self.ind["window_3m_start"], self.ind["window_6m_start"]
        rows = self.get("HOLD")
        for r in rows:
            r[2:5] = [v[r[1]]["close"], v[r[1]]["ret_3m_pct"], v[r[1]]["ret_6m_pct"]]
        self.put("HOLD", rows)
        self.put("HOLDWIN", {"end": nice(self.session), "m3": nice(m3), "m6": nice(m6)})
        n, s = self.get("NSH"), self.session
        now = {"n50": self.ind["indices"]["Nifty 50"]["close"], "bank": self.ind["indices"]["Nifty Bank"]["close"],
               "vix": self.ind["indices"]["India VIX"]["close"],
               **{k.replace("-", ""): x["close"] for k, x in v.items()}}
        if s not in n["d"]:
            lost = [x for x in self.ind["history"]["dates"] if n["d"][-1] < x < s]
            if lost:
                self.kept.append(f"holdings chart: no closes in the file for {', '.join(map(nice, lost))}")
        for k in now:
            col = dict(zip(n["d"], n[k]))
            col[s] = now[k]
            n[k] = [col[x] for x in sorted(col)]
        n["d"] = sorted(set(n["d"]) | {s})
        first = at_or_before(n["d"], m6)
        cut = max(n["d"].index(first) - 5, 0) if first else 0
        n = {k: x[cut:] for k, x in n.items()}
        self.put("NSH", n)
        first = first or n["d"][0]
        self.src = re.sub(r"NSH\.d\.indexOf\('\d{4}-\d\d-\d\d'\)", f"NSH.d.indexOf('{first}')", self.src)
        self.src = re.sub(r"(Six months against the Nifty 50 \()\d+ \w{3}( = 100\))", rf"\g<1>{nice(first)}\2", self.src)
        self.fresh("hold", s, nice(s))

    def flows(self):
        """FII/DII flows and their totals"""
        w, m = self.get("FLW"), self.get("FLM")
        rows = {r["date"]: (r["fii_buy"], r["fii_sell"], r["fii_net"], r["dii_buy"], r["dii_sell"], r["dii_net"])
                for r in self.ind.get("fii_dii_history") or []}
        f = self.ind.get("fii_dii") or {}
        if f.get("FII") and f.get("DII") and f["FII"]["date"] == f["DII"]["date"]:
            rows[f["FII"]["date"]] = tuple(f[x][y] for x in ("FII", "DII") for y in ("buy_cr", "sell_cr", "net_cr"))
        keys = ("fb", "fs", "fn", "db", "ds", "dn")
        have = {x: tuple(w[k][i] for k in keys) for i, x in enumerate(w["d"])}
        for x, v in rows.items():
            if x >= w["d"][0] and None not in v:
                have[x] = v
        for x, v in have.items():                    # a net that contradicts its own buying and selling
            v = list(v)
            for a in (0, 3):
                if None not in v[a:a + 3] and abs(v[a] - v[a + 1] - v[a + 2]) >= 2:
                    self.kept.append(f"flows {nice(x)}: net {v[a + 2]:,.2f} corrected to bought minus sold, "
                                     f"{v[a] - v[a + 1]:,.2f}")
                    v[a + 2] = round(v[a] - v[a + 1], 2)
            have[x] = tuple(v)
        days = sorted(have)
        lost = [x for x in self.truth.sessions if w["d"][-1] < x <= self.session and x not in have]
        if lost:
            self.kept.append(f"flows: no figures in the file for {', '.join(map(nice, lost))}")
        self.put("FLW", {"d": days, **{k: [have[x][i] for x in days] for i, k in enumerate(keys)}})
        for mon in sorted({x[:7] for x in days if x[:7] >= m["m"][-1]}):
            tot = [round(sum(have[x][i] for x in days if x.startswith(mon) and have[x][i] is not None), 2) for i in (2, 5)]
            if mon not in m["m"]:
                m["m"].append(mon)
                m["fn"].append(None)
                m["dn"].append(None)
            i = m["m"].index(mon)
            m["fn"][i], m["dn"][i] = tot
        self.put("FLM", m)
        month = f"{date.fromisoformat(days[-1]):%B}"
        year = days[-1][:4]

        def box(s, who, label, value, unit):
            style = "--s3" if value >= 0 else "--neg"
            new = (f'<div class="k">{who} net, {label}</div><div class="v" style="color:var({style})">'
                   f'{"+" if value >= 0 else "&minus;"}&#8377;{unit}</div>')
            old = r"\w+ \(so far\)" if "so far" in label else r"20\d\d to date"
            s, n = re.subn(rf'<div class="k">{who} net, {old}</div><div class="v"[^>]*>.*?</div>', lambda _: new, s, count=1)
            if not n:
                raise ValueError(f"no box for {who} {label}")
            return s
        for who, k in (("FII", "fn"), ("DII", "dn")):
            mtd, ytd = m[k][-1], sum(v for x, v in zip(m["m"], m[k]) if x.startswith(year)) / 1e5
            self.src = box(self.src, who, f"{month} (so far)", mtd, f"{abs(mtd):,.0f} cr")
            self.src = box(self.src, who, f"{year} to date", ytd, f"{abs(ytd):.2f} L cr")
        self.fresh("flow-last", days[-1], nice(days[-1]))

    def world(self):
        """Year to date, market size and India's world share"""
        def exceptions(pairs):
            top = max(x for _, x in pairs)
            odd = [f"{n} {nice(x)}" for n, x in pairs if x < top]
            return top, f"{nice(top)} closes" + (f" ({', '.join(odd)})" if odd else "")
        fl, pairs = self.get("FL"), []
        for r in fl:
            y = self.d["ytd"][REL[{"United States": "US"}.get(r[0], r[0])]]
            name = re.match(r"(.*?) [\d,.]+ →", r[3])[1]
            r[1], r[2] = y["ytd_local_pct"], y["ytd_usd_pct"]
            r[3] = f"{name} {y['start_close']:,.2f} → {y['close']:,.2f} ({nice(y['date'])})"
            pairs.append((r[0], y["date"]))
        self.put("FL", fl)
        ytd = {r[0]: r[2] for r in fl}

        def summary(s):
            i = s.find("YTD in dollars")
            j = s.find("</p>", i)
            seg = s[i:j]
            for n, v in ytd.items():
                seg = re.sub(re.escape(n) + r"((?:</?\w+[^>]*>|\s)*)(?:[+-]|&minus;|\u2212)\d+\.\d%",
                             lambda m: f"{n}{m[1]}{'+' if v >= 0 else '&minus;'}{abs(v):.1f}%", seg)
            return s[:i] + seg + s[j:] if i > 0 else s
        self.in_main(summary)
        self.fresh("c-flow", *exceptions(pairs))
        mc, pairs, caps = self.get("MC"), [], self.d["market_caps"]
        fxd = {x: (self.d["fx"].get(x) or {}).get("close") for x in ("USD/CNY", "USD/JPY", "USD/TWD", "USD/INR", "USD/KRW", "EUR/USD")}
        for r in mc:
            v = caps[r[0]]
            r[1] = v["usd_tn"]
            r[3] = self.method(r[3], v)
            pair = {"CNY": "USD/CNY", "JPY": "USD/JPY", "TWD": "USD/TWD", "INR": "USD/INR", "KRW": "USD/KRW",
                    "USD/EUR": "EUR/USD"}.get(r[7].split()[-1])
            if pair and fxd[pair]:
                r[7] = f"{fxd[pair]:,.4f}".rstrip("0").rstrip(".") + " " + r[7].split()[-1]
            pairs.append((r[0], v["as_of"]))
        self.put("MC", mc)
        self.fresh("c-mcap", *exceptions(pairs))
        sh, rows = self.d["india_world_share"], self.get("ISH")
        day = caps["India"]["as_of"]
        rows[-1] = [f"{nice(day)} {day[:4]} (est.)", sh["pct"], f"${sh['india_usd_tn']:.2f}T of ${sh['world_usd_tn']:.1f}T"]
        self.put("ISH", rows)
        self.fresh("ishare", day, f"{nice(day)} (est.)")

    def method(self, text, cap):
        """Move each 'base → now' level in a market-size note to the level the file used."""
        for p in cap["parts"]:
            if p.get("index_base"):
                text = re.sub(r"(" + re.escape(f"{p['index_base']:,.2f}") + r" (?:→|&rarr;) )[\d,]+\.\d+",
                              lambda m: f"{m[1]}{p['index_now']:,.2f}", text)
        return re.sub(r", \d{1,2} [A-Z][a-z]{2}(?=\)|$)", f", {nice(cap['as_of'])}", text)

    def returns(self):
        """12-month return chart"""
        s, cur = self.d["spinr_history"], self.d["fx"]["USD/INR"]
        rows = [list(r) for r in s["rows"] if r[0] <= self.last]
        for r in rows:
            if r[0] >= cur["date"]:                  # the history can lag the latest rupee close
                r[3] = cur["close"]
        base = at_or_before([r[0] for r in rows], months_back(rows[-1][0], 12))
        rows = [r for r in rows if r[0] >= (base or rows[0][0])]
        self.put("SPH", {"d": [r[0] for r in rows], "sp": [r[1] for r in rows], "sx": [r[2] for r in rows],
                         "fx": [r[3] for r in rows]})
        late = [f"{n} {nice(x)}" for n, x in (("Sensex", self.truth.best("Sensex", self.last)), ("rupee", cur["date"]))
                if x and x < rows[-1][0]]
        self.fresh("c-spline", rows[-1][0], f"to {nice(rows[-1][0])}" + (f" ({', '.join(late)})" if late else ""))

    def relative(self):
        """Six-country chart"""
        r, o = self.d["relative_daily"], self.get("RELW")
        keep = [i for i, x in enumerate(o["d"]) if date.fromisoformat(x).weekday() == 4 or i < len(o["d"]) - 1]
        days = [o["d"][i] for i in keep]
        add = [x for x in r["d"] if x > days[-1] and x <= self.last
               and (date.fromisoformat(x).weekday() == 4 or x == at_or_before(r["d"], self.last))]
        for g in ("idx", "fx"):
            for k in o[g]:
                src = dict(zip(r["d"], r[g][k]))
                o[g][k] = [o[g][k][i] for i in keep] + [src[x] for x in add]
        o["d"] = days + add
        self.put("RELW", o)
        self.fresh("rel-seg", o["d"][-1], f"to {nice(o['d'][-1])}")

    def ai(self):
        """AI market caps, movers and trend"""
        caps, rows = self.d["ai_market_caps"], self.get("AI")
        day = max(v["date"] for v in caps.values())
        for r in rows:
            v = caps.get(r[1])
            if not v:
                self.kept.append(f"AI: {r[1]} is not in the data file, ${r[2]}B carried")
                continue
            r[2] = v["market_cap_usd_bn"]
            word = "rose" if v["pct_chg"] >= 0 else "fell"
            r[8] = re.sub(r"(?:rose|fell) [\d.]+% to (\D{0,4})[\d,.]+\d on \d+ \w{3}(?= \(Market Compass)",
                          lambda m: f"{word} {abs(v['pct_chg']):.2f}% to {m[1]}{v['close']:,.2f} on {nice(v['date'])}", r[8])
        self.put("AI", rows)
        mv = self.get("AIMV")
        for r in mv:
            v = next((x for n, x in caps.items() if n == r[0] or x["ticker"] == r[1]), None)
            if v and None not in (v.get("ret_3m_pct"), v.get("ret_12m_pct")):
                r[2:4] = [round(v["ret_3m_pct"], 1), round(v["ret_12m_pct"], 1)]
        self.put("AIMV", mv)
        head, exp = sum(r[2] for r in rows) / 1000, sum(r[2] * r[4] for r in rows) / 1000
        t = self.get("AIT")
        if t["d"][-1] < day:
            t["d"].append(day)
            t["h"].append(round(head, 3))
            t["e"].append(round(exp, 3))
            self.put("AIT", t)
        chg = (t["e"][-1] / t["e"][-2] - 1) * 100
        lede = (rf'<strong style="color:var(--ink)">${exp:.2f}T</strong> of ${head:.2f}T headline value is AI-exposed '
                rf'({"+" if chg >= 0 else "&minus;"}{abs(chg):.1f}% since {nice(t["d"][-2])})')
        self.src, n = re.subn(r"<strong[^>]*>\$[\d.]+T</strong> of \$[\d.]+T headline value is AI-exposed \([^)]*\)",
                              lambda _: lede, self.src, count=1)
        if not n:
            raise ValueError("AI summary sentence not found")
        self.fresh("c-ai-seg", day, f"{nice(day)} closes")
        self.fresh("t-aimv", day, f"to {nice(day)}")
        self.fresh("c-aitrend", day, nice(day))

    def yields(self):
        """Treasury yields"""
        y, lab, ser = self.d["treasury_yields"], self.get("YL"), self.get("YS")
        p = self.page()
        for r in (y["previous"], y["latest"]):
            if p.day(lab[-1]) is None or r["date"] > p.day(lab[-1]):
                lab.append(nice(r["date"]))
                for s, k in zip(ser, ("3M", "5Y", "10Y", "30Y")):
                    s[2].append(r[k])
        self.put("YL", lab)
        self.put("YS", ser)
        self.fresh("c-yld", y["latest"]["date"], f"{nice(y['latest']['date'])}, official par curve")

    def rupee(self):
        """Rupee tiles"""
        rows, days = self.get("FX"), []
        for r in rows:
            v, mult = self.d["fx"][r[0]], 100 if r[0] == "JPY/INR" else 1
            r[1] = round(v["close"] * mult, 2)
            r[2] = re.sub(r"\d{1,2} [A-Z][a-z]{2}$", nice(v["date"]), r[2])
            r[3] = [round(min(v["low_52w_close"], v["close"]) * mult, 4), round(max(v["high_52w_close"], v["close"]) * mult, 4)]
            days.append(v["date"])
        self.put("FX", rows)
        self.fresh("fx", min(days), nice(min(days)))

    def weekly(self):
        """Hard assets and the reserves gold price"""
        h, o = self.d["hard_assets_weekly"], self.get("HA")
        add = [i for i, x in enumerate(h["d"]) if x > o["d"][-1]]
        if add:
            o["d"] += [h["d"][i] for i in add]
            for k in o["c"]:
                o["c"][k] += [h["c"][k][i] for i in add]
            self.put("HA", o)
            gem = re.search(r"\(diamonds [^)]*\)", self.page().fresh_for("ha-seg")[2])
            self.fresh("ha-seg", self.last, f"Fri {nice(o['d'][-1])} {gem[0] if gem else ''}".strip())
        g = self.d["commodities"]["Gold"]
        if "settlement time" in g.get("basis", ""):
            self.src = re.sub(r"var GOLD=[\d.]+,( OZ=[\d.]+;)[^\n]*", lambda m: f"var GOLD={g['close']:.1f},{m[1]} "
                              f"// COMEX gold at settlement, {nice(g['date'])}", self.src, count=1)

    def notes(self):
        """Levels and dates in the method notes"""
        def change(s):
            for v in self.d["market_caps"].values():
                for p in v["parts"]:
                    if p.get("index_base"):
                        s = re.sub(r"(" + re.escape(f"{p['index_base']:,.2f}") + r" (?:→|&rarr;) )[\d,]+\.\d+",
                                   lambda m: f"{m[1]}{p['index_now']:,.2f}", s)
            s = re.sub(r"(; all at their )\d+ \w{3} close", r"\1latest close (dates in the table)", s)
            s = re.sub(r"(rolling windows ending at the )\d+ \w{3}( close)", rf"\g<1>{nice(self.session)}\2", s)
            base = f"{nice(first)} {first[:4]}"
            s = re.sub(r"(Rolling 12 months from )\d+ \w{3} \d{4}", rf"\g<1>{base}", s)
            return re.sub(r"(close against the )\d+ \w{3} \d{4}( close)", rf"\g<1>{base}\2", s)
        first = self.get("SPH")["d"][0]
        self.in_main(change)


TO_WRITE = ["the six news cards, the note on India's move and their sources", "the \"Since the last brief\" box",
            "Gold (MCX) in the strip and the *Gold note", "section summaries that quote figures",
            "HEALTH row", "COM benchmark prices", "SZC equity size and India 10Y",
            "new official releases (CPI, RBI reserves, TIC, Fed custody, AMFI, NSE ownership)", "holdings news", "run log"]


def main():
    ap = argparse.ArgumentParser(description="Fill the page's mechanical figures from data.json.")
    ap.add_argument("page")
    ap.add_argument("--data", default="data.json")
    ap.add_argument("--closes", help="closes from dated reports for values in needs_fallback")
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    try:
        with open(a.page, encoding="utf-8") as f:
            src = f.read()
        data = check.load_data(a.data, a.closes)
        r = Refresh(src, data).run()
    except (OSError, ValueError, KeyError) as e:
        print(f"REFRESH DID NOT RUN: {type(e).__name__}: {e}", file=sys.stderr)
        return 2
    with open(a.out, "w", encoding="utf-8") as f:
        f.write(r.src)
    print(f"Page now at {r.last} (NSE session {r.session}). Refreshed: " + "; ".join(r.done))
    for title, items in (("Left as it was, or needs a look", r.kept), ("Still to write", TO_WRITE)):
        if items:
            print(f"\n{title}:")
            for x in items:
                print("  -", x)
    return 1 if any("NOT refreshed" in k for k in r.kept) else 0


if __name__ == "__main__":
    sys.exit(main())
