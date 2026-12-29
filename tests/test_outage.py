"""Výpadek Sreality 16.–29. 12. 2026: cena jako desetinné číslo shodila celý běh, ten se ale
zapsal jako úspěšný. Testy hlídají příčinu, varování i tichý návrat po výpadku."""

import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

from flip import pipeline
from flip.export import cmd_status
from flip.model import FetchResult
from flip.notifier import split_message, visible_len
from flip.sanity import clean
from flip.sources import sreality
from flip.store import Store

from tests.helpers import config, make
from tests.test_pipeline import CapturingNotifier

START = datetime(2026, 12, 1, 8, tzinfo=timezone.utc)


def estate(i=1, price=4_990_000.0):
    return {"hash_id": i, "price_czk": price, "price_czk_m2": price / 60, "category_main_cb": {"value": 1},
            "category_sub_cb": {"name": "2+1"}, "locality": {"city": "Šumperk", "city_seo_name": "sumperk"}}


class FloatPriceTests(unittest.TestCase):
    def test_decimal_price_from_sreality(self):
        lst = clean(sreality.normalize_search(estate()))
        self.assertEqual(lst.price, 4_990_000)
        self.assertIsInstance(lst.price, int)

    def test_decimal_placeholder_is_still_recognised(self):
        self.assertIsNone(clean(sreality.normalize_search(estate(price=13_987_654.0))).price)


class OutageCase(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.cfg = config()
        self.notifier = CapturingNotifier()
        self.store.set_now(START)

    def run_source(self, listings, *, source="sreality", complete=True, full_scan=True):
        result = FetchResult(list(listings), len(listings) or 5, complete, full_scan)
        with mock.patch.dict(pipeline.SOURCES, {source: SimpleNamespace(fetch_listings=lambda c, k, *r: result)}):
            return pipeline.run_source(source, self.cfg, self.notifier, self.store)

    def listings(self, n=12, **kw):
        # různé ulice i ceny, ať se nespojí jako duplicity
        return [make(eid=f"a{i}", price=2_000_000 + i * 50_000, **kw) for i in range(n)]

    def later(self, **kw):
        self.store.set_now(self.store.now() + timedelta(**kw))


class SilentFailureTests(OutageCase):
    def test_crash_while_saving_is_a_failure_and_warns_once(self):
        self.run_source(self.listings())
        self.notifier.sent.clear()
        with mock.patch.object(pipeline, "clean", side_effect=ValueError("invalid literal for int(): '.'")):
            for _ in range(5):
                self.later(minutes=30)
                stats = self.run_source(self.listings())
        self.assertIn("could not be read", stats.error)
        self.assertEqual(len(self.notifier.sent), 1)
        self.assertIn("nothing saved, 3 runs in a row", self.notifier.sent[0])
        self.assertIn("invalid literal", self.notifier.sent[0])
        self.run_source(self.listings())             # opraveno -> zase zdravý
        row = self.store.conn.execute("SELECT * FROM source_health WHERE source = 'sreality'").fetchone()
        self.assertEqual((row["consecutive_failures"], row["warning_sent"], row["last_error"]), (0, 0, None))

    def test_one_bad_listing_does_not_stop_the_rest(self):
        real = clean
        def flaky(lst):
            if lst.external_id == "a3":
                raise ValueError("boom")
            return real(lst)
        with mock.patch.object(pipeline, "clean", side_effect=flaky):
            stats = self.run_source(self.listings())
        self.assertIsNone(stats.error)
        self.assertEqual(len(self.store.known_ids("sreality")), 11)

    def test_source_that_answers_but_saves_nothing_for_a_day(self):
        self.run_source(self.listings())
        self.notifier.sent.clear()
        self.later(hours=20)
        self.assertIsNone(self.run_source([]).error)       # chvíli prázdno = nic divného
        self.later(hours=5)
        for _ in range(3):
            stats = self.run_source([])
        self.assertIn("no listing saved since 2026-12-01 08:00", stats.error)
        self.assertEqual(len(self.notifier.sent), 1)

    def test_status_shows_a_source_that_saves_nothing(self):
        self.run_source(self.listings())
        self.notifier.sent.clear()
        cmd_status({}, self.store, self.cfg, self.notifier)
        self.assertIn("✅ Sreality", self.notifier.sent[-1])
        self.assertIn("12 listings seen in 24 h", self.notifier.sent[-1])
        self.later(days=13)
        self.store.record_success("sreality")              # tak to vypadalo v prosinci
        cmd_status({}, self.store, self.cfg, self.notifier)
        self.assertIn("⚠️ Sreality", self.notifier.sent[-1])
        self.assertIn("nothing saved since 01.12. 08:00", self.notifier.sent[-1])


class RecoveryTests(OutageCase):
    def setUp(self):
        super().setUp()
        self.old = self.listings()
        self.run_source(self.old)
        self.notifier.sent.clear()
        self.later(days=13)
        cheaper = [make(eid=f"a{i}", price=1_700_000 + i * 50_000) for i in range(6)]    # 6 zlevnilo
        fresh = [make(eid=f"n{i}", price=2_010_000 + i * 50_000, town="Zábřeh") for i in range(20)]
        self.back = cheaper + fresh                         # a6–a11 mezitím zmizely

    def test_one_summary_instead_of_a_flood(self):
        self.run_source(self.back)
        self.assertEqual(len([m for m in self.notifier.sent if "🔄" in m]), 1)
        text = self.notifier.sent[0]
        self.assertIn("Sreality is back after 13 days without data", text)
        self.assertIn("20 new listings and 6 price drops", text)
        self.assertIn("📉 −15 %", text)
        self.assertFalse([m for m in self.notifier.sent[1:] if not m.startswith("🔥")])
        # další běh už nic neopakuje a nová nabídka přijde normálně
        self.notifier.sent.clear()
        self.later(minutes=30)
        self.run_source(self.back + [make(eid="z", town="Mohelnice", price=1_900_000)])
        self.assertEqual(len(self.notifier.sent), 1)
        self.assertIn("Mohelnice", self.notifier.sent[0])

    def test_failed_summary_is_retried(self):
        self.notifier.fail = True
        self.run_source(self.back)
        self.notifier.fail = False
        self.later(minutes=30)
        self.run_source(self.back)
        self.assertIn("back after 13 days", self.notifier.sent[0])
        self.assertIn("20 new listings and 6 price drops", self.notifier.sent[0])

    def test_summary_waits_for_the_complete_list(self):
        self.run_source(self.back[:10], complete=False)
        self.assertEqual(self.notifier.sent, [])
        self.later(minutes=30)
        self.run_source(self.back)
        self.assertIn("20 new listings and 6 price drops", self.notifier.sent[0])

    def test_gone_only_after_48_hours_of_watching_again(self):
        self.run_source(self.back)
        self.assertIsNone(self.store.get("sreality", "a8")["gone_at"])
        for _ in range(2):
            self.later(hours=25)
            self.run_source(self.back)
        self.assertIsNotNone(self.store.get("sreality", "a8")["gone_at"])

    def test_new_ones_count_as_already_listed(self):
        self.run_source(self.back)
        self.assertEqual(self.store.get("sreality", "n1")["seen_at_start"], 1)

    def test_new_listings_are_not_taken_by_the_update_summary(self):
        """Aktualizace a návrat Sreality přišly naráz: nové inzeráty patří do shrnutí o návratu."""
        old = make(eid="old", price=4_100_000, area=95, subtype="4+1")
        self.store.upsert(old)
        self.store.conn.execute("UPDATE listings SET first_seen = ?, last_seen = ? WHERE external_id = 'old'",
                                (START.isoformat(timespec="seconds"),) * 2)
        self.store.meta_set("catch_up", "1")
        self.notifier.sent.clear()
        self.run_source([old, *self.back])
        self.assertIn("is back after", self.notifier.sent[0])
        self.assertFalse(any("After the update" in m for m in self.notifier.sent))
        self.later(minutes=30)
        self.notifier.sent.clear()
        self.run_source([old, *self.back])
        self.assertIn("After the update: 1 listing", self.notifier.sent[0])

    def test_short_gap_is_not_an_outage(self):
        store = Store(":memory:")
        self.addCleanup(store.close)
        store.set_now(START)
        store.upsert(make(eid="1"))
        store.set_now(START + timedelta(hours=30))
        self.assertIsNone(store.outage_since("sreality"))


class GoneDigestTests(OutageCase):
    def setUp(self):
        super().setUp()
        self.cfg.include_houses = False              # jen byty -> žádné varování, že chybí domy

    def test_many_gone_at_once_is_one_message(self):
        everything = self.listings(40)
        self.run_source(everything)
        self.store.add_favorite("sreality:a0")
        self.notifier.sent.clear()
        for _ in range(3):
            self.later(hours=25)
            self.run_source(everything[11:])          # 11 zmizelo, jedna z nich oblíbená
        self.assertEqual(len(self.notifier.sent), 2)
        self.assertTrue(any("Favourite" in m for m in self.notifier.sent))
        digest = next(m for m in self.notifier.sent if "Favourite" not in m)
        self.assertIn("10 listings you were sent are gone", digest)

    def test_few_gone_stay_separate(self):
        everything = self.listings(40)
        self.run_source(everything)
        self.notifier.sent.clear()
        for _ in range(3):
            self.later(hours=25)
            self.run_source(everything[2:])
        self.assertEqual(len(self.notifier.sent), 2)


class SplitTests(unittest.TestCase):
    def test_links_do_not_count_and_never_break(self):
        line = '• Flat · Šumperk — <a href="https://example.test/' + "x" * 150 + '">open</a>'
        text = "\n".join([line] * 30)
        self.assertGreater(len(text), 4096)
        self.assertEqual(split_message(text), [text])      # viditelně krátké -> jedna celá zpráva

    def test_long_text_splits_between_lines(self):
        text = "<b>Head</b>\n<pre>\n" + "\n".join(f"row {i} " + "y" * 60 for i in range(150)) + "\n</pre>\n<i>end</i>"
        parts = split_message(text)
        self.assertGreater(len(parts), 1)
        for p in parts:
            self.assertLessEqual(visible_len(p), 4096)
            for tag in ("pre", "b", "i"):
                self.assertEqual(p.count(f"<{tag}>"), p.count(f"</{tag}>"))
        self.assertEqual(sum(p.count("row ") for p in parts), 150)


if __name__ == "__main__":
    unittest.main()
