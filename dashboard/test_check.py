"""Tests for check.py: python -m unittest discover -s dashboard

The page of 26 Dec 2026 really had these faults, so it is the test case. Each test changes one
thing and looks at how the findings change. A checker that stays silent is the failure to fear.
"""
import copy
import gzip
import json
import os
import re
import unittest

import check

HERE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "testdata")
with gzip.open(os.path.join(HERE, "page-2026-12-24.html.gz"), "rt", encoding="utf-8") as f:
    PAGE = f.read()
with open(os.path.join(HERE, "data-2026-12-24.json"), encoding="utf-8") as f:
    DATA = json.load(f)


def found(page=PAGE, data=DATA):
    return set(check.Checker(page, data).run().found)


BASE = found()


class Planted(unittest.TestCase):
    """A mistake put into the page must add an error in the right place."""

    def plant(self, old, new, where, level="ERROR"):
        self.assertIn(old, PAGE, "the test no longer matches the test page")
        fresh = found(PAGE.replace(old, new, 1)) - BASE
        self.assertTrue([f for f in fresh if f[0] == level and f[1] == where], f"not caught; new findings: {fresh}")

    def test_strip_level(self):
        self.plant("<b>25,280.40</b>", "<b>25,380.40</b>", "Top strip")

    def test_strip_direction(self):
        self.plant('<span class="down">&minus;0.96%</span>', '<span class="up">+0.96%</span>', "Top strip")

    def test_strip_yield(self):
        self.plant('<div class="v">5.04%</div>', '<div class="v">5.14%</div>', "Top strip")

    def test_index_tile(self):
        self.plant('["Nifty 50",25280.4,', '["Nifty 50",25526.0,', "Index tiles")

    def test_valuation(self):
        self.plant('["Nifty 50",20.59,', '["Nifty 50",21.59,', "Valuations")

    def test_holding(self):
        self.plant('"BOSCHLTD",2900.0,', '"BOSCHLTD",58000.0,', "Holdings")

    def test_rupee_tile(self):
        self.plant('["USD/INR",92.83,', '["USD/INR",93.83,', "Rupee tiles")

    def test_year_to_date_sum(self):
        self.plant('["United States",8.55,8.55,', '["United States",9.55,8.55,', "Year to date")

    def test_world_share_sum(self):
        self.plant('"$5.75T of $167.4T"', '"$6.75T of $167.4T"', "India's world share")

    def test_ai_total(self):
        self.plant("$16.55T</strong>", "$17.55T</strong>", "AI complex")

    def test_inflation_summary(self):
        self.plant("November: India 6.17%", "November: India 5.17%", "Inflation")

    def test_news_level(self):
        self.plant("0.71% to 7,430.93", "0.71% to 7,530.93", "News and summaries")

    def test_news_direction(self):
        self.plant("The Nifty fell 0.96%", "The Nifty rose 0.96%", "News and summaries")

    def test_weekday(self):
        self.plant("Last close: Thu 24 Dec 2026", "Last close: Fri 24 Dec 2026", "Dates")

    def test_section_date(self):
        self.plant("Last close: Thu 24 Dec 2026", "Last close: Wed 23 Dec 2026", "Dates")

    def test_embedded_font(self):
        self.plant("<style>", "<style>@font-face{font-family:x}", "Page rules")

    def test_open_dropdown(self):
        self.plant("<details class", "<details open class", "Page rules")

    def test_unreadable_data_is_an_error(self):
        self.plant("var IDX=[", "var IDY=[", "Page data")

    def test_chart_lengths(self):
        self.plant('var YL=["Jan 25",', "var YL=[", "Treasury yields")


class RealFaults(unittest.TestCase):
    """Faults that were on the published page of 26 Dec 2026."""

    def has(self, where, text):
        self.assertTrue([f for f in BASE if f[1] == where and text in f[2]], f"{where}: {text}")

    def test_copied_flow(self):
        self.has("FII/DII flows", "DII 22 Dec: net shown as -2,534 crore, but bought minus sold is 3,331")

    def test_month_total(self):
        self.has("FII/DII flows", "days add up to -4,665 crore, monthly chart says 4,765")

    def test_flow_box(self):
        self.has("FII/DII flows", "FII box says +9,140 crore")

    def test_flow_summary_date(self):
        self.has("FII/DII flows", 'summary gives totals "to 21 Dec"')

    def test_old_method_level(self):
        self.has("Old notes", "6,974.08")

    def test_heading_against_rows(self):
        self.has("Year to date", "heading says 24 Dec closes, but 6 of 7 rows are older")

    def test_stale_age(self):
        self.has("Wording", "different ages")


class Quiet(unittest.TestCase):
    """Correct content must not be reported."""

    def test_correct_parts_have_no_errors(self):
        noisy = {f[1] for f in BASE if f[0] == "ERROR"}
        for where in ("Top strip", "Index tiles", "Holdings", "Valuations", "Treasury yields", "Rupee tiles",
                      "Inflation", "Dates", "Page rules", "Page data", "News and summaries"):
            self.assertNotIn(where, noisy)

    def test_fixing_a_fault_clears_it(self):
        fixed = PAGE.replace("(7,489.72 → 6,974.08)", "(7,489.72 → 7,430.93)") \
                    .replace("(7,489.72 &rarr; 6,974.08)", "(7,489.72 &rarr; 7,430.93)")
        self.assertNotEqual(fixed, PAGE)
        self.assertFalse([f for f in found(fixed) if "6,974.08" in f[2]])

    def test_newer_file_does_not_make_the_page_wrong(self):
        d = copy.deepcopy(DATA)
        ind, day = d["india"], "2026-12-28"
        ind["session"] = day
        ind["history"]["dates"].append(day)
        for group in ("close", "pe"):
            for v in ind["history"][group].values():
                v.append(round(v[-1] * 1.01, 2))
        for name, v in ind["indices"].items():
            v["close"], v["pts_chg"] = round(v["close"] * 1.01, 2), round(v["close"] * 0.01, 2)
        extra = [f for f in found(data=d) - BASE if f[0] == "ERROR"
                 and f[1] in ("Index tiles", "Holdings", "Valuations", "Index history")]
        self.assertEqual(extra, [])


class Reader(unittest.TestCase):
    def test_literal(self):
        src = """[1,-2.5,'it\\'s "x"',"a // b", // note\n {k:null,'q':[true,undefined,],},]"""
        self.assertEqual(check.js_literal(src, 0), [1, -2.5, 'it\'s "x"', "a // b", {"k": None, "q": [True, None]}])

    def test_code_is_refused(self):
        with self.assertRaises(ValueError):
            check.js_literal("[f(1)]", 0)

    def test_year_is_the_nearest(self):
        p = check.Page(re.sub(r"var LAST='[\d-]+'", "var LAST='2027-01-05'", PAGE))
        self.assertEqual(p.day("30 Dec"), "2026-12-30")


if __name__ == "__main__":
    unittest.main()
