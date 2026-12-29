"""flip/dedup.py — je to stejná nemovitost na jiném portálu?

Duplicita = stejný typ (byt/dům) AND stejná obec AND cena do 2 % AND plocha do
2 m² (domy do 3 %, plochu domu portály uvádějí méně přesně) AND u bytů stejná
dispozice, pokud ji znají obě strany. Bez plochy jen se stejným textem popisu (viz
níž) — dva různé byty v Šumperku za stejnou cenu jsou běžné, falešná shoda by schovala nabídku.

Když adresy uvádějí každá JINOU ulici, musí být stejný text (Realingo u části inzerátů popis
nedá a dva byty za stejnou cenu ve dvou ulicích se spojily).

Větší rozdíl ceny (do 15 %) projde, jen když obě nabídky uvádějí STEJNOU ULICI
(Sreality, Realingo v adrese; Bazoš jen v textu "na ul. Zábřežská") a u bytů obě
znají a shodují se v dispozici. Právě tak se pozná "stejný byt je jinde levnější"
(📉 Cheaper on another site).

TEXT POPISU (od prosince 2026): z 1 318 spojených dvojic mělo 256 úplně jiný popis
a většinou šlo o jiné byty — např. dva 3+1 po 72 m² v Šumperku za skoro stejnou
cenu, jeden na Gen. Svobody, druhý na Revoluční. Takové spojení schovalo skutečnou
nabídku. Proto:
  * oba popisy aspoň 30 slov a skoro nic společného (pod 10 % pětic slov) -> NENÍ to
    stejná nemovitost, ledaže obě nabídky uvádějí stejnou ulici;
  * popisy z velké části stejné (aspoň 60 % pětic slov = stejný text na dvou webech)
    -> stejná nemovitost i s rozdílem ceny do 15 %, nebo když jedna z nich plochu
    neuvádí (Bazoš ji v textu často nemá) a ceny se liší nejvýš o 2 %.

ZNOVU VLOŽENÝ INZERÁT (is_repost): prodejci inzerát smažou a vloží znovu, často levněji.
Pro web je to nové číslo, pro nás to byla nová nemovitost: od 4. 11. do 29. 12. 2026 to bylo
~480 z 1 477 zpráv, jeden dům v Prostějově přišel 31×. Ztratila se tím i historie ceny (dům ve
Šternberku 9,8 -> 6,9 mil. bez jediného 📉) a "zmizel, nejspíš prodaný" bylo někdy jen
přeložení. Na STEJNÉM webu je to tatáž nemovitost, jen když:
  * text je z aspoň 80 % stejný (bez plochy nebo ceny z 95 %), sedí plocha, dispozice i ulice,
    cena se liší nejvýš o 35 % a není to novostavba (developer má stejný text u všech bytů);
  * starý inzerát už na webu nebyl, když se objevil nový. Dva stejné texty online naráz jsou dva
    byty — kromě Realinga, které ukazuje tentýž byt od dvou realitek, a domů se stejným
    pozemkem (pak ale musí přesně sedět i cena a plocha).
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from functools import lru_cache
from typing import Any, Iterable, Mapping

from flip.market import is_new_build
from flip.model import Listing
from flip.towns import _PSC_RE, TOWNS, match_town, normalize

PRICE_TOLERANCE = 0.02
SAME_STREET_PRICE_TOLERANCE = 0.15
_NUMBER_RE = re.compile(r"\b\d+[a-z]?(?:/\d+[a-z]?)?\b")
FLAT_AREA_TOLERANCE_M2 = 2.0
HOUSE_AREA_TOLERANCE_PCT = 0.03

SHINGLE = 5                    # text se srovnává po pěticích slov
MIN_WORDS = 30                 # kratší popis na srovnání textu nestačí
TEXT_DIFFERENT = 0.10          # pod tolik společných pětic = jiný popis
TEXT_SAME = 0.60               # od tolika = stejný text (stejný inzerát na dvou webech)
REPOST_MIN_WORDS = 10          # znovu vložený: i krátký popis z Bazoše, ale skoro celý stejný
REPOST_TEXT = 0.80
REPOST_TEXT_NO_FACTS = 0.95    # chybí plocha nebo cena -> text musí sedět skoro přesně
REPOST_PRICE_TOLERANCE = 0.35  # prodejce při novém vložení často zlevní víc naráz
REPOST_AREA_TOLERANCE = {"byt": 1.0, "dum": 3.0}
COPY_MAX_GAP = timedelta(days=3)     # kopie na jiném webu se objeví, dokud je první ještě online
SAME_TIME = timedelta(minutes=20)   # běh ukládá inzeráty několik minut -> menší překryv nic neznamená
TWIN_SOURCES = {"realingo"}    # agregátor: tentýž byt od dvou realitek naráz

_LOCALITY_SPLIT_RE = re.compile(r",|\s[-–]\s")
_TOWN_NAMES = sorted({normalize(t) for t in TOWNS}, key=len, reverse=True)
_ROMAN_RE = re.compile(r"[ivx]+\b")
_UP = "A-ZÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ"
# "na ul. Pod Senovou", "na ulici Gen. Svobody", "ulice Krapkova" / "na Lidické ulici"
_TEXT_STREET_RES = (
    re.compile(rf"\b(?:ul\.|ulici|ulice)\s*([{_UP}0-9][\w]*\.?(?:\s+[{_UP}][\w]+)?)"),
    re.compile(rf"\b([{_UP}][a-záčďéěíňóřšťúůýž]{{3,}})\s+ulic[ie]\b"),
)


def _field(x: Listing | Mapping[str, Any], name: str) -> Any:
    if isinstance(x, Listing):
        return getattr(x, name)
    try:
        return x[name]
    except (KeyError, IndexError):
        return None


def _is_town_part(name: str) -> bool:
    """'prerov i-mesto', 'prerov ii-predmosti' = část obce, ne ulice."""
    return any(name.startswith(t + " ") and _ROMAN_RE.match(name[len(t) + 1:]) for t in _TOWN_NAMES)


def streets(locality: str | None) -> set[str]:
    """'Šumperk, Šumperk, Zábřežská' / 'Jeremenkova 653, Šumperk' -> {'zabrezska'} / {'jeremenkova'}.
    Části, které jsou obcí nebo její částí ('Přerov I-Město'), okres, PSČ a čísla domů se vynechají."""
    out = set()
    for part in _LOCALITY_SPLIT_RE.split(locality or ""):
        part = _PSC_RE.sub(" ", part).strip()
        if not part or match_town(part):
            continue
        name = normalize(_NUMBER_RE.sub(" ", part)).strip(" .-/")
        if name.startswith("okres ") or name == "okres" or _is_town_part(name) or match_town(name):
            continue
        if len(name) >= 3 and not name.isdigit():
            out.add(name)
    return out


def text_streets(text: str | None) -> set[str]:
    """Ulice zmíněné v popisu ("na ul. Pod Senovou", "na Lidické ulici")."""
    out = set()
    for regex in _TEXT_STREET_RES:
        for m in regex.finditer(text or ""):
            name = normalize(_NUMBER_RE.sub(" ", m.group(1))).strip(" .-/")
            if len(name) >= 3 and not name.isdigit() and not match_town(name):
                out.add(name)
    return out


def _stem(name: str) -> str:
    """Bez koncovek pádů: 'lidicka' / 'lidicke' -> 'lidic', 'gen. svobody' -> 'gen svobo'."""
    return " ".join(w[:-2] if len(w) >= 5 else w for w in re.findall(r"[a-z]+|\d+", name))


@lru_cache(maxsize=2000)
def street_stems(locality: str | None, description: str | None) -> frozenset[str]:
    return frozenset({_stem(s) for s in streets(locality) | text_streets(description)} - {""})


def _words(text: str | None) -> list[str]:
    return re.findall(r"[a-z0-9]+", normalize(text or ""))


def text_similarity(a: str | None, b: str | None, min_words: int = MIN_WORDS) -> float | None:
    """Podíl společných pětic slov (vůči kratšímu popisu); None = některý popis je moc krátký."""
    (na, sa), (nb, sb) = _shingles(a or ""), _shingles(b or "")
    if na < min_words or nb < min_words:
        return None
    return len(sa & sb) / min(len(sa), len(sb))


@lru_cache(maxsize=2000)
def _shingles(text: str) -> tuple[int, frozenset[int]]:
    """(počet slov, pětice slov jako hashe) — nový inzerát se srovnává se stovkami stejných textů."""
    w = _words(text)
    return len(w), frozenset(hash(" ".join(w[i:i + SHINGLE])) for i in range(len(w) - SHINGLE + 1))


def _seen(value: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value else None
    except ValueError:
        return None


def online_together(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    """Byly oba inzeráty (řádky z DB) na webu naráz? Neznámý čas = ano (opatrně)."""
    first, second = sorted((a, b), key=lambda r: r["first_seen"] or "")
    gone, came = _seen(first["last_seen"]), _seen(second["first_seen"])
    return gone is None or came is None or gone > came - SAME_TIME


def is_repost(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    """Jsou `a` a `b` (řádky z DB, stejný web) jedna nemovitost vložená znovu? Viz popis nahoře."""
    if a["source"] != b["source"] or a["kind"] != b["kind"] or not a["town"] or a["town"] != b["town"]:
        return False
    if a["kind"] == "byt" and a["subtype"] and b["subtype"] and a["subtype"] != b["subtype"]:
        return False
    area_known, price_known = bool(a["area_m2"] and b["area_m2"]), bool(a["price"] and b["price"])
    area_gap = abs(a["area_m2"] - b["area_m2"]) if area_known else None
    if area_known and area_gap > REPOST_AREA_TOLERANCE[a["kind"]]:
        return False
    price_gap = abs(a["price"] - b["price"]) / max(a["price"], b["price"]) if price_known else None
    if price_known and price_gap > REPOST_PRICE_TOLERANCE:
        return False
    together = online_together(a, b)
    twins = a["source"] in TWIN_SOURCES or (a["kind"] == "dum" and a["land_m2"] and a["land_m2"] == b["land_m2"])
    if together and not (twins and area_known and price_known and area_gap <= 0.5 and price_gap <= 0.001):
        return False
    sim = text_similarity(a["description"], b["description"], REPOST_MIN_WORDS)
    if sim is None or sim < (REPOST_TEXT if area_known and price_known and not together else REPOST_TEXT_NO_FACTS):
        return False
    if any(is_new_build(r["building_condition"], r["description"]) for r in (a, b)):
        return False
    sa, sb = (street_stems(r["locality"], r["description"]) for r in (a, b))
    return not (sa and sb) or bool(sa & sb)


def same_property(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    if a["source"] == b["source"]:
        return is_repost(a, b)
    if not is_duplicate(a, b):
        return False
    # Kopie na jiném webu bývá online ve stejnou dobu. S odstupem je podobný byt ve stejné ulici
    # nejspíš jiný byt, ledaže má stejný text.
    first, second = sorted((a, b), key=lambda r: r["first_seen"] or "")
    gone, came = _seen(first["last_seen"]), _seen(second["first_seen"])
    if gone and came and came - gone > COPY_MAX_GAP:
        sim = text_similarity(a["description"], b["description"], REPOST_MIN_WORDS)
        return sim is not None and sim >= TEXT_SAME
    return True


def different_streets(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    """Obě adresy uvádějí ulici a každá jinou."""
    sa, sb = street_stems(_field(a, "locality"), None), street_stems(_field(b, "locality"), None)
    return bool(sa and sb) and not sa & sb


def clusters_fit(ours: Iterable[Mapping[str, Any]], theirs: Iterable[Mapping[str, Any]]) -> bool:
    """Smí se dva shluky spojit? Ne, když by v nich byly dva inzeráty jednoho webu online naráz
    (= dvě různé nemovitosti), ledaže jsou to Realingo dvojčata."""
    theirs = list(theirs)
    return all(x["source"] != y["source"] or not online_together(x, y) or is_repost(x, y)
               for x in ours for y in theirs)


def is_duplicate(lst: Listing | Mapping[str, Any], other: Mapping[str, Any]) -> bool:
    """Je `lst` stejná nemovitost jako `other` (řádek z DB nebo jiný inzerát)?"""
    get = lambda name: _field(lst, name)            # noqa: E731
    if get("source") == other["source"]:
        return False
    if get("kind") != other["kind"] or get("town") is None or get("town") != other["town"]:
        return False
    price, other_price = get("price"), other["price"]
    if not (price and other_price):
        return False
    gap = abs(price - other_price) / min(price, other_price)
    if gap > SAME_STREET_PRICE_TOLERANCE:
        return False
    area, other_area = get("area_m2"), other["area_m2"]
    if area and other_area:
        if get("kind") == "byt":
            if abs(area - other_area) > FLAT_AREA_TOLERANCE_M2:
                return False
        elif abs(area - other_area) / min(area, other_area) > HOUSE_AREA_TOLERANCE_PCT:
            return False
    subtype, other_subtype = get("subtype"), _field(other, "subtype")
    if get("kind") == "byt" and subtype and other_subtype and subtype != other_subtype:
        return False

    sim = text_similarity(get("description"), _field(other, "description"))
    same_street = bool(street_stems(get("locality"), get("description"))
                       & street_stems(_field(other, "locality"), _field(other, "description")))
    if sim is not None and sim < TEXT_DIFFERENT and not same_street:
        return False                       # úplně jiný popis a nic nenaznačuje stejnou adresu
    if (sim is None or sim < TEXT_SAME) and different_streets(lst, other):
        return False                       # v adrese má každý jinou ulici (Želatovská x Fügnerova)
    if not (area and other_area):
        # bez plochy jen stejný text a skoro stejná cena
        return sim is not None and sim >= TEXT_SAME and gap <= PRICE_TOLERANCE
    if gap <= PRICE_TOLERANCE:
        return True
    layout_ok = get("kind") != "byt" or bool(subtype and other_subtype and subtype == other_subtype)
    same_place = same_street and layout_ok and (sim is None or sim >= TEXT_DIFFERENT)
    return same_place or (sim is not None and sim >= TEXT_SAME)
