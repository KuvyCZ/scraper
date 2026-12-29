"""flip/sanity.py — kontrola nesmyslných hodnot, než se inzerát uloží a oskóruje.

Vzniklo z reálných dat z NAS (říjen 2026):
  * pronájem v kategorii prodej (2+1 za "11 000 Kč") dostal skóre 100 a 🔥;
  * Bazoš u domů bral plochu pozemku ("RD Lesnice 691 m²") jako plochu domu,
    takže Kč/m² vyšlo extrémně nízko a dům vypadal jako trhák;
  * Sreality občas vrátí pozemek 1 m²;
  * Realingo u kategorie "ostatní byty" nemá dispozici ani plochu, i když jsou v popisu.

Z dat za listopad–prosinec 2026:
  * zástupná cena realitky "13 987 654 Kč" u tří různých domů ve Vikýřovicích (řada číslic
    9-8-7-6-5-4) kazila medián obce -> taková cena = "cena na dotaz";
  * "Cena v EUR 188 000" na Bazoši se četla jako 188 000 Kč (byt v Olomouci za 4 tis./m²).

Pravidlo zůstává: nehádat. Podezřelá hodnota se zahodí (None), nevymýšlí se nová.
"""

from __future__ import annotations

import logging
import re

from flip.model import Listing
from flip.text import looks_like_rental, looks_like_wanted, parse_area, parse_layout

log = logging.getLogger("flip.sanity")

MIN_SALE_PRICE = 50_000          # pod tím to není prodejní cena (nájem, poplatek, "1 Kč")
RENTAL_PRICE_MAX = 100_000       # pronájem v textu + cena pod tím = měsíční nájem
MIN_LAND_M2 = 10
FLAT_AREA_RANGE = (12, 300)
HOUSE_AREA_MAX = 600             # "dům 691 m²" na Bazoši je skoro vždy pozemek
PLACEHOLDER_RUN = 6              # 6+ číslic za sebou vzestupně/sestupně (123456, 987654) = zástupná cena
EURO_PRICE_MAX = 2_000_000       # číslo v EUR je proti cenám v Kč malé; nad tím se EUR neřeší
_EURO_RE = re.compile(r"€|\bEUR\b", re.IGNORECASE)
_CZK_AFTER_RE = re.compile(r"^\s*,?-?\s*(?:Kč|Kc|CZK)", re.IGNORECASE)


def is_placeholder_price(price: int | None) -> bool:
    """13 987 654 / 1 234 567 Kč: řada aspoň 6 číslic po sobě jdoucích (nahoru nebo dolů).
    Realitky ji dávají místo ceny ("na dotaz"); skutečná cena tak nevypadá."""
    if not price:
        return False
    digits = [int(d) for d in str(round(price))]
    up = down = 1
    for a, b in zip(digits, digits[1:]):
        up = up + 1 if b == a + 1 else 1
        down = down + 1 if b == a - 1 else 1
        if up >= PLACEHOLDER_RUN or down >= PLACEHOLDER_RUN:
            return True
    return False


def priced_in_euro(price: int | None, text: str | None) -> bool:
    """Cena je v eurech: totéž číslo stojí v textu hned vedle "EUR"/"€" ("Cena v EUR 188 000",
    "188.000 €") a nenásleduje za ním "Kč". "EURO okna" se nepočítá (není to slovo EUR)."""
    if not price or price >= EURO_PRICE_MAX or not text:
        return False
    groups = f"{price:,}".split(",")                       # 188000 -> ["188", "000"]
    number = re.compile(r"(?<!\d[\s .,])(?<![\d.,])" + r"[\s .,]?".join(groups)
                        + r"(?![\s .,]?\d)")
    for m in number.finditer(text):
        if _CZK_AFTER_RE.match(text[m.end():m.end() + 8]):
            continue
        if _EURO_RE.search(text[max(0, m.start() - 25):m.end() + 25]):
            return True
    return False


def bogus_price_reason(price: int | None, text: str | None) -> str | None:
    """"placeholder" | "euro" | None — cena, kterou nejde brát jako cenu v Kč."""
    if is_placeholder_price(price):
        return "placeholder"
    if priced_in_euro(price, text):
        return "euro"
    return None


def drop_bogus_price(lst: Listing) -> None:
    """Zástupnou nebo eurovou cenu -> None ("cena na dotaz"). Eura se hledají v popisu; Bazoš
    ho má vždy ve výpisu, Sreality a Realingo mají cenu strukturovaně v Kč."""
    reason = bogus_price_reason(lst.price, lst.description)
    if reason:
        log.info("%s #%s: cena %s Kč nevypadá jako cena v Kč (%s) — beru jako 'na dotaz'",
                 lst.source, lst.external_id, lst.price, reason)
        lst.price = None


def clean(lst: Listing) -> Listing | None:
    """Opraví/zahodí podezřelé hodnoty. None = inzerát vůbec není prodej (pronájem, poptávka)."""
    if looks_like_wanted(lst.description):
        log.info("%s #%s: poptávka (někdo shání, neprodává) — přeskočeno", lst.source, lst.external_id)
        return None
    if lst.price is not None and lst.price < RENTAL_PRICE_MAX and looks_like_rental(lst.description):
        log.info("%s #%s: vypadá jako pronájem (%s Kč) — přeskočeno", lst.source, lst.external_id, lst.price)
        return None
    if lst.price is not None and lst.price < MIN_SALE_PRICE:
        lst.price = None
    drop_bogus_price(lst)

    if lst.land_m2 is not None and lst.land_m2 < MIN_LAND_M2:
        lst.land_m2 = None

    # chybějící dispozice/plocha: zkusit popis (Realingo "ostatní byty")
    if lst.kind == "byt" and lst.subtype is None:
        lst.subtype = parse_layout(lst.description)
    if lst.area_m2 is None and lst.description:
        lst.area_m2 = parse_area(lst.description)

    if lst.area_m2 is not None:
        if lst.kind == "byt" and not FLAT_AREA_RANGE[0] <= lst.area_m2 <= FLAT_AREA_RANGE[1]:
            lst.area_m2 = None
        elif lst.kind == "dum":
            if lst.land_m2 is not None and abs(lst.area_m2 - lst.land_m2) < 1:
                lst.area_m2 = None                       # stejné číslo = pozemek
            elif lst.area_m2 > HOUSE_AREA_MAX:
                if lst.land_m2 is None:
                    lst.land_m2 = lst.area_m2
                lst.area_m2 = None
    return lst
