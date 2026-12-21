"""
Market Compass - daily data pull (v2).

Runs on GitHub Actions every weekday morning and writes data.json, which the
Claude morning brief reads instead of searching the web for every number.

What v2 changes compared with v1
  * Never loses data: if a source fails, the last good value from the previous
    data.json is kept and marked "stale" with its own date, instead of the
    whole section disappearing.
  * Retries with back-off on every network call, and tells a holiday (file not
    found) apart from a block or timeout, so a blocked NSE day is never
    silently reported as "the last session".
  * Much faster: one batched Yahoo download for every ticker (instead of ~70
    one-by-one calls), and NSE files fetched in parallel.
  * A "health" block at the top of data.json says, per section, ok / partial /
    stale / failed and the as-of date, so the brief can trust it at a glance.
  * Sanity checks flag implausible moves under "warnings" (values are kept).
  * New: FII/DII daily cash flows (NSE), Treasury month-end history,
    US Treasury fallback across year boundaries, CNY/INR always derived.
  * Atomic write: data.json is replaced only by a complete, valid file.
  * `python fetch.py --check` exits 1 if a critical section is stale, so the
    workflow goes red and GitHub e-mails you.

Output keys used by v1 are all kept with the same shape.

v3 (India 5 valuations and India 6 sector map read one consistent NSE source)
  * Nifty Microcap 250 added to the NSE pull (close, move, P/E), optional so a
    missing row is a warning, not an error.
  * india.history: a rolling ~25-month daily record from NSE's own
    ind_close_all files - closes for the Nifty 50, Midcap 150, Smallcap 250,
    Microcap 250 and all 16 sector indices, and P/E for the four valuation
    indices. Kept across runs, newest session appended each morning, older gaps
    backfilled from NSE's archive (HISTORY_BACKFILL files per run, default 120),
    NSE holidays remembered so they are never re-requested.
  * india.valuation: per valuation index - last P/E and close, the previous
    session's, the day's price / P/E / implied trailing-earnings change, and the
    median of the daily P/E over the last 12 months (only once that year of
    history is complete).

v4 (December 2026: last-close discipline and fewer hand refreshes in the brief)
  * Timing: a run at ~03:11 IST, after the US close, is now the main run. A file
    only counts as "fresh" if it was written after 02:45 IST, the US session it
    holds is complete and the Treasury curve has that session - so a manual run
    in the middle of the US day can no longer make the morning runs skip.
  * Session guard: a bar dated today is dropped if that market has not closed
    yet (Tokyo, Seoul, Taipei, Shanghai, Frankfurt, Mumbai, New York each by
    their own clock), so an open Asian market never shows up as a "close".
  * Trading-day check: every global index is compared with the session that
    should exist by now; a lagging one is re-fetched once and, if still behind,
    marked stale with the reason. No lower-grade source is substituted.
  * gold_silver_spot: LBMA Gold and Silver Price (the official benchmarks).
  * cpi.us: headline, core, 17 BLS categories and the income-fifth split, from
    the BLS API. cpi.calendar: the month each country should have published by
    now, so the brief knows when India / China / Germany are overdue.
  * market_caps + india_world_share: each country's last official total scaled
    daily by its index and currency.
  * ytd: every index's year-to-date move, local and in dollars.
  * relative_daily: a year of daily closes and FX for the six-country chart.
  * hard_assets_weekly: five years of Friday closes for GLD, SLV, PPLT, PALL,
    BNO, CPER, DBC and USD/INR; diamonds (BLS IR42100 via FRED) monthly.
  * ai_market_caps gain ret_3m_pct / ret_12m_pct for the movers table.

v4.3 (21 Dec 2026: nothing carried silently, settlement prices, long P/E medians)
  * Repeated closes: an index, FX rate or commodity whose close equals the
    previous session's (within 0.0005%) is marked stale - on 18 Dec 2026 the
    feed returned Thursday's USD/INR as Friday's and nothing flagged it.
  * needs_fallback (top level): one list of every value the brief must take from
    a dated closing report instead of this file - stale items, and values that
    spinr_history / relative_daily carried forward for a market whose close had
    not arrived (Friday 18 Dec's Sensex was carried from Thursday unmarked).
  * Commodities: close = the price at the exchange's settlement time (5-minute
    bars), not whatever traded when the job ran. 17 Dec 2026's WTI went out as
    $80.62 (an evening-session price) against a $81.51 settlement.
  * pe_long.json: ten years of NSE daily P/E for the five valuation indices,
    built from NSE's own ind_close_all files (PE_LONG_BACKFILL files per run,
    default 250; a manual run with 3000 fills it in one go). india.valuation
    gains pe_5y_median / pe_10y_median and *_complete flags, so the brief no
    longer needs IndexPE.
  * CORP_ACTIONS: holdings' 3- and 6-month base prices are divided by the split /
    bonus factor once the ex-date has passed (Bosch: 20 shares per share, record
    date 23 Dec 2026); data.json lists the actions under corporate_actions.
"""

import csv
import io
import json
import os
import random
import statistics
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time as dtime, timedelta, timezone
from zoneinfo import ZoneInfo

import pandas as pd
import requests
import yfinance as yf

# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------
OUT_FILE = os.environ.get("MC_OUT", "data.json")
IST = timezone(timedelta(hours=5, minutes=30))
NOW_IST = datetime.now(IST)
TODAY = NOW_IST.date()

# Before 19:00 IST the NSE files for today are not final, so the newest session
# we look for is yesterday. Run it in the evening and it picks up today's.
NSE_SEARCH_FROM = TODAY if NOW_IST.hour >= 19 else TODAY - timedelta(days=1)

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36",
      "Accept": "*/*", "Accept-Language": "en-US,en;q=0.9"}

NSE_INDICES = ["Nifty 50", "Nifty Next 50", "Nifty Bank", "NIFTY Midcap 100", "NIFTY Midcap 150",
               "NIFTY Smallcap 100", "NIFTY Smallcap 250", "India VIX",
               "Nifty IT", "Nifty Media", "Nifty Pharma", "Nifty Private Bank",
               "Nifty Healthcare Index", "Nifty Auto", "Nifty PSU Bank",
               "Nifty Metal", "Nifty Financial Services", "Nifty Consumer Durables",
               "Nifty Infrastructure", "Nifty FMCG", "Nifty Oil & Gas",
               "Nifty Energy", "Nifty Realty", "Nifty Microcap 250"]
OPTIONAL_INDICES = {"Nifty Microcap 250"}  # missing row = warning, not error
HOLDINGS = ["INDHOTEL", "EXIDEIND", "BOSCHLTD", "BAJAJ-AUTO"]
YEAR_HL_WANT = {"NIFTY 50", "NIFTY NEXT 50", "NIFTY BANK", "NIFTY MIDCAP 100", "NIFTY MIDCAP 150",
                "NIFTY SMALLCAP 100", "NIFTY SMALLCAP 250", "INDIA VIX"}

GLOBAL_INDICES = {"S&P 500": "^GSPC", "Nikkei 225": "^N225", "KOSPI": "^KS11",
                  "TAIEX": "^TWII", "Shanghai Composite": "000001.SS",
                  "DAX": "^GDAXI", "Sensex": "^BSESN"}
FX = {"USD/INR": "INR=X", "EUR/INR": "EURINR=X", "GBP/INR": "GBPINR=X",
      "JPY/INR": "JPYINR=X", "USD/JPY": "JPY=X", "USD/KRW": "KRW=X",
      "USD/TWD": "TWD=X", "USD/CNY": "CNY=X", "EUR/USD": "EURUSD=X"}
COMMODITIES = {"Brent": "BZ=F", "WTI": "CL=F", "Gold": "GC=F", "Silver": "SI=F",
               "Copper": "HG=F", "Henry Hub gas": "NG=F", "Soybean oil": "ZL=F"}
AI = {"Nvidia": "NVDA", "Broadcom": "AVGO", "AMD": "AMD", "Arm": "ARM", "Marvell": "MRVL",
      "Qualcomm": "QCOM", "TSMC": "TSM", "Samsung Electronics": "005930.KS", "Intel": "INTC",
      "Micron": "MU", "SK Hynix": "000660.KS", "ASML": "ASML", "Lam Research": "LRCX",
      "Applied Materials": "AMAT", "KLA": "KLAC", "Cadence": "CDNS", "Synopsys": "SNPS",
      "Arista Networks": "ANET", "Vertiv": "VRT", "Alphabet": "GOOGL", "Microsoft": "MSFT",
      "Amazon": "AMZN", "Meta": "META", "Oracle": "ORCL", "Alibaba": "BABA", "CoreWeave": "CRWV"}
# ---- India history (India 5 valuations, India 6 sector momentum map) ----
SECTORS = ["Nifty IT", "Nifty Media", "Nifty Pharma", "Nifty Private Bank",
           "Nifty Healthcare Index", "Nifty Auto", "Nifty PSU Bank", "Nifty Metal",
           "Nifty Financial Services", "Nifty Consumer Durables", "Nifty Infrastructure",
           "Nifty FMCG", "Nifty Oil & Gas", "Nifty Energy", "Nifty Realty", "Nifty Bank"]
VALUATION_INDICES = ["Nifty 50", "NIFTY Midcap 150", "NIFTY Smallcap 250", "Nifty Microcap 250",
                     "Nifty Next 50"]
# v4.2: series added after the history began; sessions where they are missing are re-read
# from NSE's archive (within the HISTORY_BACKFILL cap) until the 25-month window is full.
NEW_HIST_SERIES = ["Nifty Next 50"]
HIST_CLOSE = VALUATION_INDICES + SECTORS
HIST_MONTHS = 25          # the 1-year sector replay needs two years of closes
HIST_BACKFILL = int(os.environ.get("HISTORY_BACKFILL", "120") or 120)
RAW_ROWS = {}             # date -> parsed ind_close rows fetched this run

YIELDS_YAHOO = {"3M": "^IRX", "5Y": "^FVX", "10Y": "^TNX", "30Y": "^TYX"}
INDIA_FALLBACK = {"Nifty 50": "^NSEI", "Nifty Bank": "^NSEBANK", "India VIX": "^INDIAVIX"}

# ---- v4: market clocks (local close time + 20 minutes before a bar counts) ----
MARKET_CLOCK = {"US": ("America/New_York", 16, 0), "FUT": ("America/New_York", 15, 0),
                "JP": ("Asia/Tokyo", 15, 30), "KR": ("Asia/Seoul", 15, 30),
                "TW": ("Asia/Taipei", 13, 30), "CN": ("Asia/Shanghai", 15, 0),
                "DE": ("Europe/Berlin", 17, 30), "IN": ("Asia/Kolkata", 15, 30)}
CLOSE_BUFFER_MIN = 20
EXTRA_INDICES = {"Shenzhen Component": "399001.SZ", "TOPIX (via 1306.T ETF)": "1306.T"}

# ---- v4: market-cap bases (last official totals; scaled daily) ----
# value, unit, base date, index ticker, fx ticker (None = USD), fx convention
MCAP_BASES = {
    "United States": [(76.03, "USD tn", "2026-07-31", "^GSPC", None)],
    "China": [(68.20, "CNY tn", "2026-09-30", "000001.SS", "CNY=X"),
              (41.72, "CNY tn", "2026-10-08", "399001.SZ", "CNY=X")],
    "Japan": [(1392.35, "JPY tn", "2026-10-08", "1306.T", "JPY=X")],
    "Taiwan": [(161.36, "TWD tn", "2026-10-08", "^TWII", "TWD=X"), (0.29, "USD tn", None, None, None)],
    "India": [(460.97, "INR tn", "2026-10-08", "^BSESN", "INR=X")],
    "South Korea": [(4.04, "USD tn@base", "2026-07-31", "^KS11", "KRW=X")],
    "Germany": [(2.86, "USD tn@base", "2026-07-31", "^GDAXI", "EURUSD=X")],
}
MCAP_NOTE = ("Last official exchange totals (WFE July 2026 for US, Korea, Germany; SSE 30 Sep, "
             "SZSE / TSE / TWSE / BSE 8 Oct 2026) scaled by each main index and currency to the "
             "latest close. Japan uses the TOPIX ETF 1306.T as the TOPIX proxy. Update a base "
             "when a newer official total is published.")
WORLD_MCAP_USD_TN = (167.4, "WFE world total, latest monthly figure used by the brief")

HA_TICKERS = {"Gold": "GLD", "Silver": "SLV", "Platinum": "PPLT", "Palladium": "PALL",
              "Brent": "BNO", "WTI": "USO", "Copper": "CPER", "Broad": "DBC", "INR": "INR=X"}
REL_INDICES = {"US": "^GSPC", "India": "^BSESN", "Japan": "^N225", "Taiwan": "^TWII",
               "South Korea": "^KS11", "Germany": "^GDAXI", "China": "000001.SS"}
REL_FX = {"INR": "INR=X", "CNY": "CNY=X", "JPY": "JPY=X", "TWD": "TWD=X", "KRW": "KRW=X",
          "EUR": "EURUSD=X"}

# ---- v4: CPI ----
BLS_SERIES = {"all_items": "CUUR0000SA0", "core": "CUUR0000SA0L1E", "food": "CUUR0000SAF1",
              "shelter": "CUUR0000SAH1", "energy_services": "CUUR0000SEHF",
              "fuel_oil_other": "CUUR0000SEHE", "motor_fuel": "CUUR0000SETB",
              "gasoline": "CUUR0000SETB01", "new_vehicles": "CUUR0000SETA01",
              "used_vehicles": "CUUR0000SETA02", "transport_services": "CUUR0000SAS4",
              "medical_commodities": "CUUR0000SAM1", "medical_services": "CUUR0000SAM2",
              "recreation_commodities": "CUUR0000SARC", "recreation_services": "CUUR0000SARS",
              "educ_comm_commodities": "CUUR0000SAEC", "educ_comm_services": "CUUR0000SAES",
              "airline_fares": "CUUR0000SETG01", "jewelry": "CUUR0000SEAG02"}
# BLS relative importance (Oct 2026) used to build the six spending groups
BLS_GROUPS = {"food": [("food", 13.480)],
              "housing": [("shelter", 35.232), ("energy_services", 3.221), ("fuel_oil_other", 0.196)],
              "transport": [("motor_fuel", 4.185), ("new_vehicles", 3.726), ("used_vehicles", 2.613),
                            ("transport_services", 6.338)],
              "medical": [("medical_commodities", 1.383), ("medical_services", 6.819)],
              "educ_comm": [("educ_comm_commodities", 0.790), ("educ_comm_services", 4.998)],
              "recreation": [("recreation_commodities", 1.938), ("recreation_services", 3.145)]}
# share of spending, lowest vs highest income fifth (BLS Monthly Labor Review 2024, 2021 data)
QUINTILE_SHARES = {"low": {"food": 15.6, "housing": 46.8, "transport": 13.0, "medical": 7.7,
                           "educ_comm": 6.1, "recreation": 4.6},
                   "high": {"food": 13.2, "housing": 43.6, "transport": 16.2, "medical": 7.8,
                            "educ_comm": 7.2, "recreation": 6.8}}
# day of the following month by which each official CPI is normally out
CPI_CALENDAR = {"United States": (15, "BLS", "https://www.bls.gov/cpi/"),
                "India": (13, "MoSPI (with rural / urban split)", "https://www.mospi.gov.in/"),
                "China": (11, "NBS (with urban / rural split)", "https://www.stats.gov.cn/english/"),
                "Germany": (13, "Destatis final; IMK household rates ~5 weeks after month-end",
                            "https://www.destatis.de/EN/Themes/Economy/Prices/Consumer-Price-Index/")}

# ---- v4.3 ----
# a close within this fraction of the previous session's counts as a repeat (stale carry)
REPEAT_TOL = 5e-6
# official settlement time (New York) per futures contract
SETTLE_ET = {"CL=F": (14, 30), "BZ=F": (14, 30), "NG=F": (14, 30), "GC=F": (13, 30),
             "SI=F": (13, 25), "HG=F": (13, 0), "ZL=F": (14, 15)}
# splits / bonuses for HOLDINGS: symbol -> [(ex-date, price factor, description)]
CORP_ACTIONS = {"BOSCHLTD": [("2026-12-23", 20.0, "1-for-5 split then 3-for-1 bonus: 20 shares "
                                                   "per share held (record date 23 Dec 2026)")]}
PE_LONG_FILE = os.environ.get("MC_PE_LONG", "pe_long.json")
PE_LONG_YEARS = 10
PE_LONG_BACKFILL = int(os.environ.get("PE_LONG_BACKFILL", "250") or 250)
PE_LONG_MIN_COVER = 0.97   # share of expected sessions needed before a median is published

# Sections that must be fresh for `--check` to pass.
CRITICAL = ["india", "global_indices", "fx", "spinr_history"]

# Daily moves above these are flagged under "warnings" (value is still kept).
MOVE_LIMIT = {"index": 12, "fx": 6, "commodity": 15, "stock": 35}

# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------
out = {"generated_at_ist": NOW_IST.strftime("%Y-%m-%d %H:%M"),
       "script_version": 4.3, "errors": [], "warnings": []}
T0 = time.time()


def err(where, e):
    msg = f"{where}: {type(e).__name__}: {str(e)[:200]}"
    out["errors"].append(msg)
    print("  ERROR", msg, flush=True)


def warn(msg):
    out["warnings"].append(msg)
    print("  WARN ", msg, flush=True)


def r2(x, n=2):
    try:
        if x is None or pd.isna(x):
            return None
        return round(float(x), n)
    except Exception:
        return None


def num(v):
    try:
        s = str(v).replace(",", "").strip()
        if s in ("", "-", "NA", "N/A", "nan"):
            return None
        return float(s)
    except Exception:
        return None


def pct(a, b):
    return r2((a / b - 1) * 100) if a and b else None


def log(msg):
    print(f"[{time.time() - T0:5.1f}s] {msg}", flush=True)


class NotFound(Exception):
    """The server answered 404: the file does not exist (holiday / not yet out)."""


def http_get(url, session=None, tries=4, timeout=(10, 40), backoff=2.0):
    """GET with retries and jittered exponential back-off.
    404 raises NotFound at once (no point retrying). Everything else retries."""
    s = session or requests
    last = None
    for i in range(tries):
        try:
            r = s.get(url, headers=UA, timeout=timeout)
            if r.status_code == 404:
                raise NotFound(url)
            r.raise_for_status()
            if not r.content:
                raise RuntimeError("empty response")
            return r
        except NotFound:
            raise
        except Exception as e:  # timeouts, 403/429/5xx, resets
            last = e
            if i < tries - 1:
                time.sleep(backoff * (2 ** i) + random.uniform(0, 1))
    raise last


def load_previous():
    try:
        with open(OUT_FILE, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}


PREV = load_previous()


def months_back(d, m):
    y, mo = d.year, d.month - m
    while mo <= 0:
        mo += 12
        y -= 1
    for day in (d.day, 30, 29, 28):
        try:
            return date(y, mo, day)
        except ValueError:
            continue


# --------------------------------------------------------------------------
# NSE
# --------------------------------------------------------------------------
nse = requests.Session()
nse.headers.update(UA)

NSE_HOSTS = ["https://nsearchives.nseindia.com", "https://archives.nseindia.com"]


def nse_archive(path):
    """Try the main archive host, then the old mirror. 404 on all = NotFound."""
    nf, last = 0, None
    for host in NSE_HOSTS:
        try:
            return http_get(host + path, session=nse, tries=3).text
        except NotFound:
            nf += 1
        except Exception as e:
            last = e
    if nf == len(NSE_HOSTS):
        raise NotFound(path)
    raise last


def ind_close(d):
    txt = nse_archive(f"/content/indices/ind_close_all_{d:%d%m%Y}.csv")
    rows = {}
    for row in csv.DictReader(io.StringIO(txt)):
        row = {(k or "").strip(): (v or "").strip() for k, v in row.items()}
        if row.get("Index Name"):
            rows[row["Index Name"].lower()] = row
    if len(rows) < 20:
        raise RuntimeError(f"ind_close file for {d} looks truncated ({len(rows)} rows)")
    return rows


def bhav(d):
    txt = nse_archive(f"/products/content/sec_bhavdata_full_{d:%d%m%Y}.csv")
    res = {}
    for row in csv.DictReader(io.StringIO(txt)):
        row = {(k or "").strip(): (v or "").strip() for k, v in row.items()}
        if row.get("SERIES") == "EQ":
            c = num(row.get("CLOSE_PRICE"))
            if c:
                res[row["SYMBOL"]] = c
    if len(res) < 500:
        raise RuntimeError(f"bhavcopy for {d} looks truncated ({len(res)} rows)")
    return res


def latest_file(fn, d, max_back=10, strict=True):
    """Newest weekday <= d whose file exists. A day counts as a holiday only if
    NSE answered 404. If a newer day failed for another reason (block, timeout)
    and strict=True, raise instead of quietly returning an older session."""
    blocked = []
    for i in range(max_back + 1):
        day = d - timedelta(days=i)
        if day.weekday() >= 5:
            continue
        try:
            return day, fn(day)
        except NotFound:
            continue
        except Exception as e:
            blocked.append(f"{day}: {type(e).__name__}")
            if strict:
                raise RuntimeError(f"NSE unreachable for {day} ({e}); refusing to fall back "
                                   f"to an older session") from e
    raise RuntimeError(f"no NSE file on or before {d}; blocked: {blocked}")


def ca_factor(sym, price_date, ref_date):
    """v4.3. Factor to divide a price dated price_date by, so it is on the same share
    basis as ref_date (1.0 unless an ex-date falls in (price_date, ref_date])."""
    f = 1.0
    for ex, k, _ in CORP_ACTIONS.get(sym, []):
        if price_date < ex <= ref_date:
            f *= k
    return f


def fetch_nse_core():
    india = {}
    end_d, end_rows = latest_file(ind_close, NSE_SEARCH_FROM)
    log(f"NSE last session {end_d}")
    t3, t6 = months_back(end_d, 3), months_back(end_d, 6)
    with ThreadPoolExecutor(5) as ex:
        f_m3 = ex.submit(latest_file, ind_close, t3, 10, False)
        f_m6 = ex.submit(latest_file, ind_close, t6, 10, False)
        f_b0 = ex.submit(latest_file, bhav, end_d, 0)
        f_b3 = ex.submit(latest_file, bhav, t3, 10, False)
        f_b6 = ex.submit(latest_file, bhav, t6, 10, False)
        m3_d, m3_rows = f_m3.result()
        m6_d, m6_rows = f_m6.result()

        india["session"] = end_d.isoformat()
        india["window_3m_start"] = m3_d.isoformat()
        india["window_6m_start"] = m6_d.isoformat()
        idx = {}
        for name in NSE_INDICES:
            k = name.lower()
            row = end_rows.get(k)
            if not row:
                if name in OPTIONAL_INDICES:
                    warn(f"NSE file has no row for {name}")
                else:
                    out["errors"].append(f"NSE file has no row for {name}")
                continue
            c = num(row.get("Closing Index Value"))
            c3 = num(m3_rows.get(k, {}).get("Closing Index Value"))
            c6 = num(m6_rows.get(k, {}).get("Closing Index Value"))
            idx[name] = {
                "close": c, "pts_chg": num(row.get("Points Change")),
                "pct_chg": num(row.get("Change(%)")),
                "high": num(row.get("High Index Value")), "low": num(row.get("Low Index Value")),
                "pe": num(row.get("P/E")), "pb": num(row.get("P/B")),
                "close_3m_ago": c3, "close_6m_ago": c6,
                "ret_3m_pct": pct(c, c3), "ret_prev_3m_pct": pct(c3, c6),
            }
            if idx[name]["pct_chg"] is not None and abs(idx[name]["pct_chg"]) > MOVE_LIMIT["index"] \
                    and name != "India VIX":
                warn(f"NSE {name} moved {idx[name]['pct_chg']}% on {end_d} - check")
        india["indices"] = idx
        india["source"] = "NSE ind_close_all files"
        RAW_ROWS.update({end_d: end_rows, m3_d: m3_rows, m6_d: m6_rows})

        try:
            _, b0 = f_b0.result()
            d3, b3 = f_b3.result()
            d6, b6 = f_b6.result()
            hold = {}
            for s in HOLDINGS:
                c, c3, c6 = b0.get(s), b3.get(s), b6.get(s)
                if c is None:
                    out["errors"].append(f"bhavcopy {end_d} has no EQ row for {s}")
                # v4.3: put old prices on today's share basis after a split / bonus
                f3 = ca_factor(s, d3.isoformat(), end_d.isoformat())
                f6 = ca_factor(s, d6.isoformat(), end_d.isoformat())
                c3 = r2(c3 / f3, 2) if c3 and f3 != 1 else c3
                c6 = r2(c6 / f6, 2) if c6 and f6 != 1 else c6
                hold[s] = {"close": c, "close_3m_ago": c3, "close_6m_ago": c6,
                           "ret_3m_pct": pct(c, c3), "ret_6m_pct": pct(c, c6)}
                if f3 != 1 or f6 != 1:
                    hold[s]["adjusted_for"] = [a[2] for a in CORP_ACTIONS.get(s, [])
                                               if a[0] <= end_d.isoformat()]
            india["holdings"] = hold
            india["holdings_source"] = f"NSE bhavcopy {end_d}, {d3}, {d6}"
        except Exception as e:
            err("NSE bhavcopy", e)
    return india


def _hist_row(rows):
    closes = {n: num(rows.get(n.lower(), {}).get("Closing Index Value")) for n in HIST_CLOSE}
    pes = {n: num(rows.get(n.lower(), {}).get("P/E")) for n in VALUATION_INDICES}
    return closes, pes


def _weekdays(a, b):
    """ISO dates of weekdays in (a, b], newest first."""
    res, d = [], b
    while d > a:
        if d.weekday() < 5:
            res.append(d.isoformat())
        d -= timedelta(days=1)
    return res


def update_history(end_d):
    """Merge the previous file's history with this run's NSE rows, backfill gaps
    from NSE's archive, trim to HIST_MONTHS. Never drops a known session inside
    the window. Returns the history dict."""
    old = (PREV.get("india") or {}).get("history") or {}
    start = months_back(end_d, HIST_MONTHS)
    s_iso = start.isoformat()
    rows = {}
    for i, d in enumerate(old.get("dates") or []):
        if d < s_iso:
            continue
        c = {n: ((old.get("close") or {}).get(n) or [])[i:i + 1] for n in HIST_CLOSE}
        p = {n: ((old.get("pe") or {}).get(n) or [])[i:i + 1] for n in VALUATION_INDICES}
        rows[d] = ({n: (v[0] if v else None) for n, v in c.items()},
                   {n: (v[0] if v else None) for n, v in p.items()})
    holidays = {d for d in (old.get("holidays") or []) if d >= s_iso}
    for d, r in RAW_ROWS.items():
        if d >= start:
            rows[d.isoformat()] = _hist_row(r)

    want = [d for d in _weekdays(start, end_d) if d not in rows and d not in holidays]
    # v4.2: re-read old sessions that predate a newly added series (newest first)
    refill = [d for d in sorted(rows, reverse=True)
              if any(rows[d][0].get(n) is None for n in NEW_HIST_SERIES)]
    want += [d for d in refill if d not in want]
    todo = [date.fromisoformat(d) for d in want[:HIST_BACKFILL]]
    fetched = failed = 0

    def one(day):
        try:
            return day, ind_close(day), None
        except NotFound:
            return day, None, "404"
        except Exception as e:
            return day, None, type(e).__name__

    if todo:
        log(f"history: backfilling {len(todo)} of {len(want)} missing NSE sessions")
        with ThreadPoolExecutor(6) as ex:
            for day, r, e in ex.map(one, todo):
                if r:
                    rows[day.isoformat()] = _hist_row(r)
                    fetched += 1
                elif e == "404":
                    holidays.add(day.isoformat())
                else:
                    failed += 1
    dates = sorted(rows)
    missing = [d for d in _weekdays(start, end_d) if d not in rows and d not in holidays]
    if failed:
        warn(f"history: {failed} NSE archive file(s) could not be fetched; retried next run")
    return {"dates": dates,
            "close": {n: [rows[d][0].get(n) for d in dates] for n in HIST_CLOSE},
            "pe": {n: [rows[d][1].get(n) for d in dates] for n in VALUATION_INDICES},
            "holidays": sorted(holidays),
            "window_start": s_iso,
            "missing_sessions": len(missing),
            "backfilled_this_run": fetched,
            "source": "NSE ind_close_all daily files (closing value, P/E)"}


def build_valuation(hist):
    """Per valuation index: last and previous session's P/E and close, the day's
    split into price and implied trailing earnings, and the 1-year median of the
    daily P/E once the last 12 months of history are complete."""
    dates = hist.get("dates") or []
    if not dates:
        return {}
    last_d = date.fromisoformat(dates[-1])
    one_y = months_back(last_d, 12).isoformat()
    holidays = set(hist.get("holidays") or [])
    gap = [d for d in _weekdays(date.fromisoformat(one_y), last_d)
           if d not in set(dates) and d not in holidays]
    complete = dates[0] <= one_y and len(gap) <= 3   # tolerate a few unfetchable days
    res = {}
    for n in VALUATION_INDICES:
        pe, cl = hist["pe"].get(n) or [], hist["close"].get(n) or []
        idx = [i for i, v in enumerate(pe) if v is not None]
        if not idx:
            continue
        i1 = idx[-1]
        i0 = idx[-2] if len(idx) > 1 else None
        yr = [pe[i] for i in idx if dates[i] > one_y]
        r = {"date": dates[i1], "pe": pe[i1], "close": cl[i1] if i1 < len(cl) else None,
             "prev_date": dates[i0] if i0 is not None else None,
             "pe_prev": pe[i0] if i0 is not None else None,
             "close_prev": cl[i0] if i0 is not None and i0 < len(cl) else None,
             "pe_1y_median": r2(statistics.median(yr)) if complete and yr else None,
             "pe_1y_sessions": len(yr), "pe_1y_complete": complete, "pe_1y_missing_sessions": len(gap),
             "pe_1y_window": [one_y, dates[i1]]}
        if r["pe_prev"] and r["pe"]:
            r["pe_chg_pct"] = pct(r["pe"], r["pe_prev"])
            if r["close"] and r["close_prev"]:
                pr = r["close"] / r["close_prev"] - 1
                pc = r["pe"] / r["pe_prev"] - 1
                r["price_chg_pct"] = r2(pr * 100)
                r["implied_trailing_eps_chg_pct"] = r2(((1 + pr) / (1 + pc) - 1) * 100)
        res[n] = r
    return res


def nse_api_session():
    """NSE's JSON API needs cookies from the home page first."""
    s = requests.Session()
    s.headers.update({**UA, "Referer": "https://www.nseindia.com/"})
    for u in ("https://www.nseindia.com", "https://www.nseindia.com/market-data/live-market-indices"):
        try:
            s.get(u, timeout=(10, 20))
        except Exception:
            pass
    return s


def nse_api(s, path):
    return http_get("https://www.nseindia.com" + path, session=s, tries=3).json()


def fetch_nse_api():
    """52-week range and FII/DII flows. Both best-effort."""
    res = {}
    s = nse_api_session()
    try:
        j = nse_api(s, "/api/allIndices")
        res["year_high_low"] = {d["index"]: {"yearHigh": d.get("yearHigh"),
                                             "yearLow": d.get("yearLow"), "last": d.get("last")}
                                for d in j.get("data", []) if d.get("index") in YEAR_HL_WANT}
        if not res["year_high_low"]:
            raise RuntimeError("allIndices returned no matching rows")
    except Exception as e:
        err("NSE allIndices (52-week range)", e)
    try:
        j = nse_api(s, "/api/fiidiiTradeReact")
        rows = j if isinstance(j, list) else j.get("data", [])
        flows = {}
        for r in rows:
            cat = str(r.get("category", "")).upper()
            key = "FII" if ("FII" in cat or "FPI" in cat) else ("DII" if "DII" in cat else None)
            if not key:
                continue
            d = r.get("date")
            try:
                d = datetime.strptime(d, "%d-%b-%Y").date().isoformat()
            except Exception:
                pass
            flows[key] = {"date": d, "buy_cr": num(r.get("buyValue")),
                          "sell_cr": num(r.get("sellValue")), "net_cr": num(r.get("netValue"))}
        if not flows:
            raise RuntimeError("fiidiiTradeReact returned no FII/DII rows")
        flows["source"] = "NSE fiidiiTradeReact (provisional, NSE+BSE+MSEI cash market, Rs crore)"
        res["fii_dii"] = flows
    except Exception as e:
        err("NSE FII/DII flows", e)
    return res


# --------------------------------------------------------------------------
# Yahoo Finance: one batched download, then per-ticker retries for gaps
# --------------------------------------------------------------------------
def _prev_weekday(ts):
    d = ts - pd.Timedelta(days=1)
    while d.weekday() >= 5:
        d -= pd.Timedelta(days=1)
    return d


def clean(ticker, h):
    """Same conventions as v1: drop empty bars, shift FX bars to the previous
    weekday (Yahoo stamps them a day late), drop weekend ticks."""
    if h is None or len(h) == 0 or "Close" not in h:
        raise RuntimeError("no data")
    h = h.dropna(subset=["Close"]).copy()
    if getattr(h.index, "tz", None) is not None:
        h.index = h.index.tz_localize(None)
    h.index = pd.DatetimeIndex(h.index).normalize()
    if ticker.endswith("=X"):
        h.index = pd.DatetimeIndex([_prev_weekday(t) for t in h.index])
        h = h[~h.index.duplicated(keep="last")]
    h = h[[d.weekday() < 5 for d in h.index]]
    h = h[~h.index.duplicated(keep="last")].sort_index()
    if h.empty:
        raise RuntimeError("no data")
    return h


def market_of(t):
    if t.endswith("=X"):
        return None                      # FX: keep v1's day-shift convention
    if t.endswith("=F"):
        return "FUT"
    if t in ("^N225",) or t.endswith(".T"):
        return "JP"
    if t in ("^KS11",) or t.endswith(".KS"):
        return "KR"
    if t in ("^TWII",) or t.endswith(".TW"):
        return "TW"
    if t.endswith(".SS") or t.endswith(".SZ"):
        return "CN"
    if t in ("^GDAXI",) or t.endswith(".DE"):
        return "DE"
    if t in ("^BSESN", "^NSEI", "^NSEBANK", "^INDIAVIX") or t.endswith(".NS"):
        return "IN"
    return "US"


def _close_passed(mkt, local_now):
    tz, hh, mm = MARKET_CLOCK[mkt]
    cl = datetime.combine(local_now.date(), dtime(hh, mm), ZoneInfo(tz)) + timedelta(minutes=CLOSE_BUFFER_MIN)
    return local_now >= cl


def expected_session(mkt, now=None):
    """Newest weekday (market-local date) whose close has already passed."""
    tz = MARKET_CLOCK[mkt][0]
    local_now = (now or datetime.now(timezone.utc)).astimezone(ZoneInfo(tz))
    d = local_now.date()
    if not _close_passed(mkt, local_now):
        d -= timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


DROPPED = []


def drop_incomplete(t, h, now=None):
    """Drop today's bar if that market has not closed yet (it is an intraday price)."""
    mkt = market_of(t)
    if mkt is None or h is None or len(h) == 0:
        return h
    tz = MARKET_CLOCK[mkt][0]
    local_now = (now or datetime.now(timezone.utc)).astimezone(ZoneInfo(tz))
    last = h.index[-1].date()
    if last >= local_now.date() and not _close_passed(mkt, local_now):
        DROPPED.append(f"{t} {last}")
        h = h.iloc[:-1]
        if len(h) == 0:
            raise RuntimeError("only an incomplete session")
    return h


def yahoo_batch(tickers, period="13mo"):
    """Returns {ticker: DataFrame}. Missing tickers are retried one by one."""
    data = {}
    for attempt in range(3):
        todo = [t for t in tickers if t not in data]
        if not todo:
            break
        try:
            raw = yf.download(todo, period=period, interval="1d", group_by="ticker",
                              auto_adjust=False, threads=True, progress=False, timeout=30)
            for t in todo:
                try:
                    sub = raw[t] if isinstance(raw.columns, pd.MultiIndex) else raw
                    data[t] = drop_incomplete(t, clean(t, sub))
                except Exception:
                    pass
        except Exception as e:
            log(f"batch download attempt {attempt + 1} failed: {e}")
        if len(data) < len(tickers):
            time.sleep(3 * (attempt + 1))
    # one-by-one for anything still missing - unless Yahoo returned nothing at
    # all (it is down or blocking us; per-ticker retries would only burn minutes)
    missing = [t for t in tickers if t not in data]
    if not data:
        log("Yahoo returned no data at all; skipping per-ticker retries")
        return data
    for t in missing:
        for i in range(3):
            try:
                data[t] = drop_incomplete(t, clean(t, yf.Ticker(t).history(period=period, auto_adjust=False)))
                break
            except Exception:
                time.sleep(2 * (i + 1))
    return data


def last_two(h):
    last, prev = h.iloc[-1], h.iloc[-2]
    return {"close": r2(last["Close"], 4), "date": h.index[-1].date().isoformat(),
            "prev_close": r2(prev["Close"], 4), "pct_chg": pct(last["Close"], prev["Close"])}


def with_52w(h):
    d = last_two(h)
    cut = h.index[-1] - pd.Timedelta(days=365)
    y = h[h.index > cut]["Close"]
    d["low_52w_close"], d["high_52w_close"] = r2(y.min(), 4), r2(y.max(), 4)
    return d


def build(group, items, Y, fn, kind):
    res = {}
    for label, t in items.items():
        try:
            if t not in Y:
                raise RuntimeError("no data from Yahoo after retries")
            res[label] = {"ticker": t, **fn(Y[t])}
            # v4.3: a close identical to the previous session's is a carried value
            c0, c1 = res[label].get("prev_close"), res[label].get("close")
            if c0 and c1 and abs(c1 / c0 - 1) < REPEAT_TOL:
                res[label]["stale"] = True
                res[label]["stale_reason"] = (f"close {c1} repeats the previous session's "
                                              f"{c0}: the feed probably carried the old value")
                warn(f"{group} {label}: close repeats the previous session ({c1})")
            pc = res[label].get("pct_chg")
            if pc is not None and abs(pc) > MOVE_LIMIT[kind]:
                warn(f"{group} {label} moved {pc}% - check")
            age = (TODAY - date.fromisoformat(res[label]["date"])).days
            if age > 6:
                warn(f"{group} {label} last bar is {age} days old ({res[label]['date']})")
        except Exception as e:
            err(f"{group} {label} ({t})", e)
    return res


def shares_outstanding(tickers):
    """Shares per ticker via fast_info, in parallel. Missing ones are None."""
    def one(t):
        for i in range(2):
            try:
                fi = yf.Ticker(t).fast_info
                # marketCap / lastPrice first: identical basis to v1's market caps
                cap, px = fi.get("marketCap"), fi.get("lastPrice")
                if cap and px:
                    return t, float(cap) / float(px), None
                sh = fi.get("shares")
                if sh:
                    return t, float(sh), None
            except Exception:
                time.sleep(1 + i)
        return t, None, None
    with ThreadPoolExecutor(8) as ex:
        return {t: sh for t, sh, _ in ex.map(one, tickers)}


# --------------------------------------------------------------------------
# US Treasury par yield curve
# --------------------------------------------------------------------------
def treasury_year(y):
    url = ("https://home.treasury.gov/resource-center/data-chart-center/interest-rates/"
           f"daily-treasury-rates.csv/{y}/all?type=daily_treasury_yield_curve"
           f"&field_tdr_date_value={y}&page&_format=csv")
    rows = list(csv.DictReader(io.StringIO(http_get(url).text)))
    res = []
    for r in rows:
        try:
            res.append({"date": datetime.strptime(r["Date"], "%m/%d/%Y").date().isoformat(),
                        "3M": num(r.get("3 Mo")), "5Y": num(r.get("5 Yr")),
                        "10Y": num(r.get("10 Yr")), "30Y": num(r.get("30 Yr"))})
        except Exception:
            continue
    return res


def fetch_treasury():
    years = [TODAY.year - 1, TODAY.year] if TODAY.year > 2025 else [2025]
    if 2025 not in years:
        years = [2025] + years  # the brief's chart starts in Jan 2025
    rows = []
    with ThreadPoolExecutor(len(years)) as ex:
        for part in ex.map(treasury_year, sorted(set(years))):
            rows += part
    rows = sorted({r["date"]: r for r in rows if r["10Y"] is not None}.values(),
                  key=lambda r: r["date"])
    if len(rows) < 2:
        raise RuntimeError("fewer than 2 Treasury rows")
    month_end = {}
    for r in rows:
        month_end[r["date"][:7]] = r  # last row of each month wins
    return {"latest": rows[-1], "previous": rows[-2],
            "month_ends": [month_end[k] for k in sorted(month_end) if k >= "2025-01"],
            "source": "US Treasury daily par yield curve"}


# --------------------------------------------------------------------------
# v4 additions
# --------------------------------------------------------------------------
def refresh_lagging(Y, items):
    """For each ticker whose last bar is older than the session that should exist,
    re-fetch once via a different Yahoo endpoint. Returns {ticker: (have, expected)}
    for those still behind (holiday or feed lag)."""
    behind = {}
    for t in items:
        mkt = market_of(t)
        if mkt is None or t not in Y:
            continue
        exp = expected_session(mkt)
        have = Y[t].index[-1].date()
        if have >= exp:
            continue
        try:
            new = drop_incomplete(t, clean(t, yf.Ticker(t).history(period="5d", auto_adjust=False)))
            merged = pd.concat([Y[t], new])
            Y[t] = merged[~merged.index.duplicated(keep="last")].sort_index()
            have = Y[t].index[-1].date()
        except Exception:
            pass
        if have < exp:
            behind[t] = (have.isoformat(), exp.isoformat())
    return behind


KEPT = []


def backfill_from_prev(Y):
    """v4.2. If the previous data.json already holds a newer close for a ticker than
    Yahoo returned this run (seen 17 Dec 2026: a run during Asian trading hours got
    15 Dec bars for Asian indices that the evening run had at 16 Dec), append that
    close to the ticker's history so every section built from Y stays on the newer
    session. Only completed closes from the previous run are carried; nothing is
    estimated."""
    seen = []
    for sec in ("global_indices", "fx", "commodities", "ai_market_caps"):
        for v in (PREV.get(sec) or {}).values():
            if isinstance(v, dict) and v.get("ticker") and v.get("date") and v.get("close"):
                seen.append((v["ticker"], v["date"], v["close"]))
    for c in (PREV.get("market_caps") or {}).values():
        for p in (c.get("parts") or []) if isinstance(c, dict) else []:
            if p.get("index") and p.get("index_date") and p.get("index_now"):
                seen.append((p["index"], p["index_date"], p["index_now"]))
    for t, d, close in seen:
        if t not in Y or Y[t] is None or len(Y[t]) == 0:
            continue
        last = Y[t].index[-1].date().isoformat()
        if d > last:
            row = Y[t].iloc[[-1]].copy()
            row.index = pd.DatetimeIndex([pd.Timestamp(d)])
            row["Close"] = float(close)
            Y[t] = pd.concat([Y[t], row]).sort_index()
            Y[t] = Y[t][~Y[t].index.duplicated(keep="last")]
            KEPT.append(f"{t} {d} (this run's feed ended {last})")
    if KEPT:
        warn("kept newer closes from the previous run: " + "; ".join(sorted(set(KEPT))))


def mark_behind(section, items, behind):
    for label, t in items.items():
        if t in behind and label in out.get(section, {}):
            have, exp = behind[t]
            out[section][label]["stale"] = True
            out[section][label]["stale_reason"] = (f"last close {have}, expected {exp}: market "
                                                   f"holiday or feed lag (no equally credible "
                                                   f"second source)")
            warn(f"{section} {label}: last close {have}, expected {exp}")


def _lbma(metal):
    j = http_get(f"https://prices.lbma.org.uk/json/{metal}.json", tries=3).json()
    rows = [(r["d"], r["v"][0]) for r in j if r.get("v") and r["v"][0]]
    rows.sort()
    (d1, v1), (d0, v0) = rows[-1], rows[-2]
    return {"close": r2(v1, 2), "date": d1, "prev_close": r2(v0, 2), "prev_date": d0,
            "pct_chg": pct(v1, v0)}


def fetch_spot():
    res = {}
    for label, metal, src in (("Gold", "gold_pm", "LBMA Gold Price PM, USD/oz"),
                              ("Silver", "silver", "LBMA Silver Price, USD/oz")):
        try:
            res[label] = {**_lbma(metal), "source": src}
        except Exception as e:
            err(f"LBMA {label}", e)
    return res


def fetch_bls_cpi():
    body = {"seriesid": list(BLS_SERIES.values()), "startyear": str(TODAY.year - 1),
            "endyear": str(TODAY.year)}
    key = os.environ.get("BLS_API_KEY")
    if key:
        body["registrationkey"] = key
    r = None
    for i in range(3):
        try:
            r = requests.post("https://api.bls.gov/publicAPI/v2/timeseries/data/", json=body,
                              headers={**UA, "Content-type": "application/json"}, timeout=(10, 60))
            r.raise_for_status()
            break
        except Exception:
            if i == 2:
                raise
            time.sleep(4 * (i + 1))
    j = r.json()
    if j.get("status") != "REQUEST_SUCCEEDED":
        raise RuntimeError(f"BLS: {j.get('status')} {j.get('message')}")
    idx = {}
    for sr in j["Results"]["series"]:
        name = {v: k for k, v in BLS_SERIES.items()}.get(sr["seriesID"])
        idx[name] = {f"{d['year']}-{d['period'][1:]}": num(d["value"])
                     for d in sr["data"] if d["period"].startswith("M") and d["period"] != "M13"}
    months = sorted(idx.get("all_items", {}))
    if not months:
        raise RuntimeError("BLS returned no all-items data")
    m = months[-1]
    y, mo = int(m[:4]), int(m[5:])
    m12 = f"{y - 1}-{mo:02d}"

    def yoy(k):
        a, b = (idx.get(k) or {}).get(m), (idx.get(k) or {}).get(m12)
        return r2((a / b - 1) * 100, 1) if a and b else None
    cats = {k: yoy(k) for k in BLS_SERIES}
    head = cats.get("all_items")
    if head is None or not -5 < head < 25:
        raise RuntimeError(f"implausible US CPI {head}")
    groups = {}
    for g, parts in BLS_GROUPS.items():
        p = [(w, cats.get(k)) for k, w in parts if cats.get(k) is not None]
        if p:
            groups[g] = r2(sum(w * v for w, v in p) / sum(w for w, _ in p), 2)
    split = {}
    for q, sh in QUINTILE_SHARES.items():
        p = [(w, groups[g]) for g, w in sh.items() if g in groups]
        if len(p) == len(sh):
            split[q] = r2(sum(w * v for w, v in p) / sum(w for w, _ in p), 2)
    return {"month": m, "headline_yoy": head, "core_yoy": cats.get("core"),
            "categories_yoy": cats, "groups_yoy": groups, "income_split": split,
            "income_split_method": "BLS category 12-month changes weighted by relative "
                                   "importance into six groups, then by the lowest / highest "
                                   "income fifth's spending shares (BLS MLR 2024)",
            "source": "BLS API v2, CPI-U not seasonally adjusted"}


def cpi_calendar():
    res = {}
    for c, (day, agency, url) in CPI_CALENDAR.items():
        back = 1 if TODAY.day >= day else 2
        exp = months_back(TODAY.replace(day=1), back)
        res[c] = {"expected_latest_month": f"{exp:%Y-%m}", "normally_out_by_day": day,
                  "agency": agency, "url": url}
    return res


def fetch_diamonds():
    txt = http_get("https://fred.stlouisfed.org/graph/fredgraph.csv?id=IR42100").text
    rows = [r for r in csv.reader(io.StringIO(txt))][1:]
    rows = [(d[:7], num(v)) for d, v in rows if num(v) is not None and d >= "2021-01"]
    return {"m": [d for d, _ in rows], "v": [v for _, v in rows],
            "source": "BLS import price index, gem diamonds (IR42100), via FRED"}


def _close_on(h, d):
    """Close on the last bar on or before d (ISO), with its date."""
    s = h[h.index <= pd.Timestamp(d)]["Close"]
    if s.empty:
        return None, None
    return float(s.iloc[-1]), s.index[-1].date().isoformat()


def build_market_caps(Y):
    res = {}
    for country, parts in MCAP_BASES.items():
        try:
            usd, detail, asof = 0.0, [], []
            for val, unit, bd, it, fx in parts:
                if it is None:
                    usd += val
                    detail.append({"fixed_usd_tn": val})
                    continue
                h = Y[it]
                i0, d0 = _close_on(h, bd)
                i1, d1 = float(h["Close"].iloc[-1]), h.index[-1].date().isoformat()
                scale = i1 / i0
                asof.append(d1)
                if unit == "USD tn":
                    v = val * scale
                elif unit == "USD tn@base":
                    f0, _ = _close_on(Y[fx], bd)
                    f1 = float(Y[fx]["Close"].iloc[-1])
                    fxm = (f1 / f0) if fx == "EURUSD=X" else (f0 / f1)
                    v = val * scale * fxm
                else:
                    f1 = float(Y[fx]["Close"].iloc[-1])
                    v = val * scale / f1
                usd += v
                detail.append({"base": val, "unit": unit, "base_date": bd, "index": it,
                               "index_base": r2(i0), "index_base_date": d0,
                               "index_now": r2(i1), "index_date": d1, "usd_tn": r2(v, 3)})
            res[country] = {"usd_tn": r2(usd, 2), "as_of": max(asof) if asof else None,
                            "parts": detail}
        except Exception as e:
            err(f"market cap {country}", e)
    return res


def build_ytd(Y):
    y0 = f"{TODAY.year - 1}-12-31"
    fx_of = {"^N225": "JPY=X", "^KS11": "KRW=X", "^TWII": "TWD=X", "000001.SS": "CNY=X",
             "^GDAXI": "EURUSD=X", "^BSESN": "INR=X", "^GSPC": None}
    res = {}
    for label, t in {**GLOBAL_INDICES}.items():
        try:
            h = Y[t]
            c0, d0 = _close_on(h, y0)
            c1, d1 = float(h["Close"].iloc[-1]), h.index[-1].date().isoformat()
            loc = (c1 / c0 - 1) * 100
            fx = fx_of.get(t)
            if fx:
                f0, _ = _close_on(Y[fx], y0)
                f1 = float(Y[fx]["Close"].iloc[-1])
                usd = ((1 + loc / 100) * ((f1 / f0) if fx == "EURUSD=X" else (f0 / f1)) - 1) * 100
            else:
                usd = loc
            res[label] = {"start_close": r2(c0), "start_date": d0, "close": r2(c1), "date": d1,
                          "ytd_local_pct": r2(loc), "ytd_usd_pct": r2(usd)}
        except Exception as e:
            err(f"ytd {label}", e)
    return res


def build_relative_daily(Y):
    cut = pd.Timestamp(TODAY - timedelta(days=400))
    cols = {}
    for k, t in {**REL_INDICES, **{"fx_" + k: v for k, v in REL_FX.items()}}.items():
        if t in Y:
            cols[k] = Y[t]["Close"]
    df = pd.DataFrame(cols)
    own_last = {k: s.dropna().index[-1] for k, s in df.items() if s.notna().any()}
    df = df[df.index >= cut].sort_index().ffill().dropna()
    last = df.index[-1]
    # v4.3: series whose own last close is older than the table's last date
    carried = {(k[3:] if k.startswith("fx_") else k): own_last[k].date().isoformat()
               for k in df.columns if own_last.get(k) is not None and own_last[k] < last}
    return {"d": [d.date().isoformat() for d in df.index],
            "idx": {k: [r2(v) for v in df[k]] for k in REL_INDICES if k in df},
            "fx": {k: [r2(v, 4) for v in df["fx_" + k]] for k in REL_FX if "fx_" + k in df},
            "carried_last": carried,
            "note": "daily closes, each series carried forward over its own holidays; "
                    "carried_last lists series whose latest value is carried (v4.3)"}


def build_hard_assets(H):
    cols = {k: H[t]["Close"] for k, t in HA_TICKERS.items() if t in H}
    if len(cols) < len(HA_TICKERS):
        raise RuntimeError(f"missing {set(HA_TICKERS) - set(cols)}")
    w = pd.DataFrame(cols).sort_index().ffill().resample("W-FRI").last().dropna()
    last_bar = min(s.index[-1] for s in cols.values())
    w = w[w.index <= last_bar]
    return {"d": [d.date().isoformat() for d in w.index],
            "c": {k: [r2(v, 4 if k == "INR" else 2) for v in w[k]] for k in HA_TICKERS},
            "source": "Yahoo Finance daily closes, last close of each week (Friday)"}


def add_ai_returns(Y, ai):
    for name, t in AI.items():
        if name not in ai or t not in Y:
            continue
        h = Y[t]
        last = h.index[-1].date()
        c1 = float(h["Close"].iloc[-1])
        for k, m in (("3m", 3), ("12m", 12)):
            c0, d0 = _close_on(h, months_back(last, m).isoformat())
            if c0 and (last - date.fromisoformat(d0)).days >= m * 28:
                ai[name][f"ret_{k}_pct"] = pct(c1, c0)
                ai[name][f"close_{k}_ago_date"] = d0


# --------------------------------------------------------------------------
# v4.3 additions
# --------------------------------------------------------------------------
def settle_prices(t, sessions, bars=None):
    """Price at the official settlement time on each session date (ISO strings),
    from 5-minute bars (bar start < settlement time, within the hour before it).
    Returns {date: price} for the sessions it could price."""
    h = bars if bars is not None else yf.Ticker(t).history(period="7d", interval="5m",
                                                           prepost=True, auto_adjust=False)
    if h is None or len(h) == 0 or "Close" not in h:
        raise RuntimeError("no intraday bars")
    h = h.dropna(subset=["Close"])
    ny = ZoneInfo("America/New_York")
    idx = pd.DatetimeIndex(h.index)
    idx = idx.tz_localize(ny) if idx.tz is None else idx.tz_convert(ny)
    h = h.set_axis(idx)
    hh, mm = SETTLE_ET[t]
    res = {}
    for d in sessions:
        st = pd.Timestamp(datetime.combine(date.fromisoformat(d), dtime(hh, mm)), tz=ny)
        win = h[(h.index < st) & (h.index >= st - pd.Timedelta(minutes=60))]
        if len(win):
            res[d] = float(win["Close"].iloc[-1])
    return res


def apply_settlement(Y, bars_by_ticker=None):
    """Replace each commodity's close and previous close with settlement-time prices."""
    for label, v in (out.get("commodities") or {}).items():
        t = v.get("ticker")
        if t not in SETTLE_ET or v.get("stale") or t not in Y:
            continue
        try:
            dates = [d.date().isoformat() for d in Y[t].index]
            d1 = v["date"]
            d0 = dates[dates.index(d1) - 1]
            sp = settle_prices(t, [d0, d1], (bars_by_ticker or {}).get(t))
            if d0 not in sp or d1 not in sp:
                raise RuntimeError(f"no bar before settlement on {[d for d in (d0, d1) if d not in sp]}")
            v["last_trade"] = v["close"]
            v["close"], v["prev_close"] = r2(sp[d1], 4), r2(sp[d0], 4)
            v["prev_date"] = d0
            v["pct_chg"] = pct(v["close"], v["prev_close"])
            v["basis"] = ("price at the exchange's settlement time (5-minute bar), within cents "
                          "of the official settlement")
        except Exception as e:
            v["basis"] = "last trade when the job ran (settlement-time price unavailable)"
            warn(f"commodity {label}: settlement-time price unavailable ({e}); last trade used")


def _years_back(d, y):
    try:
        return d.replace(year=d.year - y)
    except ValueError:          # 29 Feb
        return d.replace(year=d.year - y, day=28)


def update_pe_long(hist, fetch=None):
    """Ten-year daily P/E store for VALUATION_INDICES in PE_LONG_FILE: keeps every
    session already held, takes this run's india.history, backfills older weekdays
    from NSE's archive (PE_LONG_BACKFILL per run). Returns the store."""
    fetch = fetch or ind_close
    try:
        with open(PE_LONG_FILE, encoding="utf-8") as fh:
            old = json.load(fh)
    except Exception:
        old = {}
    end_d = date.fromisoformat(hist["dates"][-1])
    start = _years_back(end_d, PE_LONG_YEARS)
    s_iso = start.isoformat()
    def at(series, i):
        return series[i] if i < len(series) else None

    rows = {}
    ope, hpe = old.get("pe") or {}, hist.get("pe") or {}
    for i, d in enumerate(old.get("dates") or []):
        if d >= s_iso:
            rows[d] = {n: at(ope.get(n) or [], i) for n in VALUATION_INDICES}
    for i, d in enumerate(hist.get("dates") or []):
        if d >= s_iso:   # this run's history wins for the dates it holds
            rows[d] = {n: at(hpe.get(n) or [], i) for n in VALUATION_INDICES}
    holidays = {d for d in set(old.get("holidays") or []) | set(hist.get("holidays") or []) if d >= s_iso}
    want = [d for d in _weekdays(start, end_d) if d not in rows and d not in holidays]
    todo = [date.fromisoformat(d) for d in want[:PE_LONG_BACKFILL]]
    fetched = failed = 0

    def one(day):
        try:
            return day, fetch(day), None
        except NotFound:
            return day, None, "404"
        except Exception as e:
            return day, None, type(e).__name__

    if todo:
        log(f"pe_long: backfilling {len(todo)} of {len(want)} missing NSE sessions")
        with ThreadPoolExecutor(6) as ex:
            for day, r, e in ex.map(one, todo):
                if r:
                    rows[day.isoformat()] = {n: num(r.get(n.lower(), {}).get("P/E"))
                                             for n in VALUATION_INDICES}
                    fetched += 1
                elif e == "404":
                    holidays.add(day.isoformat())
                else:
                    failed += 1
    if failed:
        warn(f"pe_long: {failed} NSE archive file(s) could not be fetched; retried next run")
    dates = sorted(rows)
    missing = [d for d in _weekdays(start, end_d) if d not in rows and d not in holidays]
    store = {"dates": dates, "pe": {n: [rows[d].get(n) for d in dates] for n in VALUATION_INDICES},
             "holidays": sorted(holidays), "window_start": s_iso, "missing_sessions": len(missing),
             "backfilled_this_run": fetched,
             "source": "NSE ind_close_all daily files (P/E column), ten years"}
    write_atomic(store, PE_LONG_FILE)
    return store


def long_medians(store, end_d):
    """5- and 10-year medians of the daily NSE P/E; published only when the series
    starts by the window start and covers PE_LONG_MIN_COVER of its sessions."""
    res = {}
    hol = set(store.get("holidays") or [])
    for n in VALUATION_INDICES:
        pe = (store.get("pe") or {}).get(n) or []
        pairs = [(d, v) for d, v in zip(store.get("dates") or [], pe) if v is not None]
        first = pairs[0][0] if pairs else None
        r = {}
        for yrs in (5, 10):
            ws = _years_back(end_d, yrs)
            vals = [v for d, v in pairs if ws.isoformat() < d <= end_d.isoformat()]
            expected = len([d for d in _weekdays(ws, end_d) if d not in hol])
            complete = (first is not None and first <= (ws + timedelta(days=10)).isoformat()
                        and expected > 0 and len(vals) >= PE_LONG_MIN_COVER * expected)
            r[f"pe_{yrs}y_median"] = r2(statistics.median(vals)) if complete and vals else None
            r[f"pe_{yrs}y_complete"] = bool(complete)
            r[f"pe_{yrs}y_sessions"] = len(vals)
        r["pe_long_first"] = first
        res[n] = r
    return res


def mark_carried_rows(rows, series, cols, tail=5):
    """For the last `tail` rows of a daily table, list values that were carried from
    an earlier day: the market had no close for that date, or repeated yesterday's."""
    carried = []
    for i in range(max(1, len(rows) - tail), len(rows)):
        d = rows[i][0]
        for j, name in enumerate(cols, start=1):
            own = series[name]
            if date.fromisoformat(d) not in own:
                have = max((k for k in own if k.isoformat() < d), default=None)
                carried.append({"date": d, "item": name, "value_from": have.isoformat() if have else None,
                                "reason": "no close for this date in the feed (holiday or feed lag); "
                                          "previous close carried"})
            elif rows[i - 1][j] and abs(rows[i][j] / rows[i - 1][j] - 1) < REPEAT_TOL:
                carried.append({"date": d, "item": name, "value_from": rows[i - 1][0],
                                "reason": "close repeats the previous session's"})
    return carried


def build_needs_fallback():
    """v4.3. Everything the brief should take from a dated closing report instead."""
    nf = []
    for sec in ("global_indices", "fx", "commodities"):
        for k, v in (out.get(sec) or {}).items():
            if isinstance(v, dict) and v.get("stale"):
                nf.append({"section": sec, "item": k, "ticker": v.get("ticker"), "date": v.get("date"),
                           "reason": v.get("stale_reason") or "carried from the previous run"})
    for c in (out.get("spinr_history") or {}).get("carried") or []:
        nf.append({"section": "spinr_history", **c})
    rd = out.get("relative_daily") or {}
    for k, d in (rd.get("carried_last") or {}).items():
        nf.append({"section": "relative_daily", "item": k, "date": (rd.get("d") or [None])[-1],
                   "value_from": d, "reason": "no close for the latest date; previous close carried"})
    ind = out.get("india") or {}
    if ind.get("stale"):
        nf.append({"section": "india", "item": "NSE session", "date": ind.get("session"),
                   "reason": ind.get("stale_reason") or "NSE unreachable"})
    seen, res = set(), []
    for x in nf:
        key = (x["section"], x["item"], x.get("date"))
        if key not in seen:
            seen.add(key)
            res.append(x)
    return res


# --------------------------------------------------------------------------
# Carry-forward of last good values
# --------------------------------------------------------------------------
def carry_items(section, required=None):
    """Per-item merge for dict sections (fx, commodities, ...): items missing
    today are copied from the previous file and marked stale."""
    new = out.get(section) or {}
    old = PREV.get(section) or {}
    for k, v in old.items():
        if k not in new and isinstance(v, dict) and (required is None or k in required):
            new[k] = {**v, "stale": True}
    out[section] = new


def carry_section(section, reason):
    if PREV.get(section):
        v = PREV[section]
        if isinstance(v, dict):
            v = {**v, "stale": True, "stale_reason": reason,
                 "carried_from_run": PREV.get("generated_at_ist")}
        out[section] = v
        warn(f"{section}: kept previous values ({reason})")


# --------------------------------------------------------------------------
# Health summary
# --------------------------------------------------------------------------
def summarize():
    h = {}

    def items_status(sec):
        v = out.get(sec) or {}
        items = {k: x for k, x in v.items() if isinstance(x, dict)}
        if not items:
            return {"status": "failed"}
        stale = [k for k, x in items.items() if x.get("stale")]
        dates = sorted({x.get("date") for x in items.values() if x.get("date")})
        st = "ok" if not stale else ("stale" if len(stale) == len(items) else "partial")
        r = {"status": st, "items": len(items), "stale_items": stale}
        if dates:
            r["as_of"] = dates[-1]
        return r

    for sec in ("global_indices", "fx", "commodities", "ai_market_caps"):
        h[sec] = items_status(sec)

    ind = out.get("india") or {}
    if not ind.get("indices"):
        h["india"] = {"status": "failed"}
    else:
        st = "stale" if ind.get("stale") else "ok"
        if st == "ok" and (not ind.get("holdings") or not ind.get("year_high_low")):
            st = "partial"
        hist = ind.get("history") or {}
        h["india"] = {"status": st, "as_of": ind.get("session"),
                      "has_holdings": bool(ind.get("holdings")),
                      "has_52w": bool(ind.get("year_high_low")),
                      "has_fii_dii": bool(ind.get("fii_dii")),
                      "history_sessions": len(hist.get("dates") or []),
                      "history_first": (hist.get("dates") or [None])[0],
                      "history_missing_sessions": hist.get("missing_sessions")}
    for sec, key in (("treasury_yields", "latest"), ("spinr_history", "rows"),
                     ("india_vix_52w", "n")):
        v = out.get(sec)
        if not v:
            h[sec] = {"status": "failed"}
            continue
        r = {"status": "stale" if v.get("stale") else "ok"}
        if sec == "treasury_yields" and v.get("latest"):
            r["as_of"] = v["latest"].get("date")
        if sec == "spinr_history" and v.get("rows"):
            r["as_of"] = v["rows"][-1][0]
        h[sec] = r
    for sec in ("market_caps", "ytd", "relative_daily", "hard_assets_weekly",
                "gold_silver_spot", "diamonds_ir42100"):
        v = out.get(sec)
        h[sec] = {"status": "failed"} if not v else {"status": "stale" if isinstance(v, dict)
                                                     and v.get("stale") else "ok"}
    h["cpi_us"] = {"status": "ok", "as_of": out["cpi"]["us"]["month"]} \
        if (out.get("cpi") or {}).get("us") else {"status": "failed"}
    h["us_session_complete"] = bool((out.get("us_session") or {}).get("complete"))
    h["critical_ok"] = all(h.get(s, {}).get("status") in ("ok", "partial") for s in CRITICAL)
    h["seconds"] = round(time.time() - T0, 1)
    return h


def write_atomic(obj, path):
    d = os.path.dirname(os.path.abspath(path)) or "."
    fd, tmp = tempfile.mkstemp(prefix=".data.", suffix=".json", dir=d)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, indent=1, default=str)
    with open(tmp, encoding="utf-8") as fh:
        json.load(fh)  # validate before replacing the real file
    os.replace(tmp, path)


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------
def main():
    log(f"start; NSE search from {NSE_SEARCH_FROM}; previous run {PREV.get('generated_at_ist')}")

    # Everything independent runs at the same time.
    yahoo_tickers = sorted(set(GLOBAL_INDICES.values()) | set(FX.values()) |
                           set(COMMODITIES.values()) | set(AI.values()) |
                           set(INDIA_FALLBACK.values()) | set(YIELDS_YAHOO.values()) |
                           set(EXTRA_INDICES.values()) | {s + ".NS" for s in HOLDINGS})
    with ThreadPoolExecutor(9) as ex:
        f_nse = ex.submit(fetch_nse_core)
        f_api = ex.submit(fetch_nse_api)
        f_tsy = ex.submit(fetch_treasury)
        f_yh = ex.submit(yahoo_batch, yahoo_tickers)
        f_sh = ex.submit(shares_outstanding, [t for t in AI.values()])
        f_ha = ex.submit(yahoo_batch, sorted(set(HA_TICKERS.values())), "5y")
        f_spot = ex.submit(fetch_spot)
        f_cpi = ex.submit(fetch_bls_cpi)
        f_dia = ex.submit(fetch_diamonds)

        Y = f_yh.result()
        log(f"Yahoo: {len(Y)}/{len(yahoo_tickers)} tickers")
        backfill_from_prev(Y)
        behind = refresh_lagging(Y, sorted(set(GLOBAL_INDICES.values()) | set(EXTRA_INDICES.values())
                                            | set(AI.values()) | set(COMMODITIES.values())))

        # ---- India (NSE) ----
        india = {}
        try:
            india = f_nse.result()
        except Exception as e:
            err("NSE index files", e)
        if india.get("indices") and india.get("session"):
            try:
                india["history"] = update_history(date.fromisoformat(india["session"]))
                india["valuation"] = build_valuation(india["history"])
            except Exception as e:
                err("India history", e)
                old_h = (PREV.get("india") or {}).get("history")
                if old_h:
                    india["history"] = {**old_h, "stale": True}
            # v4.3: 5- and 10-year P/E medians from the ten-year NSE store
            try:
                if india.get("history", {}).get("dates") and india.get("valuation"):
                    store = update_pe_long(india["history"])
                    lm = long_medians(store, date.fromisoformat(india["history"]["dates"][-1]))
                    for n, r in lm.items():
                        if n in india["valuation"]:
                            india["valuation"][n].update(r)
                    india["pe_long"] = {"file": PE_LONG_FILE, "first": (store["dates"] or [None])[0],
                                        "sessions": len(store["dates"]),
                                        "missing_sessions": store["missing_sessions"],
                                        "backfilled_this_run": store["backfilled_this_run"]}
            except Exception as e:
                err("pe_long (5- and 10-year P/E medians)", e)
        try:
            india.update(f_api.result())
        except Exception as e:
            err("NSE API", e)
        # 52-week ranges: any index NSE left out this time keeps its last value
        old_hl = (PREV.get("india") or {}).get("year_high_low") or {}
        if india.get("year_high_low"):
            for k, v in old_hl.items():
                if k not in india["year_high_low"] and isinstance(v, dict):
                    india["year_high_low"][k] = {**v, "stale": True}
        if india.get("indices"):
            # keep yesterday's 52w / flows if only those failed
            for k in ("year_high_low", "fii_dii", "holdings"):
                if not india.get(k) and (PREV.get("india") or {}).get(k):
                    india[k] = {**PREV["india"][k], "stale": True}
                    if k == "holdings":
                        india["holdings_source"] = (PREV["india"].get("holdings_source", "") +
                                                    " (stale: carried from previous run)")
        # v4.2: if NSE's allIndices feed leaves an index out (Nifty Next 50 was missing on
        # 17 Dec 2026), derive its 52-week range from the closes in india.history instead.
        try:
            hist = india.get("history") or {}
            hd, hc = hist.get("dates") or [], (hist.get("close") or {})
            yhl = india.setdefault("year_high_low", {})
            if hd:
                cut = (date.fromisoformat(hd[-1]) - timedelta(days=365)).isoformat()
                for name in NSE_INDICES:
                    key = name.upper()
                    if key in yhl and not yhl[key].get("stale"):
                        continue
                    vals = [v for d_, v in zip(hd, hc.get(name) or []) if v is not None and d_ >= cut]
                    if len(vals) >= 200:
                        yhl[key] = {"yearHigh": max(vals), "yearLow": min(vals), "last": vals[-1],
                                    "source": "closing range from india.history (NSE archive)"}
        except Exception as e:
            err("52-week range from history", e)
        out["india"] = india
        if not india.get("indices"):
            fresh_api = {k: india[k] for k in ("year_high_low", "fii_dii") if india.get(k)}
            carry_section("india", "NSE unreachable this run")
            out.setdefault("india", {}).update(fresh_api)
            # Labelled Yahoo fallback, like v1, so there is at least a fresh Nifty.
            fb = {"indices": build("India fallback", INDIA_FALLBACK, Y, last_two, "index"),
                  "holdings": build("holdings fallback", {s: s + ".NS" for s in HOLDINGS},
                                    Y, last_two, "stock")}
            out.setdefault("india", {})
            out["india"]["yahoo_fallback"] = fb
            out["india"]["yahoo_fallback_note"] = (
                "NSE unreachable from GitHub Actions; Yahoo values shown. "
                "Midcap/Smallcap, sectors and P/E are from the previous run.")

        # ---- Yahoo sections ----
        out["global_indices"] = build("index", GLOBAL_INDICES, Y, last_two, "index")
        mark_behind("global_indices", GLOBAL_INDICES, behind)
        sp = (out["global_indices"].get("S&P 500") or {})
        exp_us = expected_session("US")
        out["us_session"] = {"date": sp.get("date"), "expected": exp_us.isoformat(),
                             "complete": bool(sp.get("date")) and sp.get("date") >= exp_us.isoformat()
                             and not sp.get("stale")}
        if DROPPED:
            out["incomplete_sessions_dropped"] = sorted(set(DROPPED))
        if KEPT:
            out["kept_from_previous_run"] = sorted(set(KEPT))
        out["fx"] = build("fx", FX, Y, with_52w, "fx")
        u, c = out["fx"].get("USD/INR"), out["fx"].get("USD/CNY")
        if u and c and u.get("close") and c.get("close"):
            hu, hc = Y.get("INR=X"), Y.get("CNY=X")
            cny = {"close": r2(u["close"] / c["close"], 4), "date": u["date"],
                   "note": "derived as USD/INR / USD/CNY (Yahoo has no direct CNYINR series)"}
            if u.get("prev_close") and c.get("prev_close"):
                cny["prev_close"] = r2(u["prev_close"] / c["prev_close"], 4)
                cny["pct_chg"] = pct(cny["close"], cny["prev_close"])
            try:
                ratio = (hu["Close"] / hc["Close"]).dropna()
                ratio = ratio[ratio.index > ratio.index[-1] - pd.Timedelta(days=365)]
                cny["low_52w_close"], cny["high_52w_close"] = r2(ratio.min(), 4), r2(ratio.max(), 4)
            except Exception:
                pass
            out["fx"]["CNY/INR"] = cny
        if "JPY/INR" in out["fx"]:
            out["fx"]["JPY/INR"]["note"] = "per 1 yen; multiply by 100 for the brief's per-100 tile"
        out["commodities"] = build("commodity", COMMODITIES, Y, last_two, "commodity")
        apply_settlement(Y)   # v4.3: settlement-time prices, not the price when the job ran

        # ---- India VIX 52-week stats ----
        try:
            h = Y["^INDIAVIX"]
            v = h[h.index > h.index[-1] - pd.Timedelta(days=365)]["Close"].tolist()
            q = statistics.quantiles(v, n=4, method="inclusive")
            out["india_vix_52w"] = {"n": len(v), "min": r2(min(v)), "q1": r2(q[0]),
                                    "median": r2(q[1]), "q3": r2(q[2]), "max": r2(max(v)),
                                    "source": "Yahoo ^INDIAVIX daily closes"}
        except Exception as e:
            err("India VIX history", e)

        # ---- Treasury ----
        try:
            out["treasury_yields"] = f_tsy.result()
        except Exception as e:
            err("US Treasury yield curve", e)
            fb = build("yield", YIELDS_YAHOO, Y, last_two, "index")
            if fb:
                out["treasury_yields"] = {"yahoo_fallback": fb,
                                          "note": "Yahoo CBOE yield indices; ^TNX etc. are "
                                                  "already in percent"}

        # ---- AI market caps ----
        shares = {}
        try:
            shares = f_sh.result()
        except Exception as e:
            err("shares outstanding", e)
        krw = (out["fx"].get("USD/KRW") or {}).get("close")
        prev_ai = PREV.get("ai_market_caps") or {}
        ai = {}
        for name, t in AI.items():
            try:
                if t not in Y:
                    raise RuntimeError("no price data")
                px = last_two(Y[t])
                cap, how = None, None
                sh = shares.get(t)
                if sh:
                    cap = sh * px["close"]
                    if t.endswith(".KS"):
                        cap = cap / krw if krw else None
                    how = "shares x close"
                if cap is None:
                    p = prev_ai.get(name) or {}
                    if p.get("market_cap_usd_bn") and p.get("close"):
                        cap = p["market_cap_usd_bn"] * 1e9 * px["close"] / p["close"]
                        how = "previous cap rolled forward by price change"
                ai[name] = {"ticker": t, **px, "market_cap_usd_bn": r2(cap / 1e9, 1) if cap else None,
                            "cap_method": how}
                if px["pct_chg"] is not None and abs(px["pct_chg"]) > MOVE_LIMIT["stock"]:
                    warn(f"AI {name} moved {px['pct_chg']}% - check")
            except Exception as e:
                err(f"AI {name} ({t})", e)
        add_ai_returns(Y, ai)
        out["ai_market_caps"] = ai

        # ---- SPINR history (same rules as v1) ----
        try:
            def by_day(t):
                return {k.date(): float(v) for k, v in Y[t]["Close"].items()}
            s, x, r = by_day("^GSPC"), by_day("^BSESN"), by_day("INR=X")
            rows, ls, lx, lr = [], None, None, None
            for d in sorted(set(s) | set(x)):
                ls, lx, lr = s.get(d, ls), x.get(d, lx), r.get(d, lr)
                if None not in (ls, lx, lr):
                    rows.append([d.isoformat(), r2(ls), r2(lx), r2(lr, 4)])
            if len(rows) < 200:
                raise RuntimeError(f"only {len(rows)} rows")
            out["spinr_history"] = {"columns": ["date", "sp500", "sensex", "usdinr"],
                                    "source": "Yahoo Finance daily closes (^GSPC, ^BSESN, INR=X)",
                                    "rows": rows,
                                    # v4.3: carried values in the last rows, for the brief to replace
                                    "carried": mark_carried_rows(rows, {"sp500": s, "sensex": x, "usdinr": r},
                                                                 ["sp500", "sensex", "usdinr"])}
        except Exception as e:
            err("spinr_history", e)

        # ---- v4 sections ----
        for key, fn in (("market_caps", build_market_caps), ("ytd", build_ytd),
                        ("relative_daily", build_relative_daily)):
            try:
                out[key] = fn(Y)
            except Exception as e:
                err(key, e)
        if out.get("market_caps"):
            out["market_caps_note"] = MCAP_NOTE
            ind = (out["market_caps"].get("India") or {}).get("usd_tn")
            if ind:
                out["india_world_share"] = {"pct": r2(ind / WORLD_MCAP_USD_TN[0] * 100),
                                            "india_usd_tn": ind, "world_usd_tn": WORLD_MCAP_USD_TN[0],
                                            "world_source": WORLD_MCAP_USD_TN[1]}
        try:
            out["hard_assets_weekly"] = build_hard_assets(f_ha.result())
        except Exception as e:
            err("hard_assets_weekly", e)
        for key, fut in (("gold_silver_spot", f_spot), ("diamonds_ir42100", f_dia)):
            try:
                v = fut.result()
                if v:
                    out[key] = v
            except Exception as e:
                err(key, e)
        cpi = {"calendar": cpi_calendar()}
        try:
            cpi["us"] = f_cpi.result()
        except Exception as e:
            err("BLS CPI", e)
        out["cpi"] = cpi

    # ---- Fill any gaps from the previous file ----
    for sec in ("global_indices", "fx", "commodities", "ai_market_caps"):
        carry_items(sec)
    for sec in ("treasury_yields", "spinr_history", "india_vix_52w", "market_caps", "ytd",
                "relative_daily", "hard_assets_weekly", "gold_silver_spot", "diamonds_ir42100"):
        if not out.get(sec):
            carry_section(sec, "source failed this run")

    # v4.3: corporate actions in force and the list of values the brief must replace
    out["corporate_actions"] = [{"symbol": s, "ex_date": ex, "factor": k, "what": what,
                                 "applied": ex <= ((out.get("india") or {}).get("session") or "")}
                                for s, acts in CORP_ACTIONS.items() for ex, k, what in acts]
    out["needs_fallback"] = build_needs_fallback()
    if out["needs_fallback"]:
        warn(f"needs_fallback: {len(out['needs_fallback'])} value(s) to take from closing reports")

    out["health"] = summarize()
    out["health"]["needs_fallback"] = len(out["needs_fallback"])
    # put health first so it is the first thing anyone reading the file sees
    ordered = {"generated_at_ist": out["generated_at_ist"], "health": out["health"]}
    ordered.update({k: v for k, v in out.items() if k not in ordered})

    fresh_anything = any(out["health"].get(s, {}).get("status") in ("ok", "partial")
                         for s in ("india", "global_indices", "fx", "commodities",
                                   "ai_market_caps", "treasury_yields"))
    if not fresh_anything and PREV:
        print("Nothing fresh at all this run - leaving the previous data.json untouched.")
        return 2
    write_atomic(ordered, OUT_FILE)
    log(f"wrote {OUT_FILE}: {len(out['errors'])} error(s), {len(out['warnings'])} warning(s), "
        f"critical_ok={out['health']['critical_ok']}")
    return 0


def check():
    """Exit 1 if data.json is missing, unreadable or its critical sections are stale."""
    try:
        with open(OUT_FILE, encoding="utf-8") as fh:
            d = json.load(fh)
    except Exception as e:
        print(f"data.json unreadable: {e}")
        return 1
    h = d.get("health") or {}
    print(json.dumps(h, indent=1))
    for e in d.get("errors", []):
        print(" error:", e)
    for w in d.get("warnings", []):
        print(" warning:", w)
    return 0 if h.get("critical_ok") else 1


FRESH_AFTER = dtime(2, 45)   # IST; New York has closed by then all year round


def already_fresh():
    """True only if the previous file is a complete post-US-close file for today:
    written today after 02:45 IST, critical sections OK, the US session in it is
    the one that should exist now, and the Treasury curve has that session.
    A run made in the middle of the US day therefore never blocks the backups."""
    h = PREV.get("health") or {}
    try:
        gen = datetime.strptime(PREV.get("generated_at_ist", ""), "%Y-%m-%d %H:%M")
    except ValueError:
        return False
    if gen.date() != TODAY or gen.time() < FRESH_AFTER or not h.get("critical_ok"):
        return False
    exp = expected_session("US").isoformat()
    us = PREV.get("us_session") or {}
    tsy = ((PREV.get("treasury_yields") or {}).get("latest") or {}).get("date") or ""
    return bool(us.get("complete")) and us.get("date", "") >= exp and tsy >= exp


if __name__ == "__main__":
    if "--check" in sys.argv:
        sys.exit(check())
    if "--skip-if-fresh" in sys.argv and already_fresh():
        print(f"data.json already fresh from {PREV.get('generated_at_ist')} - nothing to do.")
        sys.exit(0)
    sys.exit(main())
