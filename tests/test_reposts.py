"""Prosinec 2026, druhé kolo: znovu vložené inzeráty, zmizelé z Realinga, falešná rizika v popisu,
stav od kopie z jiného webu a Reality Šumperk bez jediného domu."""

import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

from flip import pipeline
from flip.dedup import clusters_fit, is_repost, same_property
from flip.export import listings_csv
from flip.http import RateLimiter
from flip.insights import _items
from flip.market import MarketView, is_new_build
from flip.model import FetchResult
from flip.scoring import score_listing
from flip.sources import realingo, reality_sumperk
from flip.store import Store
from flip.text import condition_from_text, is_motivated, is_new_build_text, looks_like_wanted, risks

from tests.helpers import config, make, steady_watching
from tests.test_pipeline import CapturingNotifier

START = datetime(2026, 11, 5, 8, tzinfo=timezone.utc)
TEXT = ("Nabízíme k prodeji prostorný byt v udržovaném cihlovém domě s výtahem a velkou společnou zahradou. "
        "Byt má dvě neprůchozí místnosti, samostatnou kuchyň, koupelnu s vanou, komoru na chodbě a sklepní "
        "kóji. V docházkové vzdálenosti je škola, lékař, obchod i zastávka autobusu do centra města.")
OTHER_TEXT = ("Exkluzivně představujeme slunnou bytovou jednotku ve třetím patře panelového domu po revitalizaci. "
              "Okna směřují na jih, podlahy jsou laminátové, jádro zděné a kuchyňská linka na míru. Měsíční "
              "poplatky činí čtyři tisíce korun, dům spravuje družstvo a parkování je možné přímo před vchodem.")


class Case(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.cfg = config()
        self.notifier = CapturingNotifier()
        steady_watching(self)
        self.store.set_now(START)
        for source in ("sreality", "realingo", "bazos", "reality_sumperk"):
            self.store._ensure_health(source)
            self.store.mark_baseline_done(source)

    def run_source(self, *listings, source="sreality", full_scan=True, **kw):
        self.notifier.sent.clear()
        result = FetchResult(list(listings), len(listings) or 1, True, full_scan, **kw)
        with mock.patch.dict(pipeline.SOURCES, {source: SimpleNamespace(fetch_listings=lambda c, k, *r: result)}):
            stats = pipeline.run_source(source, self.cfg, self.notifier, self.store)
        self.assertIsNone(stats.error)
        return list(self.notifier.sent)

    def later(self, **kw):
        self.store.set_now(self.store.now() + timedelta(**kw))

    def save(self, *listings):
        for lst in listings:
            self.store.upsert(lst)


class RepostTests(Case):
    other = make(eid="x", price=5_000_000, area=90, subtype="4+1", description=OTHER_TEXT)

    def test_cheaper_repost_is_a_price_drop_not_a_new_listing(self):
        self.assertEqual(len(self.run_source(make(eid="1", price=3_000_000, description=TEXT), self.other)), 2)
        self.later(days=5)
        sent = self.run_source(make(eid="2", price=2_500_000, description=TEXT), self.other)
        self.assertEqual(len(sent), 1)
        self.assertIn("📉", sent[0])
        self.assertIn("posted again 1×", sent[0])
        self.assertIsNone(self.store.get("sreality", "2")["dup_of"])           # vede nový inzerát
        self.assertEqual([p for p, _ in self.store.price_history("sreality", "2")], [3_000_000, 2_500_000])
        self.later(days=3)                                                     # starý opravdu zmizel
        self.assertEqual(self.run_source(make(eid="2", price=2_500_000, description=TEXT), self.other), [])

    def test_same_price_repost_is_silent_and_counted_in_the_csv(self):
        self.run_source(make(eid="1", description=TEXT))
        self.later(days=5)
        self.assertEqual(self.run_source(make(eid="2", description=TEXT)), [])
        data, n = listings_csv(self.store.conn, self.store.now())
        head, row = data.decode("utf-8-sig").strip().splitlines()
        self.assertEqual((n, row[-1]), (1, "1"))
        self.assertTrue(head.endswith("times_reposted"))

    def test_price_story_continues_in_drops(self):
        self.run_source(make(eid="1", price=3_000_000, description=TEXT))
        self.later(days=5)
        self.run_source(make(eid="2", price=2_500_000, description=TEXT))
        item, = _items(self.store, self.cfg)
        self.assertEqual(item.row["external_id"], "2")
        self.assertEqual([p for p, _ in item.steps], [3_000_000, 2_500_000])

    def test_two_ads_online_together_are_two_flats(self):
        first, second = make(eid="1", description=TEXT), make(eid="2", description=TEXT)
        self.run_source(first, second)
        self.later(days=1)
        self.run_source(first, second)
        self.assertIsNone(self.store.get("sreality", "2")["dup_of"])

    def test_two_ads_online_for_hours_stay_two(self):
        self.run_source(make(eid="1", description=TEXT))
        self.later(hours=2)
        self.run_source(make(eid="1", description=TEXT), make(eid="2", price=1_990_000, description=TEXT))
        self.later(hours=6)
        self.run_source(make(eid="2", price=1_990_000, description=TEXT))
        rows = [self.store.get("sreality", i) for i in "12"]
        self.assertEqual([r["dup_of"] for r in rows], [None, None])

    def test_what_is_not_a_repost(self):
        self.save(make(eid="1", price=3_000_000, description=TEXT))
        self.later(days=5)
        self.save(make(eid="2", price=3_000_000, description=OTHER_TEXT),
                  make(eid="3", price=3_000_000, area=70, description=TEXT),
                  make(eid="4", price=3_000_000, subtype="3+1", description=TEXT),
                  make(eid="5", price=1_500_000, description=TEXT),
                  make(eid="6", price=3_000_000, condition="Novostavba", description=TEXT),
                  make(eid="7", price=3_000_000, town="Zábřeh", description=TEXT),
                  make(eid="8", price=2_800_000, description=TEXT))
        old = self.store.get("sreality", "1")
        same = [i for i in "2345678" if is_repost(old, self.store.get("sreality", i))]
        self.assertEqual(same, ["8"])

    def test_realingo_shows_one_flat_from_two_agencies(self):
        self.save(make("realingo", "1", description=TEXT), make("realingo", "2", description=TEXT),
                  make("realingo", "3", price=2_050_000, description=TEXT))
        a, b, c = (self.store.get("realingo", i) for i in "123")
        self.assertTrue(is_repost(a, b))
        self.assertFalse(is_repost(a, c))
        self.assertTrue(clusters_fit([a], [b]))
        self.assertFalse(clusters_fit([a], [c]))

    def test_house_listed_twice_at_once_needs_the_same_land(self):
        house = dict(kind="dum", subtype="Rodinný", area=86.0, description=TEXT)
        self.save(make(eid="1", land_m2=1282.0, **house), make(eid="2", land_m2=1282.0, **house),
                  make(eid="3", land_m2=900.0, **house), make(eid="4", **house))
        first = self.store.get("sreality", "1")
        self.assertEqual([i for i in "234" if is_repost(first, self.store.get("sreality", i))], ["2"])

    def test_other_site_with_different_street_or_long_gap(self):
        self.save(make("realingo", "1", locality="Želatovská, Šumperk"))
        self.save(make("sreality", "2", locality="Šumperk, Fügnerova", description=TEXT))
        self.assertFalse(same_property(self.store.get("realingo", "1"), self.store.get("sreality", "2")))
        self.later(days=20)
        self.save(make("bazos", "3", description=OTHER_TEXT), make("bazos", "4", description=TEXT))
        old = self.store.get("sreality", "2")
        self.assertFalse(same_property(old, self.store.get("bazos", "3")))
        self.assertTrue(same_property(old, self.store.get("bazos", "4")))


class BackOnlineTests(Case):
    def test_gone_and_back(self):
        flat, other = make(eid="1", description=TEXT), make(eid="x", price=5_000_000, area=90, subtype="4+1")
        self.run_source(flat, other)
        self.later(days=3)
        self.assertIn("🏁", self.run_source(other)[0])
        self.later(days=10)
        sent = self.run_source(make(eid="9", description=TEXT), other)         # vložený znovu, stejná cena
        self.assertEqual(len(sent), 1)
        self.assertIn("🔁 <b>Back online</b>", sent[0])
        self.assertIn("disappeared on", sent[0])
        self.later(hours=1)
        self.assertEqual(self.run_source(make(eid="9", description=TEXT), other), [])


class MovedMessageTests(Case):
    def test_newest_sent_price_wins(self):
        self.save(make(eid="1"), make("bazos", "2"))
        self.store.mark_notified("sreality:1", 3_000_000, 10)
        self.later(days=2)
        self.store.mark_notified("bazos:2", 2_500_000, 20)
        self.store.merge_cluster("bazos:2", "sreality:1")
        self.assertEqual(self.store.notified("sreality:1")["last_notified_price"], 2_500_000)
        self.assertIsNone(self.store.notified("bazos:2"))


class GoneTests(Case):
    def fill(self, source="realingo", n=10):
        towns = ["Šumperk"] * n + ["Olomouc"] * n
        return [make(source, f"{t[0]}{i}", town=t, price=1_000_000 + 700_000 * (i % n), area=30.0 + 7 * (i % n))
                for i, t in enumerate(towns)]

    def test_capped_district_does_not_block_the_others(self):
        ads = self.fill()
        self.save(*ads)
        self.later(days=3)
        missing = {"Š0", "Š1", "O10", "O19"}          # O19 = nad stropem prošlých stran
        for a in ads:
            if a.external_id not in missing:
                self.store.upsert(a)
        gone = self.store.mark_gone("realingo", ["byt"], {"Šumperk": None, "Olomouc": 6_000_000})
        self.assertEqual({r["external_id"] for r in gone}, {"Š0", "Š1", "O10"})
        self.assertEqual(self.store.mark_gone("realingo", ["byt"], {}), [])

    def test_site_error_guard_stops_blocking_after_a_week(self):
        ads = self.fill("sreality")
        self.save(*ads)
        self.later(days=3)
        self.save(*ads[:10])
        self.assertEqual(self.store.mark_gone("sreality", ["byt"]), [])        # polovina naráz = chyba webu
        self.later(days=8)
        self.save(*ads[:10])
        self.assertEqual(len(self.store.mark_gone("sreality", ["byt"])), 10)

    def test_no_message_about_ads_gone_long_ago(self):
        keep = make("realingo", "k", price=5_000_000, area=90, subtype="4+1")
        self.run_source(make("realingo", "1", description=TEXT), keep, source="realingo", full_scan=False)
        self.later(days=30)
        self.store._fix_gone_quiet()
        self.later(hours=1)
        self.assertEqual(self.run_source(keep, source="realingo", full_scan=False, covered={"Šumperk": None}), [])
        self.assertIsNotNone(self.store.get("realingo", "1")["gone_at"])

    def test_realingo_reports_how_far_it_read(self):
        def item(i, price):
            return {"id": i, "price": {"total": price}}
        pages = {"Šumperk": [[item(1, 1), item(2, 2)], []], "Olomouc": [[item(3, 5)], [item(4, 9)]], "Přerov": [[]]}
        sel = realingo.load_selectors()
        with mock.patch.object(realingo, "build_list_url", lambda s, d, p: (d, p)), \
             mock.patch.object(realingo, "polite_get", lambda c, url, **k: SimpleNamespace(text=url)), \
             mock.patch.object(realingo, "load_selectors", lambda: sel), \
             mock.patch.object(realingo, "_handle_item", lambda *a, **k: None), \
             mock.patch.object(realingo, "parse_next_data", lambda text: text), \
             mock.patch.object(realingo, "list_items", lambda data: pages[data[0]][data[1] - 1]):
            res = realingo.fetch_listings(config(realingo_districts=list(pages), realingo_max_pages=2), set())
        self.assertFalse(res.full_scan)
        self.assertEqual(res.covered, {"Šumperk": None, "Olomouc": 9})


class ClusterFactsTests(Case):
    def test_condition_from_the_copy_on_sreality(self):
        self.save(make("realingo", "1", area=None, description=TEXT), make("sreality", "2", condition="Novostavba"))
        self.store.set_dup_of("sreality", "2", "realingo:1")
        row, = self.store.with_cluster_facts([self.store.get("realingo", "1")])
        self.assertEqual((row["building_condition"], row["area_m2"]), ("Novostavba", 60.0))
        lst = make("realingo", "1", area=None)
        self.store.fill_from_cluster(lst)
        self.assertEqual(lst.building_condition, "Novostavba")
        self.assertIsNone(self.store.get("realingo", "1")["building_condition"])     # do DB se nezapisuje
        self.assertEqual(pipeline.eligible(lst, self.cfg), not self.cfg.skip_new_builds)


class KindTests(Case):
    flats = [make("reality_sumperk", f"f{i}", price=1_500_000 + 90_000 * i, area=30.0 + 5 * i) for i in range(25)]
    houses = [make("reality_sumperk", f"h{i}", kind="dum", subtype="Rodinný", price=2_000_000 + 190_000 * i,
                   area=80.0 + 10 * i) for i in range(12)]

    def test_source_without_houses_warns_once(self):
        self.run_source(*self.flats, source="reality_sumperk")
        sent = []
        for _ in range(5):
            self.later(hours=20)
            sent += self.run_source(*self.flats, source="reality_sumperk")
        self.assertEqual(len(sent), 1)
        self.assertIn("shows no houses", sent[0])

    def test_first_houses_come_as_one_summary(self):
        self.run_source(*self.flats, source="reality_sumperk")
        self.later(hours=1)
        sent = self.run_source(*self.flats, *self.houses, source="reality_sumperk")
        self.assertIn("Now watching Reality Šumperk", sent[0])
        self.assertIn("0 flats and 12 houses", sent[0])
        self.assertLessEqual(len(sent), 1 + pipeline.HOT_DETAIL_ON_BASELINE)
        self.later(hours=1)
        self.assertEqual(self.run_source(*self.flats, *self.houses, source="reality_sumperk"), [])

    def test_broken_house_page_does_not_stop_flats(self):
        def get(client, url, **kw):
            return None if "rodinne-domy" in url else SimpleNamespace(text="")
        with mock.patch.object(reality_sumperk, "polite_get", get), \
             mock.patch.object(reality_sumperk, "RateLimiter", lambda: RateLimiter()):
            res = reality_sumperk.fetch_listings(self.cfg, set())
        self.assertFalse(res.full_scan)
        self.assertEqual(res.full_kinds, {"byt"})

    def test_missing_kind_is_never_marked_gone(self):
        self.run_source(*self.flats, *self.houses, source="reality_sumperk")
        self.later(days=20)
        self.run_source(*self.flats, source="reality_sumperk")
        self.assertIsNone(self.store.get("reality_sumperk", "h1")["gone_at"])


class HotTests(unittest.TestCase):
    def test_no_fire_when_our_own_estimate_is_a_loss(self):
        def view(arv):
            return MarketView(median_ppm2=20_000, comps_n=10, scope="town", arv_ppm2=arv, arv_n=10)
        house = make(kind="dum", subtype="Rodinný", price=1_500_000, area=300.0, condition="Před rekonstrukcí")
        loss, win = (score_listing(house, view(arv), config(hot_score=55)) for arv in (25_000, 60_000))
        self.assertLess(loss.estimate.margin, 0)
        self.assertGreaterEqual(loss.score, 55)
        self.assertFalse(loss.hot)
        self.assertTrue(win.hot)


class TextTests(unittest.TestCase):
    def test_condition(self):
        for text, want in (("Dům určený ke kompletní rekonstrukci", "needs_reno"),
                           ("Byt je v původním stavu", "original"),
                           ("Byt po kompletní rekonstrukci", "renovated"),
                           ("Hezký byt v centru", None)):
            self.assertEqual(condition_from_text(text), want, text)

    def test_seller_and_risks(self):
        self.assertFalse(is_motivated("Nové rozvody vody a elektřiny"))
        self.assertTrue(is_motivated("Prodej z důvodu rozvodu, spěchá"))
        self.assertEqual(risks("Dům má půdu vhodnou k půdní vestavbě", "dum"), [])
        self.assertEqual(risks("Součástí prodeje je podíl na společné zahradě", "byt"), [])
        self.assertEqual(risks("Prodej podílu 1/2 na rodinném domě", "dum"), ["share"])

    def test_wanted(self):
        self.assertTrue(looks_like_wanted("Koupím byt v Šumperku, platím hotově"))
        self.assertTrue(looks_like_wanted("Hledám ke koupi menší dům"))
        self.assertFalse(looks_like_wanted("Prodám byt. Hledám rychlé jednání"))

    def test_new_build(self):
        self.assertTrue(is_new_build_text("Prodej bytu v novostavbě bytového domu"))
        self.assertFalse(is_new_build_text("Dům k demolici, pozemek vhodný pro novostavbu"))
        self.assertTrue(is_new_build(None, "Prodej bytu v novostavbě bytového domu"))
        self.assertFalse(is_new_build("Velmi dobrý", "Prodej bytu v novostavbě bytového domu"))


class RepairTests(Case):
    def test_wanted_ads_leave_the_towns(self):
        self.save(make("bazos", "1", description="Koupím byt v Šumperku"), make("bazos", "2", description=TEXT))
        self.store._fix_wanted()
        self.assertEqual([self.store.get("bazos", i)["town"] for i in "12"], [None, "Šumperk"])

    def test_wrong_copies_on_another_street_are_split_and_sent(self):
        self.save(make("realingo", "1", locality="Želatovská, Šumperk"),
                  make("sreality", "2", locality="Šumperk, Fügnerova", description=TEXT),
                  make("bazos", "3", locality="Šumperk 787 01", description=TEXT))
        for key in (("sreality", "2"), ("bazos", "3")):
            self.store.set_dup_of(*key, "realingo:1")
        self.store._fix_other_street()
        self.assertEqual(self.store.get("bazos", "3")["dup_of"], "realingo:1")     # ulici neuvádí -> beze změny
        self.store.set_dup_of("bazos", "3", None)
        self.store._fix_other_street()
        self.assertIsNone(self.store.get("sreality", "2")["dup_of"])
        self.assertIn("sreality:2", self.store.meta_get("unhidden"))

    def test_stored_reposts_are_joined_quietly(self):
        self.save(make(eid="1", price=3_000_000, description=TEXT))
        self.store.mark_notified("sreality:1", 3_000_000, 10)
        self.later(days=5)
        self.save(make(eid="2", price=2_500_000, description=TEXT))
        self.store.mark_notified("sreality:2", 2_500_000, 10)
        self.store.add_favorite("sreality:1", "note")
        self.store._fix_reposts()
        a, b = (self.store.get("sreality", i) for i in "12")
        self.assertEqual({a["dup_of"], b["dup_of"]} - {None}, {a["dup_of"] or b["dup_of"]})
        key = self.store.cluster_of("sreality", "2")
        self.assertEqual(self.store.notified(key)["last_notified_price"], 2_500_000)
        self.assertTrue(self.store.is_favorite(key))


if __name__ == "__main__":
    unittest.main()
