"""flip/dedup.py — je to stejná nemovitost na jiném portálu?

Duplicita = stejný typ (byt/dům) AND stejná obec AND cena do 2 % AND plocha do
2 m² (domy do 3 %, plochu domu portály uvádějí méně přesně) AND u bytů stejná
dispozice, pokud ji znají obě strany. Bez plochy jen se stejným textem popisu (viz
níž) — dva různé byty v Šumperku za stejnou cenu jsou běžné, falešná shoda by schovala nabídku.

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
"""

from __future__ import annotations

import re
from typing import Any, Mapping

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


def street_stems(locality: str | None, description: str | None) -> set[str]:
    return {_stem(s) for s in streets(locality) | text_streets(description)} - {""}


def _words(text: str | None) -> list[str]:
    return re.findall(r"[a-z0-9]+", normalize(text or ""))


def text_similarity(a: str | None, b: str | None) -> float | None:
    """Podíl společných pětic slov (vůči kratšímu popisu); None = některý popis je moc krátký."""
    wa, wb = _words(a), _words(b)
    if len(wa) < MIN_WORDS or len(wb) < MIN_WORDS:
        return None
    sa = {" ".join(wa[i:i + SHINGLE]) for i in range(len(wa) - SHINGLE + 1)}
    sb = {" ".join(wb[i:i + SHINGLE]) for i in range(len(wb) - SHINGLE + 1)}
    return len(sa & sb) / min(len(sa), len(sb))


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
    if not (area and other_area):
        # bez plochy jen stejný text a skoro stejná cena
        return sim is not None and sim >= TEXT_SAME and gap <= PRICE_TOLERANCE
    if gap <= PRICE_TOLERANCE:
        return True
    layout_ok = get("kind") != "byt" or bool(subtype and other_subtype and subtype == other_subtype)
    return (same_street and layout_ok) or (sim is not None and sim >= TEXT_SAME)
