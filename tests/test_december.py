"""Prosinec 2026: opravy podle analýzy 5 600 inzerátů z NAS (falešné 🔥, schované nabídky,
skrytá cena na Realingu, vesnice pod jménem města, vymyšlené ceny)."""

import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

from flip import pipeline
from flip.dedup import is_duplicate, street_stems, streets, text_similarity, text_streets
from flip.market import MarketData, MarketView, analyze
from flip.model import FetchResult
from flip.notifier import format_new
from flip.sanity import bogus_price_reason, clean, is_placeholder_price, priced_in_euro
from flip.scoring import score_listing
from flip.sources import bazos, realingo
from flip.store import Store

from tests.helpers import config, make, steady_watching
from tests.test_pipeline import CapturingNotifier

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)

# dva skutečně různé popisy bytů 3+1 v Šumperku (z prosincových dat, zkrácené)
TEXT_A = ("Nabízíme k prodeji prostorný byt o dispozici 3+1 a výměře 72 m², který se nachází v 1. nadzemním "
          "podlaží domu na ulici Gen. Svobody v Šumperku. Velkou výhodou je zděné jádro, nová plastová okna, "
          "sklep a možnost parkování přímo před domem. Byt je ihned volný a vhodný k bydlení i pronájmu.")
TEXT_B = ("Prostorný byt 3+1 se třemi neprůchozími pokoji v cihlovém domě v Šumperku, ul. Revoluční. Kdo hledá "
          "prostorný byt s velkorysou výměrou, praktickou dispozicí a příjemným okolím, bude spokojen. Součástí "
          "je lodžie, komora a společná prádelna, dům prošel zateplením a výměnou výtahu loni na jaře.")


def _rows(store: Store, kind: str = "byt") -> MarketData:
    return MarketData(store.market_rows(kind=kind, window_days=365, in_area_only=False))


def _store_with(*listings) -> Store:
    store = Store(":memory:")
    for lst in listings:
        store.upsert(lst)
    return store


class MarketFairnessTests(unittest.TestCase):
    def test_new_builds_are_left_out(self):
        store = _store_with(*[make(eid=f"r{i}", price=3_000_000, condition="Po rekonstrukci") for i in range(5)],
                            *[make(eid=f"n{i}", price=6_000_000, condition="Novostavba") for i in range(5)])
        view = analyze(make(eid="x"), _rows(store), min_comps=3)
        self.assertEqual((view.median_ppm2, view.comps_n, view.arv_ppm2), (50_000, 5, 50_000))

    def test_to_renovate_is_compared_with_to_renovate(self):
        # byt k opravě je vždycky levnější než medián všech -> dřív vypadal "levně" jen proto, že je k opravě
        store = _store_with(*[make(eid=f"p{i}", price=1_800_000, condition="Před rekonstrukcí") for i in range(5)],
                            *[make(eid=f"r{i}", price=3_000_000, condition="Po rekonstrukci") for i in range(5)])
        subject = make(eid="x", price=1_620_000, condition="Před rekonstrukcí")
        view = analyze(subject, _rows(store), min_comps=3)
        self.assertEqual((view.basis, view.median_ppm2, view.arv_ppm2), ("needs_reno", 30_000, 50_000))
        res = score_listing(subject, view, config())
        self.assertAlmostEqual(res.vs_median_pct, -10.0)
        self.assertIn("5 similar to-renovate in Šumperk", format_new(subject, res))

    def test_small_town_is_not_compared_with_city_prices(self):
        # Moravský Beroun: ARV se dřív bral z hotových bytů v Olomouci (100k/m²) -> marže +100 % a 🔥
        olomouc = [make(eid=f"o{i}", town="Olomouc", price=6_000_000, condition="Po rekonstrukci") for i in range(5)]
        olomouc += [make(eid=f"q{i}", town="Olomouc", price=4_200_000, condition="Před rekonstrukcí") for i in range(5)]
        beroun = [make(eid=f"b{i}", town="Moravský Beroun", price=1_200_000, condition="Před rekonstrukcí")
                  for i in range(5)]
        market = _rows(_store_with(*olomouc, *beroun))
        self.assertAlmostEqual(market.level("Olomouc"), 85_000)
        self.assertAlmostEqual(market.level("Moravský Beroun"), 20_000)
        subject = make(eid="x", town="Moravský Beroun", price=1_080_000, condition="Před rekonstrukcí")
        view = analyze(subject, market, min_comps=3)
        self.assertEqual((view.arv_scope, view.arv_adjusted), ("okres", True))
        self.assertAlmostEqual(view.arv_ppm2, 100_000 * 20_000 / 85_000)
        res = score_listing(subject, view, config())
        self.assertLess(res.estimate.margin, 0)
        self.assertFalse(res.hot)
        self.assertIn("scaled to Moravský Beroun prices", format_new(subject, res))

    def test_comp_far_from_its_town_level_is_a_data_error(self):
        store = _store_with(*[make(eid=f"s{i}", price=2_400_000) for i in range(6)],
                            make(eid="eur", price=300_000))                       # 5k/m² v Šumperku
        market = _rows(store)
        self.assertNotIn(("sreality", "eur"), {c.key for c in market.comps})
        self.assertEqual(analyze(make(eid="x"), market, min_comps=3).median_ppm2, 40_000)

    def test_one_project_with_many_units_counts_once(self):
        # Lipová-lázně: 9 "horských apartmánů" jednoho projektu po ~97k/m² zvedlo hladinu obce na 61k
        project = "Nabízíme k prodeji zařízený horský apartmán v Jeseníkách. Apartmán č. {} o dispozici 1+kk."
        units = [make(eid=f"a{i}", town="Lipová-lázně", price=5_820_000, description=project.format(i))
                 for i in range(9)]
        texts = ["Prodám byt po babičce, klidné místo u lesa, nutná výměna oken a koupelny.",
                 "Byt v cihlovém domě nedaleko lázní, druhé patro, sklep a kolárna k dispozici.",
                 "Nabízím menší byt se zahrádkou, vhodný jako chata na víkendy i k bydlení.",
                 "Světlý byt s balkonem a výhledem na hory, dům po zateplení, nízké náklady.",
                 "Rodinný důvod prodeje: byt s garáží, dvě minuty od autobusu, ihned volný."]
        others = [make(eid=f"o{i}", town="Lipová-lázně", price=1_800_000 + i * 30_000, description=text)
                  for i, text in enumerate(texts)]
        market = _rows(_store_with(*units, *others))
        self.assertLess(market.level("Lipová-lázně"), 35_000)
        view = analyze(make(eid="x", town="Lipová-lázně"), market, min_comps=3)
        self.assertEqual(view.comps_n, 6)                     # 5 bytů + projekt jako jeden


class SuspiciousPriceTests(unittest.TestCase):
    def test_price_far_below_similar_is_no_bargain(self):
        # Realingo "136 192 Kč" za dům v Přerově vycházel jako 🔥 s marží +112 %
        lst = make(price=300_000, area=60, condition="Před rekonstrukcí")
        view = MarketView(median_ppm2=40_000, comps_n=8, scope="town", arv_ppm2=60_000, arv_n=6, arv_scope="town")
        res = score_listing(lst, view, config())
        self.assertTrue(res.price_suspect)
        self.assertIsNone(res.estimate)
        self.assertIsNone(res.signals["cena"])
        self.assertFalse(res.hot)
        self.assertIn("suspiciously low", format_new(lst, res))
        cfg = config(price_max=100_000)                        # ani jako "dražší, ale levný za m²"
        self.assertFalse(pipeline.within_budget(lst, res, cfg))

    def test_placeholder_and_euro_prices(self):
        self.assertTrue(is_placeholder_price(13_987_654))
        self.assertTrue(is_placeholder_price(1_234_567))
        self.assertFalse(is_placeholder_price(5_999_999))
        self.assertFalse(is_placeholder_price(3_450_000))
        self.assertTrue(priced_in_euro(188_000, "Prodej bytu 3+1. Cena v EUR 188 000, k jednání."))
        self.assertTrue(priced_in_euro(95_000, "cena 95.000 € včetně vybavení"))
        self.assertFalse(priced_in_euro(950_000, "Cena 950 000 Kč (cca 38 000 €)"))
        self.assertFalse(priced_in_euro(3_500_000, "nová EURO okna, cena 3 500 000"))
        self.assertEqual(bogus_price_reason(13_987_654, None), "placeholder")
        self.assertIsNone(clean(make(price=13_987_654)).price)
        self.assertIsNone(clean(make(source="bazos", price=188_000, description="Cena v EUR 188 000")).price)


class TownByPostcodeTests(unittest.TestCase):
    def test_village_under_city_name_is_out(self):
        sel = bazos.load_selectors()
        item = {"href": "/inzerat/1/x.php", "title": "Prodej RD Šumvald", "description": "dům 120 m2",
                "price_text": "2 500 000 Kč", "location_text": "Olomouc", "psc": "783 85"}
        self.assertIsNone(bazos.to_listing(item, "dum", sel["base_url"]).town)       # dřív "Olomouc"
        item["psc"] = "783 01"                                                       # skutečná část Olomouce
        self.assertEqual(bazos.to_listing(item, "dum", sel["base_url"]).town, "Olomouc")
        item["psc"] = "783 65"
        self.assertEqual(bazos.to_listing(item, "dum", sel["base_url"]).town, "Hlubočky")

    def test_realingo_address_with_postcode(self):
        self.assertIsNone(realingo.town_of_address("788 25, Šumperk"))              # Branná
        self.assertEqual(realingo.town_of_address("Šumperk, 787 01"), "Šumperk")
        self.assertEqual(realingo.town_of_address("Zábřežská 5, Šumperk"), "Šumperk")


class DedupTextTests(unittest.TestCase):
    def flat(self, source, eid, text, locality="Šumperk", price=3_490_000, area=72.0):
        return make(source, eid, price=price, area=area, subtype="3+1", locality=locality, description=text)

    def row(self, lst):
        return {"source": lst.source, "kind": lst.kind, "town": lst.town, "price": lst.price, "area_m2": lst.area_m2,
                "subtype": lst.subtype, "locality": lst.locality, "description": lst.description}

    def test_different_descriptions_are_different_flats(self):
        a = self.flat("sreality", "1", TEXT_A, "Šumperk, Šumperk, Gen. Svobody")
        b = self.flat("realingo", "2", TEXT_B, "Revoluční 1681, Šumperk", price=3_500_000, area=73.0)
        self.assertLess(text_similarity(a.description, b.description), 0.1)
        self.assertFalse(is_duplicate(b, self.row(a)))                 # dřív spojené -> B se neposlal
        b.description = TEXT_B.replace("ul. Revoluční", "ul. Gen. Svobody")
        b.locality = "Šumperk"
        self.assertTrue(is_duplicate(b, self.row(a)))                  # jiný text, ale stejná ulice

    def test_same_text_matches_even_without_size(self):
        a = self.flat("sreality", "1", TEXT_A)
        b = self.flat("bazos", "2", "Prodej bytu 3+1 Šumperk " + TEXT_A, area=None, price=3_450_000)
        self.assertTrue(is_duplicate(b, self.row(a)))
        b.price = 3_200_000                                            # bez plochy jen skoro stejná cena
        self.assertFalse(is_duplicate(b, self.row(a)))

    def test_street_names(self):
        self.assertEqual(streets("Přerov, Přerov I-Město, Želatovská"), {"zelatovska"})
        self.assertEqual(streets("Bludov, okres Šumperk"), set())
        self.assertEqual(text_streets("Byt na ul. Pod Senovou v Šumperku"), {"pod senovou"})
        self.assertEqual(text_streets("byt na Lidické ulici, 2. patro"), {"lidicke"})
        self.assertTrue(street_stems("Šumperk, Šumperk, Lidická", None) & street_stems(None, "na Lidické ulici"))


class ClusterTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.store.set_now(T0)

    def test_merge_moves_members_alert_and_favourite(self):
        for lst in (make(eid="s"), make("realingo", "r"), make("bazos", "b")):
            self.store.upsert(lst)
        self.store.set_dup_of("bazos", "b", "realingo:r")
        self.store.mark_notified("realingo:r", 2_000_000, 50)
        self.store.add_favorite("realingo:r", "pěkný")
        self.store.merge_cluster("realingo:r", "sreality:s")
        self.assertEqual(self.store.cluster_of("bazos", "b"), "sreality:s")
        self.assertEqual(self.store.cluster_of("realingo", "r"), "sreality:s")
        self.assertIsNotNone(self.store.notified("sreality:s"))
        self.assertIsNone(self.store.notified("realingo:r"))
        self.assertTrue(self.store.is_favorite("sreality:s"))
        self.assertEqual(self.store.favorites()[0]["note"], "pěkný")

    def test_reroot_keeps_the_number_of_the_property(self):
        self.store.upsert(make(eid="s"))
        self.store.upsert(make("realingo", "r"))
        self.store.set_dup_of("realingo", "r", "sreality:s")
        self.store.mark_notified("sreality:s", 2_000_000, 50)
        number = self.store.code_of("sreality:s")
        self.store.reroot_cluster("sreality:s", "realingo:r")
        self.assertEqual(self.store.cluster_of("sreality", "s"), "realingo:r")
        self.assertEqual(self.store.code_of("realingo:r"), number)
        self.assertEqual(self.store.by_code(number)["external_id"], "r")
        self.assertIsNotNone(self.store.notified("realingo:r"))


class FixupTests(unittest.TestCase):
    """Jednorázové opravy uložených dat při prvním spuštění nové verze."""

    def test_old_database_is_repaired_once(self):
        path = os.path.join(tempfile.mkdtemp(), "flip.db")
        store = Store(path)
        store.set_now(T0)
        store.upsert(make("bazos", "village", town="Olomouc", locality="Olomouc 783 85"))     # Šumvald
        store.upsert(make("bazos", "city", town="Olomouc", locality="Olomouc 783 01"))
        store.upsert(make(eid="fake", town="Vikýřovice", price=13_987_654, kind="dum", subtype="Rodinný", area=150))
        store.upsert(make(eid="a", price=3_490_000, area=72, subtype="3+1", description=TEXT_A,
                          locality="Šumperk, Šumperk, Gen. Svobody"))
        store.upsert(make("realingo", "b", price=3_500_000, area=73, subtype="3+1", description=TEXT_B,
                          locality="Revoluční 1681, Šumperk"))
        store.set_dup_of("realingo", "b", "sreality:a")                # staré falešné spojení
        store.upsert(make(eid="nop", price=None))
        store.mark_notified("sreality:nop", None, 40)                  # zpráva šla bez ceny…
        store.upsert(make(eid="nop", price=2_100_000))                 # …a cenu už známe
        store.conn.execute("DELETE FROM meta")                         # jako DB ze starší verze
        store.conn.commit()
        store.close()

        store = Store(path)
        self.assertIsNone(store.get("bazos", "village")["town"])
        self.assertEqual(store.get("bazos", "city")["town"], "Olomouc")
        self.assertIsNone(store.get("sreality", "fake")["price"])
        self.assertNotIn(13_987_654, [p for p, _ in store.price_history("sreality", "fake")])
        self.assertIsNone(store.get("realingo", "b")["dup_of"])
        self.assertIn("realingo:b", store.meta_get("unhidden"))
        self.assertEqual(store.notified("sreality:nop")["last_notified_price"], 2_100_000)
        self.assertIsNotNone(store.meta_get("catch_up"))
        store.meta_set("catch_up", None)
        store.close()
        store = Store(path)
        self.assertIsNone(store.meta_get("catch_up"))                 # jen jednou
        store.close()

    def test_city_listing_hidden_under_a_village_ad_comes_back(self):
        path = os.path.join(tempfile.mkdtemp(), "flip.db")
        store = Store(path)
        store.set_now(T0)
        store.upsert(make("bazos", "village", town="Olomouc", locality="Olomouc 783 85"))     # Šumvald
        store.upsert(make(eid="city", town="Olomouc", locality="Olomouc, Nová Ulice"))
        store.set_dup_of("sreality", "city", "bazos:village")
        store.mark_notified("bazos:village", 2_000_000, 40)
        store.add_favorite("bazos:village", "vesnice")
        store.conn.execute("DELETE FROM meta")
        store.conn.commit()
        store.close()

        store = Store(path)
        self.assertIsNone(store.get("sreality", "city")["dup_of"])
        self.assertEqual(store.cluster_of("bazos", "village"), "bazos:village")
        self.assertIsNotNone(store.notified("bazos:village"))        # zpráva byla o vesnici…
        self.assertTrue(store.is_favorite("bazos:village"))
        self.assertIsNone(store.notified("sreality:city"))           # …byt ve městě ještě nepřišel
        self.assertIn("sreality:city", store.meta_get("unhidden"))
        store.close()

    def test_new_install_has_nothing_to_catch_up(self):
        self.assertIsNone(Store(":memory:").meta_get("catch_up"))


class PipelineDecemberTests(unittest.TestCase):
    def setUp(self):
        steady_watching(self)
        self.store = Store(":memory:")
        self.cfg = config(min_comps=3)
        self.notifier = CapturingNotifier()
        self.at(hours=0)

    def at(self, **delta):
        self.store.set_now(T0 + timedelta(**delta))

    def run_src(self, listings, *, source="sreality", full_scan=True):
        # inzerát ze startu je na webu pořád -> žádné "🏁 Gone" navíc
        listings = list(listings) + ([make(source, "seed", town="Rapotín")] if self.store.baseline_done(source) else [])
        result = FetchResult(listings, len(listings), full_scan=full_scan)
        fake = SimpleNamespace(fetch_listings=lambda cfg, known, *refresh: result)
        with mock.patch.dict(pipeline.SOURCES, {source: fake}):
            return pipeline.run_source(source, self.cfg, self.notifier, self.store)

    def baseline(self, source="sreality"):
        self.run_src([make(source, "seed", town="Rapotín")], source=source)
        self.notifier.sent.clear()
        self.notifier.keys.clear()

    def test_realingo_listing_waits_for_its_price(self):
        self.baseline("realingo")
        stats = self.run_src([make("realingo", "r", price=None)], source="realingo")
        self.assertEqual((stats.held, self.notifier.sent), (1, []))
        self.at(hours=48)
        self.run_src([make("realingo", "r", price=2_300_000)], source="realingo")
        self.assertEqual(len(self.notifier.sent), 1)
        self.assertIn("2 300 000 Kč", self.notifier.sent[0])

    def test_price_that_never_comes_is_sent_after_three_days(self):
        self.baseline("realingo")
        self.run_src([make("realingo", "r", price=None)], source="realingo")
        self.at(hours=73)
        self.run_src([make("realingo", "r", price=None)], source="realingo")
        self.assertEqual(len(self.notifier.sent), 1)
        self.assertIn("price on request", self.notifier.sent[0])

    def test_price_shown_later_gets_its_own_message(self):
        self.baseline()
        self.run_src([make(eid="x", price=None)])
        self.assertIn("price on request", self.notifier.sent[-1])
        self.run_src([make(eid="x", price=2_200_000)])
        self.assertIn("Price now shown: 2 200 000 Kč", self.notifier.sent[-1])
        n = len(self.notifier.sent)
        self.run_src([make(eid="x", price=2_200_000)])
        self.assertEqual(len(self.notifier.sent), n)                    # jen jednou

    def test_no_price_message_for_listings_only_marked_on_the_first_run(self):
        self.run_src([make(eid="seed", town="Rapotín"), make(eid="x", price=None)])   # první běh = shrnutí
        self.notifier.sent.clear()
        self.run_src([make(eid="x", price=2_200_000)])
        self.assertEqual(self.notifier.sent, [])
        self.assertEqual(self.store.notified("sreality:x")["last_notified_price"], 2_200_000)

    def test_copy_is_recognised_once_its_price_shows(self):
        self.baseline()
        self.baseline("realingo")
        self.run_src([make(eid="s", price=2_300_000, description=TEXT_A)])
        self.assertEqual(len(self.notifier.sent), 1)
        self.run_src([make("realingo", "r", price=None, description=TEXT_A)], source="realingo")
        self.at(hours=40)
        self.run_src([make("realingo", "r", price=2_300_000, description=TEXT_A)], source="realingo")
        self.assertEqual(self.store.cluster_of("realingo", "r"), "sreality:s")
        self.assertEqual(len(self.notifier.sent), 1)                    # žádná druhá zpráva

    def test_new_builds_are_not_sent(self):
        self.baseline()
        self.run_src([make(eid="nb", condition="Novostavba"), make(eid="old", condition="Dobrý")])
        self.assertEqual(len(self.notifier.sent), 1)
        self.assertIn("example.test/sreality/old", self.notifier.sent[0])

    def test_online_copy_takes_over_when_the_main_listing_goes(self):
        self.baseline()
        self.baseline("realingo")
        self.run_src([make(eid="s", description=TEXT_A)])
        self.run_src([make("realingo", "r", description=TEXT_A)], source="realingo")
        number = self.store.code_of("sreality:s")
        self.at(hours=50)
        self.run_src([make("realingo", "r", description=TEXT_A)], source="realingo")
        self.run_src([make(eid="other")])                               # Sreality už "s" neukazuje
        self.assertEqual(self.store.cluster_of("sreality", "s"), "realingo:r")
        self.assertEqual(self.store.code_of("realingo:r"), number)
        self.assertNotIn("Gone", "\n".join(self.notifier.sent))         # pořád je k vidění na Realingu

    def test_copy_takes_over_when_the_main_site_stops_showing_it(self):
        # Bazoš čte jen nejnovější stránky: jeho inzerát "zestárne", i když je pořád online
        self.baseline()
        self.baseline("bazos")
        self.run_src([make("bazos", "b", description=TEXT_A)], source="bazos", full_scan=False)
        self.run_src([make(eid="s", description=TEXT_A)])
        self.assertEqual(self.store.cluster_of("sreality", "s"), "bazos:b")
        number = self.store.code_of("bazos:b")
        self.at(hours=49)
        self.run_src([make(eid="s", description=TEXT_A)])
        self.assertEqual(self.store.cluster_of("bazos", "b"), "sreality:s")
        self.assertEqual(self.store.code_of("sreality:s"), number)
        self.assertEqual(len(self.notifier.sent), 1)                    # jen ta první zpráva

    def test_catch_up_after_update_is_one_message(self):
        self.baseline()
        for eid in ("a", "b", "c"):                                     # stav "před aktualizací"
            self.store.upsert(make(eid=eid, price=2_000_000 + len(eid)))
        self.store.meta_set("catch_up", T0.isoformat())
        self.store.meta_set("unhidden", '["sreality:a", "sreality:b"]')
        self.run_src([make(eid=e, price=2_000_001) for e in ("a", "b", "c")])
        self.assertEqual(len(self.notifier.sent), 1)
        self.assertIn("3 listings you weren't sent before", self.notifier.sent[0])
        self.assertIn("2 were hidden by mistake", self.notifier.sent[0])
        self.assertIsNone(self.store.meta_get("catch_up"))
        self.run_src([make(eid=e, price=2_000_001) for e in ("a", "b", "c")])
        self.assertEqual(len(self.notifier.sent), 1)


if __name__ == "__main__":
    unittest.main()
