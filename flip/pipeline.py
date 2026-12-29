"""flip/pipeline.py — jeden běh jednoho zdroje: stáhnout → uložit → deduplikovat → skórovat → poslat.

Pravidla notifikací:
  * NOVÁ nemovitost ve sledované obci a v rozpočtu -> zpráva vždy (🏠), silná 🔥.
  * Stejná nemovitost z jiného portálu -> nic (už odešla), LEDAŽE je tam levnější
    o >= PRICE_DROP_ALERT_PCT -> 📉.
  * Zlevnění už oznámené nemovitosti o >= PRICE_DROP_ALERT_PCT -> 📉.
  * Tatáž nemovitost vložená znovu pod novým číslem -> nic nového, historie ceny pokračuje
    (levnější = 📉). Když už přišlo 🏁, že zmizela, přijde 🔁 Back online.
  * PRVNÍ běh zdroje (prázdná DB) -> místo desítek zpráv jedno shrnutí s top N;
    ostatní se tiše uloží a ozvou se až při zlevnění.
  * Zdroj, který prošel celou nabídku (Sreality, Realingo, Reality Šumperk), označí
    inzeráty, které v ní už 2 dny nejsou, jako zmizelé (gone_at) — nejspíš prodané.
  * Zdroj, který nic nerozparsuje (0 inzerátů), se počítá jako selhání — nejspíš
    změna webu; po N selháních v kuse přijde jedno varování.
  * Realingo u nových inzerátů ~2 dny skrývá cenu -> zpráva počká, až ji ukáže (nejdéle
    PRICE_HOLD_HOURS). Když už zpráva odešla bez ceny a cena se objeví, přijde 💰.
  * Běh, který web přečte, ale inzeráty nezpracuje nebo neuloží, je taky selhání. (Od 16. do
    29. 12. 2026 Sreality padala na desetinné ceně AŽ PO zápisu "běh v pořádku": 13 dní bez
    jediného inzerátu a bez varování.)
  * Po výpadku (zdroj 48+ h nic neuložil) přijde jedno shrnutí 🔄, ne zpráva za každý inzerát.
  * Novostavby a projekty se neposílají (SKIP_NEW_BUILDS) — flip z nich neuděláš.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Callable

from flip.config import FlipConfig
from flip.market import MarketData, analyze
from flip.model import FetchResult, Listing
from flip.notifier import (Notifier, format_drop, format_favorite_change, format_gone, format_new,
                           format_back_online, format_catch_up, format_gone_digest, format_no_kind, format_outage,
                           format_price_shown, format_summary_line)
from flip.sanity import clean
from flip.scoring import ScoreResult, score_listing
from flip.sources import DISPLAY_NAMES, SOURCES
from flip.store import Store, cluster_key
from flip.market import is_new_build
from flip.model import listing_from_row

log = logging.getLogger("flip.pipeline")

HOT_DETAIL_ON_BASELINE = 5
# Realingo ukazuje cenu nového inzerátu až po ~48 h (prosinec 2026: medián 48 h, u třetiny
# nových inzerátů). Zpráva bez ceny = skóre jen ze stavu a když se cena objevila, nepřišlo nic.
PRICE_HOLD_HOURS = {"realingo": 72}
GONE_DIGEST_OVER = 8             # víc zmizelých v jednom běhu -> jedna zpráva místo osmi a více
STALE_SAVE_HOURS = 24            # zdroj "běží", ale tak dlouho nic neuložil -> počítá se jako selhání
MAX_FAILED_SHARE = 0.5           # víc vadných inzerátů v dávce = chyba programu, ne pár vadných inzerátů
RELINK_DAYS = 3                  # tak dlouho se u nového inzerátu zkouší najít kopie nebo dřívější vložení
NO_KIND_HOURS = 48               # zdroj tak dlouho nedává žádné domy (nebo byty) -> varování
KIND_CHECK_MIN = 20              # jen když druhého typu dává dost, ať malý vzorek nestraší
FIRST_KIND_OVER = 5              # první várka typu, který od zdroje ještě nepřišel -> shrnutí
CATCH_UP_SEEN_DAYS = 14          # shrnutí po aktualizaci jen s inzeráty viděnými nedávno


@dataclass
class RunStats:
    source: str
    fetched: int = 0
    in_area: int = 0
    eligible: int = 0
    new_sent: int = 0
    drops_sent: int = 0
    duplicates: int = 0
    gone: int = 0
    held: int = 0                 # čeká se, až web ukáže cenu
    prices_shown: int = 0         # 💰 cena se objevila u inzerátu poslaného bez ceny
    baseline: bool = False
    error: str | None = None
    scored: list[tuple[Listing, ScoreResult]] = field(default_factory=list)


def eligible(lst: Listing, cfg: FlipConfig) -> bool:
    """Má se o tomhle inzerátu vůbec posílat zpráva? (cenu řeší within_budget po skórování)"""
    if cfg.skip_new_builds and is_new_build(lst.building_condition, lst.description):
        return False
    return lst.in_area and cfg.wants_kind(lst.kind) and cfg.area_ok(lst.area_m2)


def over_budget(lst: Listing, cfg: FlipConfig) -> bool:
    return lst.price is not None and lst.price > cfg.price_max


def within_budget(lst: Listing, res: ScoreResult, cfg: FlipConfig) -> bool:
    """V rozpočtu, nebo dražší, ale výrazně levná za m² proti typické ceně v obci
    (ne nesmyslně levná — to bývá chyba v ceně nebo ploše)."""
    if not over_budget(lst, cfg):
        return True
    return (cfg.over_budget_discount_pct > 0 and not res.price_suspect and res.vs_median_pct is not None
            and res.vs_median_pct <= -cfg.over_budget_discount_pct)


def _with_budget_note(text: str, lst: Listing, res: ScoreResult, cfg: FlipConfig) -> str:
    if not over_budget(lst, cfg) or res.vs_median_pct is None:
        return text
    head, _, rest = text.partition("\n")
    note = (f"💸 Over your {cfg.price_max / 1_000_000:g}M budget, but {abs(res.vs_median_pct):.0f} % "
            "below the typical price per m² here")
    return f"{head}\n{note}\n{rest}"


def load_markets(store: Store, cfg: FlipConfig) -> dict[str, MarketData]:
    """Srovnatelné inzeráty + změřená sleva při prodeji, pro byty i domy."""
    return {
        kind: MarketData(store.market_rows(kind=kind, window_days=cfg.market_window_days, in_area_only=False),
                         now=store.now(), sales=store.sale_rows(kind=kind))
        for kind in ("byt", "dum")
    }


def _report_gone(store: Store, notifier: Notifier, cfg: FlipConfig, rows: list) -> None:
    """🏁 krátká zpráva, když zmizí nemovitost, o které už přišla zpráva — jen jednou
    a jen když není k vidění ani na jiném webu."""
    digest = []
    quiet_before = store.meta_get(f"gone_quiet:{rows[0]['source']}") if rows else None
    for row in rows:
        key = store.cluster_of(row["source"], row["external_id"])
        sent = store.notified(key)
        favorite = store.is_favorite(key)
        if (sent is None and not favorite) or store.cluster_still_online(key, (row["source"], row["external_id"])):
            continue
        if not favorite and quiet_before and row["last_seen"] < quiet_before:
            continue                              # zmizel dávno, jen se to dřív nepoznalo
        members = store.cluster_members(key)
        earliest = min(members, key=lambda m: m["first_seen"])
        try:
            days = (datetime.fromisoformat(row["gone_at"]) - datetime.fromisoformat(earliest["first_seen"])).days
        except (TypeError, ValueError):
            days = None
        text = format_gone(row, store.price_steps(row["source"], row["external_id"]), days,
                           bool(earliest["seen_at_start"]), sent["score"] if sent else None, cfg.hot_score,
                           code=store.code_of(key), favorite=favorite)
        if favorite:
            notifier.send(text)                   # oblíbená má vždy vlastní zprávu
        else:
            digest.append((text, (row, days, bool(earliest["seen_at_start"]), store.code_of(key))))
    if len(digest) > GONE_DIGEST_OVER:
        notifier.send(format_gone_digest([item for _, item in digest], cfg.baseline_top_n))
    else:
        for text, _ in digest:
            notifier.send(text)


def _link_duplicate(store: Store, lst: Listing) -> tuple[str, str] | None:
    """Nový inzerát ve sledované obci (nebo ten, u kterého se právě objevila cena): je to
    nemovitost, kterou už máme z jiného portálu, nebo tentýž inzerát vložený znovu? Spojí se
    i s jeho případnými kopiemi. Vrací (klíč shluku, kdy zmizela), když byla nemovitost
    už označená jako zmizelá a teď je zpátky; jinak None."""
    row = store.get(*lst.key)
    if row is None or row["dup_of"]:
        return None
    linked = store.link_same_property(*lst.key, store.dedup_candidates(lst))
    if linked is None:
        return None
    key, others = linked
    log.info("%s #%s = stejná nemovitost jako %s", lst.source, lst.external_id,
             ", ".join(f'{m["source"]}:{m["external_id"]}' for m in others[:3]))
    return (key, max(m["gone_at"] for m in others)) if all(m["gone_at"] for m in others) else None


def _price_pending(store: Store, lst: Listing) -> bool:
    """Nový inzerát bez ceny ze zdroje, který cenu ukazuje se zpožděním -> zpráva počká."""
    hours = PRICE_HOLD_HOURS.get(lst.source)
    row = store.get(*lst.key) if hours and not lst.price else None
    if row is None:
        return False
    try:
        return store.now() - datetime.fromisoformat(row["first_seen"]) < timedelta(hours=hours)
    except (TypeError, ValueError):
        return False


def _seen_at_start(store: Store, key: str) -> bool:
    """Byla nemovitost na webu už při prvním běhu zdroje (tehdy se jen potichu označila)?"""
    source, _, external_id = key.partition(":")
    row = store.get(source, external_id)
    return bool(row and row["seen_at_start"])


def _send_catch_up(store: Store, notifier: Notifier, cfg: FlipConfig, markets: dict[str, MarketData]) -> set[str]:
    """Jednou po aktualizaci (Store._fix_catch_up): inzeráty, které teď splňují podmínky pro
    zprávu, ale ještě nepřišly (omylem schované jako kopie jiné nemovitosti, dražší a levné
    proti domům ve stejném stavu…), přijdou jedním shrnutím místo desítek zpráv. Vrací klíče,
    které na shrnutí ještě čekají (odeslání selhalo) — ty se jednotlivě neposílají."""
    if not store.meta_get("catch_up"):
        return set()
    since = (store.now() - timedelta(days=CATCH_UP_SEEN_DAYS)).isoformat(timespec="seconds")
    rows = store.conn.execute(
        """SELECT * FROM listings l WHERE town IS NOT NULL AND dup_of IS NULL AND gone_at IS NULL AND last_seen >= ?
             AND NOT EXISTS (SELECT 1 FROM notified n WHERE n.cluster_key = l.source || ':' || l.external_id)""",
        (since,)).fetchall()
    items: list[tuple[Listing, ScoreResult]] = []
    for row in rows:
        if not store.baseline_done(row["source"]):
            continue                              # první běh zdroje má vlastní shrnutí
        lst = clean(listing_from_row(row))
        if lst is None or not eligible(lst, cfg) or _price_pending(store, lst):
            continue
        try:
            _, res = _score(store, lst, markets, cfg)
        except Exception as exc:  # noqa: BLE001 – vadný inzerát nesmí shodit běh
            log.error("%s #%s: skórování selhalo: %s", lst.source, lst.external_id, exc)
            continue
        if within_budget(lst, res, cfg):
            items.append((lst, res))
    unhidden = set(json.loads(store.meta_get("unhidden") or "[]"))
    hidden = sum(1 for lst, _ in items if cluster_key(*lst.key) in unhidden)
    if items and not notifier.send(format_catch_up(items, hidden, cfg.baseline_top_n)):
        return {cluster_key(*lst.key) for lst, _ in items}
    for lst, res in items:
        store.mark_notified(cluster_key(*lst.key), lst.price, res.score)
    store.meta_set("catch_up", None)
    store.meta_set("unhidden", None)
    log.info("Shrnutí po aktualizaci: %d inzerátů (%d dřív schovaných jako duplicita)", len(items), hidden)
    return set()


def _score(store: Store, lst: Listing, markets: dict[str, MarketData], cfg: FlipConfig) -> tuple[str, ScoreResult]:
    key = store.cluster_of(*lst.key)
    lst.code = store.code_of(key)
    members = store.cluster_members(key)
    cluster = {(m["source"], m["external_id"]) for m in members}
    store.fill_from_cluster(lst, members)
    elsewhere: dict[str, tuple[str, str]] = {}      # z každého jiného webu jen nejnovější, co není pryč
    for m in members:
        if m["source"] != lst.source and not m["gone_at"] and m["last_seen"] > elsewhere.get(m["source"], ("", ""))[0]:
            elsewhere[m["source"]] = (m["last_seen"], m["url"])
    lst.duplicate_sources = [(source, url) for source, (_, url) in sorted(elsewhere.items())]
    own = next((m for m in members if (m["source"], m["external_id"]) == lst.key), None)
    earlier = [m["first_seen"] for m in members
               if own is not None and m["source"] == lst.source and m["first_seen"] < own["first_seen"]]
    lst.reposts, lst.first_posted = len(earlier), min(earlier, default=None)
    earliest = min(members, key=lambda m: m["first_seen"], default=None)
    first_seen = earliest["first_seen"] if earliest is not None else None
    view = analyze(lst, markets[lst.kind], min_comps=cfg.min_comps, cluster=cluster)
    res = score_listing(
        lst, view, cfg, price_history=store.price_history(*lst.key), first_seen=first_seen, now=store.now(),
        listed_before_start=bool(earliest is not None and earliest["seen_at_start"]),
    )
    store.save_score(lst.source, lst.external_id, res.score, res.breakdown())
    return key, res


def _clean_all(listings: list[Listing], source: str) -> list[Listing]:
    """Kontrola hodnot; vadný inzerát se přeskočí. Když je vadná většina, je chyba v programu
    nebo se změnil web -> výjimka, ať se to počítá jako selhání a přijde varování."""
    out, failed, last_error = [], 0, None
    for raw in listings:
        try:
            lst = clean(raw)
        except Exception as exc:  # noqa: BLE001 – jeden vadný inzerát nesmí shodit celý zdroj
            log.warning("%s #%s: kontrola selhala, přeskakuji: %s", source, raw.external_id, exc)
            failed, last_error = failed + 1, exc
            continue
        if lst is not None:
            out.append(lst)
    if failed > MAX_FAILED_SHARE * len(listings):
        raise RuntimeError(f"{failed} of {len(listings)} listings could not be read: {last_error}")
    return out


def _check_kinds(source: str, listings: list[Listing], store: Store, notifier: Notifier, cfg: FlipConfig) -> None:
    """Hlídá, že zdroj dává byty i domy. Reality Šumperk od začátku nedala jediný dům (špatná
    adresa kategorie) a nikdo o tom nevěděl.
      * typ dva dny vůbec nechodí, i když druhý ano -> jedno varování ⚠️;
      * typ, který od zdroje ještě nikdy nepřišel, najednou přijde -> jedno shrnutí jako při
        prvním běhu zdroje místo desítek zpráv."""
    for kind in ("byt", "dum"):
        if not cfg.wants_kind(kind):
            continue
        n, flag = sum(1 for x in listings if x.kind == kind), f"no_kind:{source}:{kind}"
        since = store.meta_get(flag)
        if n:
            if since:
                store.meta_set(flag, None)
            if n > FIRST_KIND_OVER and not store.has_kind(source, kind):
                store.reset_baseline(source)
        elif len(listings) >= KIND_CHECK_MIN:
            if not since:
                store.meta_set(flag, store.now().isoformat(timespec="seconds"))
            elif since != "warned" and store.now() - datetime.fromisoformat(since) > timedelta(hours=NO_KIND_HOURS):
                if notifier.send(format_no_kind(DISPLAY_NAMES.get(source, source), kind)):
                    store.meta_set(flag, "warned")


def process(result: FetchResult, source: str, store: Store, notifier: Notifier, cfg: FlipConfig) -> RunStats:
    stats = RunStats(source=source, fetched=len(result.listings))
    listings = _clean_all(result.listings, source)
    if store.baseline_done(source):
        _check_kinds(source, listings, store, notifier, cfg)
    stats.baseline = not store.baseline_done(source)
    outage = store.outage_since(source) if listings and not stats.baseline else None

    # 1) uložit všechno (i mimo oblast = data o trhu), u nových v oblasti hledat duplicity
    fav_changes: dict[str, tuple[Listing, int]] = {}      # oblíbené se změnou ceny -> zpráva
    back: dict[str, str] = {}                             # shluk -> kdy zmizel; teď je zase online
    to_link: list[Listing] = []
    added: set[tuple[str, str]] = set()
    recent = (store.now() - timedelta(days=RELINK_DAYS)).isoformat(timespec="seconds")
    for lst in listings:
        # po výpadku nevíme, kdy přesně přibyl -> "online aspoň N dní" jako při prvním běhu
        prev, changed = store.upsert(lst, seen_at_start=stats.baseline or outage is not None)
        if prev is None or (outage and prev["first_seen"] > outage.isoformat(timespec="seconds")):
            added.add(lst.key)
        if prev is not None:
            store.fill_from_stored(lst)
            if changed and prev["price"] and lst.price and not stats.baseline:
                key = store.cluster_of(*lst.key)
                if store.is_favorite(key):
                    fav_changes[key] = (lst, prev["price"])
            if lst.in_area and prev["gone_at"]:
                back[store.cluster_of(*lst.key)] = prev["gone_at"]
            # cena se objevila -> teprve teď jde poznat kopii; u čerstvých se to zkouší pár dní,
            # protože starý inzerát někdy z webu zmizí až po vložení nového
            if lst.in_area and ((changed and prev["price"] is None and lst.price) or prev["first_seen"] >= recent):
                to_link.append(lst)
        elif lst.in_area:
            to_link.append(lst)
    # až po uložení celé dávky: teď je jasné, které starší inzeráty jsou pořád online
    for lst in to_link:
        if returned := _link_duplicate(store, lst):
            back[returned[0]] = returned[1]

    # co v úplném průchodu chybí, z webu zmizelo (u Bazoše se to poznat nedá)
    if result.full_scan or result.covered or result.full_kinds:
        # typ, ze kterého nepřišlo vůbec nic, se neposuzuje: to je spíš chyba webu než vyprodáno
        kinds = [k for k in ("byt", "dum") if cfg.wants_kind(k) and any(x.kind == k for x in listings)
                 and (result.full_scan or result.covered or k in result.full_kinds)]
        gone = store.mark_gone(source, kinds, result.covered if result.covered and not result.full_scan else None)
        stats.gone = len(gone)
        _report_gone(store, notifier, cfg, gone)
    # hlavní inzerát zmizel nebo ho jeho web neukazuje, ale kopie jinde je online -> povede kopie
    store.reroot_offline_clusters()

    # 2) trh až po uložení dávky (nové inzeráty už jsou ve srovnání)
    markets = load_markets(store, cfg)
    # po výpadku až příště: co přibylo mezitím, patří do shrnutí o návratu zdroje, ne o aktualizaci
    catch_up = set() if stats.baseline or outage else _send_catch_up(store, notifier, cfg, markets)
    catch_up_later = bool(outage and store.meta_get("catch_up"))

    # 3) skóre + rozhodnutí o zprávě
    baseline_items: list[tuple[Listing, ScoreResult]] = []
    outage_new: list[tuple[str, Listing, ScoreResult]] = []
    outage_drops: list[tuple[str, Listing, ScoreResult, int]] = []
    for lst in listings:
        if lst.in_area:
            stats.in_area += 1
            store.fill_from_cluster(lst)              # stav a plocha od kopie ze Sreality
        if not eligible(lst, cfg):
            continue
        stats.eligible += 1
        try:
            key, res = _score(store, lst, markets, cfg)
        except Exception as exc:  # noqa: BLE001 – vadný inzerát nesmí shodit běh
            log.error("%s #%s: skórování selhalo: %s", source, lst.external_id, exc)
            continue
        if not within_budget(lst, res, cfg):
            continue
        stats.scored.append((lst, res))

        done = store.notified(key)
        if done is None:
            if key in catch_up or (catch_up_later and lst.key not in added):
                continue                          # čeká na shrnutí 🔄 po aktualizaci
            if not stats.baseline and _price_pending(store, lst):
                stats.held += 1                   # Realingo cenu ukáže do ~2 dnů -> zpráva až s ní
                continue
            if key != cluster_key(*lst.key):
                # duplikát nemovitosti, která ještě nešla ven (např. kanonická je nad rozpočtem)
                stats.duplicates += 1
            if stats.baseline:
                baseline_items.append((lst, res))
            elif outage:
                outage_new.append((key, lst, res))
            elif notifier.send(_with_budget_note(format_new(lst, res), lst, res, cfg), similar_key=lst.key):
                store.mark_notified(key, lst.price, res.score)
                stats.new_sent += 1
            continue

        last = done["last_notified_price"]
        if lst.price and last is None and not stats.baseline:
            # zpráva šla bez ceny ("na dotaz" / Realingo ji ještě skrýval) -> teď je cena známá.
            # Co se jen potichu označilo při prvním běhu zdroje, žádnou zprávu nedostalo -> jen zapsat.
            silent = _seen_at_start(store, key)
            if silent or notifier.send(_with_budget_note(format_price_shown(lst, res), lst, res, cfg),
                                       similar_key=lst.key):
                store.mark_notified(key, lst.price, res.score)
                stats.prices_shown += not silent
            continue
        if lst.price and last and lst.price <= last * (1 - cfg.price_drop_alert_pct / 100):
            if outage:
                outage_drops.append((key, lst, res, last))
                continue
            # oznámená cena v historii TOHOTO inzerátu není -> pochází z jiného webu
            other_site = last not in {p for p, _ in store.price_history(*lst.key)}
            text = format_drop(lst, res, last, other_site=other_site)
            if notifier.send(_with_budget_note(text, lst, res, cfg), similar_key=lst.key):
                store.mark_notified(key, lst.price, res.score)
                stats.drops_sent += 1
                fav_changes.pop(key, None)        # už přišla 📉, ⭐ by to jen opakovala
        elif key in back and not outage and not stats.baseline:
            if notifier.send(_with_budget_note(format_back_online(lst, res, back[key]), lst, res, cfg),
                             similar_key=lst.key):
                store.mark_notified(key, lst.price or last, res.score)
        elif key != cluster_key(*lst.key):
            stats.duplicates += 1

    # oblíbené: každá změna ceny (i malá, i mimo rozpočet)
    for key, (lst, old) in fav_changes.items():
        lst.code = store.code_of(key)
        notifier.send(format_favorite_change(lst, old, store.price_steps(*lst.key)), similar_key=lst.key)

    # 4) návrat po výpadku nebo první běh: jedno shrnutí místo záplavy
    if outage:
        if not result.complete:
            log.info("%s: návrat po výpadku ještě není kompletní, shrnutí pošlu, až bude", source)
        elif _send_outage(source, outage, outage_new, outage_drops, store, notifier, cfg):
            store.end_outage(source)
    if stats.baseline:
        if not result.complete:
            # část inzerátů ještě čeká na detail -> shrnutí až z úplného seznamu (jinak by
            # se odložené po dokončení prvního běhu poslaly každý zvlášť)
            log.info("%s: první běh ještě není kompletní, shrnutí pošlu, až bude", source)
        elif _send_baseline(source, baseline_items, store, notifier, cfg):
            store.mark_baseline_done(source)

    log.info(
        "%s: staženo=%d | v obcích=%d | v rozpočtu=%d | nové=%d | zlevnění=%d | duplicity=%d | zmizelo=%d"
        " | čeká na cenu=%d | cena doplněna=%d%s",
        source, stats.fetched, stats.in_area, stats.eligible, stats.new_sent, stats.drops_sent,
        stats.duplicates, stats.gone, stats.held, stats.prices_shown, " | PRVNÍ BĚH" if stats.baseline else "",
    )
    return stats


def _send_outage(
    source: str, since: datetime, new: list[tuple[str, Listing, ScoreResult]],
    drops: list[tuple[str, Listing, ScoreResult, int]], store: Store, notifier: Notifier, cfg: FlipConfig,
) -> bool:
    """🔄 shrnutí po výpadku. False = neodešlo -> nic se neoznačí a příští běh to zkusí znovu."""
    days = max(1, (store.now() - since).days)
    items = [(lst, res) for _, lst, res in new]
    if not notifier.send(format_outage(DISPLAY_NAMES.get(source, source), days, items,
                                       [(lst, res, old) for _, lst, res, old in drops], cfg.baseline_top_n)):
        return False
    for key, lst, res in [*new, *(d[:3] for d in drops)]:
        store.mark_notified(key, lst.price, res.score)
    hot = sorted((x for x in items if x[1].hot), key=lambda x: x[1].score or 0, reverse=True)
    for lst, res in hot[:HOT_DETAIL_ON_BASELINE]:
        notifier.send(_with_budget_note(format_new(lst, res), lst, res, cfg), similar_key=lst.key)
    return True


def _send_baseline(
    source: str, items: list[tuple[Listing, ScoreResult]], store: Store, notifier: Notifier, cfg: FlipConfig
) -> bool:
    name = DISPLAY_NAMES.get(source, source)
    flats = sum(1 for lst, _ in items if lst.kind == "byt")
    houses = len(items) - flats
    ranked = sorted(items, key=lambda x: (x[1].hot, x[1].score or 0), reverse=True)[: cfg.baseline_top_n]
    lines = [f"👀 <b>Now watching {name}</b>"]
    if items:
        lines.append(f"Found {flats} flats and {houses} houses in your towns under {cfg.price_max / 1_000_000:g}M Kč"
                     " (or pricier but well below the town's price per m²).")
        lines.append(f"\n<b>Top {len(ranked)} right now:</b>")
        lines += [format_summary_line(lst, res) for lst, res in ranked]
        lines.append("\nFrom now on you'll get every new listing, plus a 📉 message when a price drops.")
    else:
        lines.append("Nothing new here — everything it lists in your towns was already sent from another site.")
    if not notifier.send("\n".join(lines)):
        return False   # nic se neoznačí -> příští běh to zkusí znovu
    for lst, res in items:
        store.mark_notified(store.cluster_of(*lst.key), lst.price, res.score)
    # 🔥 kusy i s plným detailem, ať nezapadnou v shrnutí
    for lst, res in [x for x in ranked if x[1].hot][:HOT_DETAIL_ON_BASELINE]:
        notifier.send(_with_budget_note(format_new(lst, res), lst, res, cfg), similar_key=lst.key)
    return True


def run_source(source: str, cfg: FlipConfig, notifier: Notifier, store: Store) -> RunStats:
    """Jeden běh jednoho zdroje včetně evidence selhání. Nikdy nevyhazuje výjimku."""
    module = SOURCES[source]
    try:
        # po prvním běhu se u pár starších inzerátů znovu přečte detail (nový popis, "sleva")
        refresh = store.refresh_ids(source) if store.baseline_done(source) and cfg.fetch_details else set()
        if refresh:
            result = module.fetch_listings(cfg, store.known_ids(source), refresh)
        else:
            result = module.fetch_listings(cfg, store.known_ids(source))
        if result.raw_count == 0:
            raise RuntimeError("source returned 0 listings — site down or layout changed")
    except Exception as exc:  # noqa: BLE001 – pád jednoho zdroje nesmí shodit ostatní
        log.error("%s: běh selhal: %s", source, exc)
        return _failed(source, exc, store, cfg, notifier.send_failure_warning)

    # "v pořádku" až po zpracování a uložení, jinak pád tady nikdo nepozná
    try:
        stats = process(result, source, store, notifier, cfg)
        saved = store.last_saved(source)
        if saved and store.now() - saved > timedelta(hours=STALE_SAVE_HOURS):
            raise RuntimeError(f"no listing saved since {saved:%Y-%m-%d %H:%M} UTC, although the site returned "
                               f"{result.raw_count}")
    except Exception as exc:  # noqa: BLE001
        store.conn.rollback()
        log.exception("%s: inzeráty stažené, ale zpracování selhalo", source)
        return _failed(source, exc, store, cfg, notifier.send_crash_warning)
    store.record_success(source)
    return stats


def _failed(source: str, exc: Exception, store: Store, cfg: FlipConfig, warn: Callable[[str, int, str], bool]) -> RunStats:
    """Zapíše selhání a po N v kuse pošle (jedno) varování."""
    failures = store.record_failure(source, str(exc))
    if store.should_warn(source, cfg.source_failure_alert_threshold) and warn(source, failures, str(exc)):
        store.mark_warned(source)
    return RunStats(source=source, error=str(exc))
