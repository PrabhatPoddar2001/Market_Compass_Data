"""Checks the news researcher's notes before anything is written from them. Standard library only.

    python dashboard/news_check.py news.json [--data data.json] [--closes-out closes.json]

Exit code: 0 usable, 1 errors, 2 unreadable. --closes-out writes the reported closes for refresh.py and
check.py. It cannot open the articles: it checks that every note is sourced, dated, in range and complete.
"""
import argparse
import copy
import json
import re
import sys
from datetime import date, timedelta
from urllib.parse import urlparse

import check

SLOTS = {"india", "wall_street", "oil_gold", "flows", "asia", "europe_us"}
EXTRA = {"holdings", "release"}
KINDS = {"fact", "cause", "outlook"}
HOLDINGS = {"INDHOTEL", "EXIDEIND", "BOSCHLTD", "BAJAJ-AUTO"}
CREDIBLE = """reuters.com apnews.com bloomberg.com cnbc.com ft.com wsj.com marketwatch.com barrons.com
business-standard.com economictimes.indiatimes.com economictimes.com livemint.com moneycontrol.com
thehindubusinessline.com cnbctv18.com ptinews.com ndtvprofit.com financialexpress.com mtnewswires.com home.saxo
focustaiwan.tw news.cn xinhuanet.com yna.co.kr nikkei.com scmp.com
nseindia.com bseindia.com rbi.org.in sebi.gov.in pib.gov.in mospi.gov.in amfiindia.com federalreserve.gov
treasury.gov bls.gov eia.gov opec.org ecb.europa.eu boj.or.jp imf.org gold.org""".split()
PRICE_ONLY = "angelone.in etvbharat.com goodreturns.in investing.com kotakneo.com".split()      # MCX gold, India 10Y


def domain_in(url, names):
    host = (urlparse(url).hostname or "").removeprefix("www.")
    return any(host == n or host.endswith("." + n) for n in names)


def numbers(text):
    return {x.replace(",", "").rstrip(".").lstrip("0") for x in re.findall(r"\d[\d,]*\.?\d*", text)}


def stated(say, where, name, item, key):
    """The number must be printed in the quoted words, not worked out from other numbers."""
    try:
        shown = {float(x) for x in numbers(item.get("quote") or "") if x}
        if float(item[key]) not in shown:
            say("ERROR", where, f"{name}: {item[key]} does not appear in its quote. Never work a price out")
    except (KeyError, ValueError, TypeError) as e:
        say("ERROR", where, f"{name}: incomplete ({type(e).__name__} {e})")


def review(news, data, today=None):
    out = []
    today = today or date.today().isoformat()

    def say(level, where, msg):
        out.append((level, where, msg))

    india, us = data["india"]["session"], data["us_session"]["date"]
    if news.get("sessions") != {"india": india, "us": us}:
        say("ERROR", "Sessions", f"notes are for {news.get('sessions')}, the data file is for India {india}, US {us}")
    first = (date.fromisoformat(min(india, us)) - timedelta(days=1)).isoformat()
    gaps = {g.get("slot") for g in news.get("gaps") or []}
    seen, notes = set(), news.get("notes") or []
    for i, n in enumerate(notes, 1):
        where = f"Note {i} ({n.get('slot')})"
        lost = [k for k in ("slot", "kind", "claim", "quote", "outlet", "url", "published", "read") if not n.get(k)]
        if lost:
            say("ERROR", where, "missing " + ", ".join(lost))
            continue
        if n["slot"] not in SLOTS | EXTRA or n["kind"] not in KINDS:
            say("ERROR", where, f"unknown slot or kind: {n['slot']}, {n['kind']}")
        path = urlparse(n["url"])
        if path.scheme != "https" or len(path.path.strip("/")) < 6:
            say("ERROR", where, f"needs a link to the article itself, not {n['url']}")
        if not domain_in(n["url"], CREDIBLE):
            say("ERROR" if n["kind"] == "cause" else "WARN", where,
                f"{urlparse(n['url']).hostname} is not on the list of accepted outlets")
        try:
            day = date.fromisoformat(n["published"]).isoformat()
            if day > today:
                say("ERROR", where, f"published {day}, which is in the future")
            elif n["slot"] in SLOTS and day < first:
                say("ERROR", where, f"published {day}, before the session it should explain")
        except ValueError:
            say("ERROR", where, f"date {n['published']!r} is not YYYY-MM-DD")
        if len(n["quote"].split()) > 30:
            say("ERROR", where, "quote is longer than 30 words")
        extra = numbers(n["claim"]) - numbers(n["quote"])
        if extra:
            say("ERROR", where, f"the claim has figures its quote does not: {', '.join(sorted(extra))}")
        if n["read"] not in ("page", "search"):
            say("ERROR", where, "read must be 'page' or 'search'")
        elif n["kind"] == "cause" and n["read"] == "search":
            say("WARN", where, "a cause taken from a search result, not the article: attribute it and keep it soft")
        if n["slot"] == "holdings" and n.get("symbol") not in HOLDINGS:
            say("ERROR", where, "holdings note needs the symbol")
        if (n["slot"], n["claim"]) in seen:
            say("ERROR", where, "repeats an earlier note")
        seen.add((n["slot"], n["claim"]))
    for slot in sorted(SLOTS):
        have = [n for n in notes if n.get("slot") == slot]
        if not have and slot not in gaps:
            say("ERROR", "Coverage", f"nothing for {slot}, and no gap reported")
        elif have and slot != "flows" and not [n for n in have if n.get("kind") == "cause"] and slot not in gaps:
            say("WARN", "Coverage", f"{slot} has no sourced cause: the card must say what moved, not why")
    for name, c in (news.get("closes") or {}).items():
        try:
            check.apply_closes(copy.deepcopy(data), {name: c})
        except (ValueError, KeyError, TypeError) as e:
            say("ERROR", "Closes", str(e))
        stated(say, "Closes", name, c, "close")
    done = set(news.get("closes") or {})
    for f in data.get("needs_fallback") or []:
        if f["section"] in ("global_indices", "fx") and f["item"] not in done | {f"close:{g}" for g in gaps} \
                and f["item"] not in {g.get("item") for g in news.get("gaps") or []}:
            say("WARN", "Closes", f"{f['item']} is late in the data file: no reported close and no gap noted")
    behind = [k for k in ("Brent", "WTI") if "last trade" in data["commodities"][k].get("basis", "")]
    behind += ["USD/INR"] if data["fx"]["USD/INR"]["date"] < india else []
    for item in behind:
        if item not in done and item not in {g.get("item") for g in news.get("gaps") or []}:
            say("WARN", "Closes", f"{item} is unsettled or late in the data file: no reported close and no gap noted")
    for key, low, high in (("mcx_gold", 50000, 300000), ("india_10y", 4, 10)):
        v = news.get(key)
        if not v:
            say("WARN", key, "not found: keep the last verified value with its date")
            continue
        stated(say, key, key, v, "value")
        try:
            if not low <= float(v["value"]) <= high:
                say("ERROR", key, f"{v['value']} is outside the plausible range")
            if not india >= date.fromisoformat(v["date"]).isoformat():
                say("ERROR", key, f"{v['date']} is after the last completed session")
            elif v["date"] < india:
                say("WARN", key, f"is for {v['date']}, not {india}: show that date")
            if not domain_in(v["url"], CREDIBLE + PRICE_ONLY):
                say("ERROR", key, f"{v['url']} is not an accepted source")
        except (KeyError, ValueError, TypeError) as e:
            say("ERROR", key, f"incomplete: {type(e).__name__} {e}")
    return out


def main():
    ap = argparse.ArgumentParser(description="Check the news researcher's notes.")
    ap.add_argument("news")
    ap.add_argument("--data", default="data.json")
    ap.add_argument("--closes-out")
    a = ap.parse_args()
    try:
        with open(a.news, encoding="utf-8") as f:
            news = json.load(f)
        found = review(news, check.load_data(a.data))
    except (OSError, ValueError, KeyError, AttributeError, TypeError) as e:
        print(f"NEWS CHECK DID NOT RUN: {type(e).__name__}: {e}", file=sys.stderr)
        return 2
    errors = [f for f in found if f[0] == "ERROR"]
    print(f"{len(news.get('notes') or [])} notes, {len(news.get('closes') or {})} reported closes, "
          f"{len(news.get('gaps') or [])} gaps; {len(errors)} errors, {len(found) - len(errors)} warnings")
    for level, where, msg in sorted(found):
        print(f"  {level} [{where}] {msg}")
    print("NOT USABLE YET" if errors else "USABLE")
    if a.closes_out and not errors:
        with open(a.closes_out, "w", encoding="utf-8") as f:
            json.dump(news.get("closes") or {}, f, indent=1)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
