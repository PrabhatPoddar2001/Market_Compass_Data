"""Tests for news_check.py: python -m unittest discover -s dashboard"""
import copy
import unittest

from news_check import SLOTS, review
from test_check import DATA

NOTE = {"slot": "asia", "kind": "cause", "claim": "Reuters says chip shares fell 2.1% on export curbs.",
        "quote": "chip shares fell 2.1% after new export curbs", "outlet": "Reuters",
        "url": "https://www.reuters.com/markets/asia/close-2026-12-24", "published": "2026-12-24", "read": "page"}
NEWS = {"sessions": {"india": "2026-12-24", "us": "2026-12-24"},
        "notes": [{**NOTE, "slot": s} for s in sorted(SLOTS)], "gaps": [], "closes": {},
        "mcx_gold": {"value": 125000, "date": "2026-12-24", "url": "https://www.angelone.in/news/gold",
                     "quote": "gold settled at Rs 1,25,000 per 10 grams"},
        "india_10y": {"value": 6.9, "date": "2026-12-24", "url": "https://www.livemint.com/market/bonds",
                      "quote": "the 10-year yield ended at 6.90%"}}


def errors(change=None, **top):
    n = copy.deepcopy(NEWS)
    n["notes"][0].update(change or {})
    n.update(top)
    return [f for f in review(n, copy.deepcopy(DATA), today="2026-12-26") if f[0] == "ERROR"]


class News(unittest.TestCase):
    def test_good_notes_pass(self):
        self.assertEqual(errors(), [])

    def test_bad_notes_fail(self):
        for change in ({"claim": "Shares fell 3.1%."}, {"published": "2026-12-20"}, {"published": "2027-01-02"},
                       {"url": "https://www.reuters.com/"}, {"url": "https://someblog.example/markets/close"},
                       {"url": "https://notreuters.com/markets/close"}, {"quote": ""}, {"quote": "word " * 31},
                       {"read": "memory"}, {"slot": "crypto"}, {"slot": "holdings"}):
            with self.subTest(change):
                self.assertTrue(errors(change))

    def test_wrong_session(self):
        self.assertTrue(errors(sessions={"india": "2026-12-23", "us": "2026-12-24"}))

    def test_silent_gap(self):
        self.assertTrue(errors(notes=NEWS["notes"][1:]))
        slot = NEWS["notes"][0]["slot"]
        self.assertEqual(errors(notes=NEWS["notes"][1:], gaps=[{"slot": slot, "tried": "x"}]), [])

    def test_a_worked_out_price_is_refused(self):
        self.assertTrue(errors(mcx_gold={**NEWS["mcx_gold"], "value": 124591, "quote": "gold rose Rs 852 to Rs 1,25,443"}))

    def test_future_or_odd_gold(self):
        self.assertTrue(errors(mcx_gold={**NEWS["mcx_gold"], "date": "2026-12-25"}))
        self.assertTrue(errors(mcx_gold={**NEWS["mcx_gold"], "value": 3600}))


if __name__ == "__main__":
    unittest.main()
