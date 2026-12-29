"""Tests for refresh.py and the closes file. Same test page and data as test_check.py."""
import copy
import re
import unittest

import check
from refresh import Refresh, at_or_before, months_back
from test_check import DATA, PAGE


def run(data=DATA, page=PAGE):
    return Refresh(page, copy.deepcopy(data)).run()


# the shortened test data has no hard assets, returns to date or month ends, so those parts report themselves
FULL = copy.deepcopy(DATA)
DONE = run()


def errors(src, data=DATA):
    return [f for f in check.Checker(src, copy.deepcopy(data)).run().found if f[0] == "ERROR"]


def late_sensex():
    d = copy.deepcopy(DATA)
    d["global_indices"]["Sensex"].update(stale=True, date="2026-12-23", close=82965.33)
    d["needs_fallback"] = [{"section": "global_indices", "item": "Sensex", "date": "2026-12-23"}]
    return d


class Refreshed(unittest.TestCase):
    def test_every_daily_part_is_clean(self):
        clean = {"Top strip", "Index tiles", "Valuations", "India VIX", "Holdings", "FII/DII history", "Sector history",
                 "P/E history", "Index history", "Holdings history", "Treasury yields", "Rupee tiles", "AI complex",
                 "12-month return chart", "Page data", "Page rules", "Dates"}
        self.assertEqual([f for f in errors(DONE.src) if f[1] in clean], [])

    def test_flow_totals_follow_the_daily_figures(self):
        left = [f[2] for f in errors(DONE.src) if f[1] == "FII/DII flows"]
        self.assertTrue(all("summary gives totals" in x for x in left), left)
        p = check.Page(DONE.src)
        w = p.obj("FLW")
        self.assertEqual(w["dn"][w["d"].index("2026-12-22")], 3331.44)

    def test_twice_is_the_same(self):
        self.assertEqual(run(page=DONE.src).src, DONE.src)

    def test_past_points_are_kept(self):
        a, b = check.Page(PAGE), check.Page(DONE.src)
        for name in ("SECD", "PED", "FLW", "AIT", "IDXH"):
            old, new = a.obj(name)["d"], b.obj(name)["d"]
            self.assertFalse(set(old) - set(new), name)

    def test_missing_data_leaves_the_part_alone(self):
        d = copy.deepcopy(DATA)
        del d["ai_market_caps"]
        r = run(d)
        self.assertEqual(check.Page(r.src).obj("AI"), check.Page(PAGE).obj("AI"))
        self.assertTrue([k for k in r.kept if k.startswith("AI") and "NOT refreshed" in k])

    def test_news_and_sources_are_untouched(self):
        cards = re.compile(r"<div><h4>.*?</div>", re.S)
        self.assertEqual(cards.findall(DONE.src), cards.findall(PAGE))
        self.assertEqual(DONE.src[DONE.src.find('id="sources"'):][:5000], PAGE[PAGE.find('id="sources"'):][:5000])

    def test_older_file_is_refused(self):
        newer = re.sub(r"var LAST='[\d-]+'", "var LAST='2026-12-28'", PAGE)
        with self.assertRaises(ValueError):
            Refresh(newer, copy.deepcopy(DATA))

    def test_month_arithmetic(self):
        self.assertEqual(months_back("2026-12-31", 6), "2026-06-30")
        self.assertEqual(months_back("2027-03-31", 1), "2027-02-28")
        self.assertEqual(months_back("2026-12-28", 12), "2025-12-28")
        self.assertEqual(at_or_before(["2026-01-02", "2026-01-05"], "2026-01-04"), "2026-01-02")


class Closes(unittest.TestCase):
    GOOD = {"date": "2026-12-24", "close": 82179.2, "source": "https://www.reuters.com/markets/x"}

    def test_accepted_and_carried_through(self):
        d = late_sensex()
        check.apply_closes(d, {"Sensex": self.GOOD})
        self.assertEqual(d["global_indices"]["Sensex"]["close"], 82179.2)
        self.assertEqual(d["market_caps"]["India"]["as_of"], "2026-12-24")
        self.assertEqual(d["spinr_history"]["rows"][-1][2], 82179.2)

    def test_refused(self):
        for change in ({"source": ""}, {"date": "2026-12-23"}, {"date": "2026-12-29"}, {"close": 92179.2}):
            with self.subTest(change), self.assertRaises(ValueError):
                check.apply_closes(late_sensex(), {"Sensex": {**self.GOOD, **change}})

    def test_unsettled_oil_takes_the_reported_settlement(self):
        d = copy.deepcopy(DATA)
        d["commodities"]["Brent"].update(basis="last trade when the job ran", close=88.07, prev_close=90.8)
        oil = {"date": "2026-12-24", "close": 90.15, "source": "https://www.cnbc.com/oil/x"}
        with self.assertRaises(ValueError):          # the previous settlement of the same contract is needed
            check.apply_closes(d, {"Brent": oil})
        check.apply_closes(d, {"Brent": {**oil, "prev_close": 90.8}})
        self.assertEqual(d["commodities"]["Brent"]["pct_chg"], -0.72)
        self.assertIn("$90.15</b></div><div class=\"s\"><span class=\"down\">&minus;0.72%", run(d).src)

    def test_settled_gold_cannot_be_replaced(self):
        d = copy.deepcopy(DATA)
        d["commodities"]["Gold"]["basis"] = "price at the exchange's settlement time"
        with self.assertRaises(ValueError):
            check.apply_closes(d, {"Gold": {"date": "2026-12-24", "close": 3650, "prev_close": 3646, "source": "https://a.com/b"}})

    def test_a_sound_file_value_cannot_be_replaced(self):
        d = copy.deepcopy(DATA)
        for v in d["global_indices"].values():
            v.pop("stale", None)
        with self.assertRaises(ValueError):
            check.apply_closes(d, {"Sensex": {**self.GOOD, "date": "2026-12-24"}})


if __name__ == "__main__":
    unittest.main()
