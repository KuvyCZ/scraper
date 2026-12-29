"""flip/model.py — jednotný tvar inzerátu napříč všemi 4 zdroji (byty i domy).

Všechna obsahová pole jsou Optional: None = zdroj hodnotu nedal nebo ji nešlo
spolehlivě přečíst. Nikdy se nehádá.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def price_steps(history: list[tuple[int | None, str]]) -> list[tuple[int, str]]:
    """Historie cen -> jen skutečné změny: bez "cena na dotaz" (None) a bez opakování."""
    steps: list[tuple[int, str]] = []
    for price, seen_at in history:
        if price and (not steps or steps[-1][0] != price):
            steps.append((price, seen_at))
    return steps


def chain_history(row, members, history) -> list[tuple[int | None, str]]:
    """Historie cen inzerátu i s jeho dřívějšími vloženími na stejném webu (smazaný a znovu
    vložený inzerát). `history` = funkce (zdroj, id) -> [(cena, kdy)]."""
    own = (row["source"], row["external_id"])
    older = [m for m in members if m["source"] == row["source"] and (m["source"], m["external_id"]) != own
             and m["first_seen"] < row["first_seen"]]
    out = [(p, t) for m in older for p, t in history(m["source"], m["external_id"]) if t < row["first_seen"]]
    return sorted(out, key=lambda x: x[1]) + list(history(*own))


@dataclass(slots=True)
class Listing:
    source: str                        # "sreality" | "realingo" | "bazos" | "reality_sumperk"
    external_id: str                   # ID na portálu
    url: str
    kind: str                          # "byt" | "dum"

    subtype: str | None = None         # byt: "2+1" …; dům: "Rodinný", "Chalupa", "Zemědělská usedlost" …
    price: int | None = None           # Kč; None = "cena na dotaz"
    area_m2: float | None = None       # užitná plocha
    land_m2: float | None = None       # pozemek (jen domy)
    town: str | None = None            # kanonický název sledované obce (flip/towns.py), None = mimo oblast
    locality: str | None = None        # lokalita tak, jak ji psal portál (pro zprávu)
    description: str | None = None
    building_condition: str | None = None  # strukturovaný stav (jen Sreality): "Před rekonstrukcí" …
    energy_rating: str | None = None   # A–G
    gps_lat: float | None = None
    gps_lon: float | None = None

    # Bazoš nemá strukturovaná pole -> plocha/dispozice z textu; "low" = něco chybí.
    parse_confidence: str = "high"
    scraped_at: str = field(default_factory=utc_now_iso)

    # krátké číslo nemovitosti pro Telegram (/find 1234) — vyplní pipeline z DB
    code: int | None = None

    # True = tento běh stáhl detail (popis/stav) -> uloží se detail_fetched_at
    detail_fetched: bool = False

    # vyplní pipeline: kolikrát už byl stejný inzerát na tomto webu vložený dřív a od kdy
    reposts: int = 0
    first_posted: str | None = None

    # vyplní pipeline: (source, url) dalších portálů se stejnou nemovitostí
    duplicate_sources: list[tuple[str, str]] = field(default_factory=list)

    def __post_init__(self) -> None:
        # Sreality posílá cenu jako desetinné číslo (4990000.0). SQLite ji uloží jako celé, ale
        # kód, který čte číslice ceny, na tečce spadl -> dál jde vždy celé číslo.
        if self.price is not None:
            self.price = round(self.price)

    @property
    def key(self) -> tuple[str, str]:
        return (self.source, self.external_id)

    @property
    def in_area(self) -> bool:
        return self.town is not None

    @property
    def price_per_m2(self) -> float | None:
        if self.price and self.area_m2 and self.area_m2 > 0:
            return self.price / self.area_m2
        return None


LISTING_ROW_FIELDS = ("source", "external_id", "url", "kind", "subtype", "price", "area_m2", "land_m2", "town",
                      "locality", "description", "building_condition", "energy_rating", "gps_lat", "gps_lon",
                      "parse_confidence")


def listing_from_row(row) -> Listing:
    """Řádek tabulky listings -> Listing (pro přepočet skóre uložených inzerátů)."""
    return Listing(**{f: row[f] for f in LISTING_ROW_FIELDS})


@dataclass
class FetchResult:
    """Výsledek jednoho běhu zdroje.

    `raw_count` = kolik inzerátů zdroj vůbec rozparsoval (PŘED filtry). Když je 0,
    nejspíš se změnil web (redesign) — to se počítá jako selhání, ne jako "nic nového".
    `complete` = False, když zdroj část inzerátů odložil na další běh (Sreality: strop
    detailů). Při prvním běhu se pak shrnutí posílá až s kompletním seznamem.
    `full_scan` = True, když zdroj prošel CELOU nabídku (žádný strop stránek, žádná
    chyba stránky) a vrátil všechny inzeráty, které už v DB má. Jen pak jde říct,
    že inzerát, který chybí, z webu zmizel (prodaný / stažený). Bazoš je vždy False:
    čte jen nejnovější stránky celostátní kategorie.
    `covered` = když full_scan není: okresy, které zdroj prošel celé (hodnota None), nebo od
    nejlevnějšího do určité ceny (strop stránek). I tam jde poznat, že inzerát zmizel.
    `full_kinds` = když full_scan není: typy ("byt", "dum"), které zdroj prošel celé.
    """

    listings: list[Listing]
    raw_count: int
    complete: bool = True
    full_scan: bool = False
    covered: dict[str, float | None] = field(default_factory=dict)
    full_kinds: set[str] = field(default_factory=set)
