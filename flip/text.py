"""flip/text.py — čtení signálů z textu inzerátu (stav, motivace prodejce, rizika, typ domu).

Keywordy se porovnávají bez diakritiky a velikosti písmen. Výstupy jsou vždy
pravděpodobnostní ("pravděpodobně před rekonstrukcí") — popis píše prodejce.
"""

from __future__ import annotations

import re
from functools import lru_cache

from flip.towns import normalize


def _norm_all(items: list[str]) -> tuple[str, ...]:
    return tuple(normalize(x) for x in items)


# --- stav --- #
# Pravidla jsou odladěná na 2 600 inzerátech ze Sreality, kde je vedle popisu i strukturovaný stav
# (prosinec 2026; půlka na ladění, čísla z druhé půlky). Seznam frází znal "k rekonstrukci", ale ne
# "KE KOMPLETNÍ rekonstrukci" (nejsilnější signál v datech): našel 45 % domů a bytů k opravě,
# teď 62 %, hotových 39 % -> 55 %, se stejným podílem omylů (~9 % a ~16 %).
_HOW = r"(?:(?:nutne|celkove|kompletni|uplne|generalni|totalni|zasadni|rozsahle|vyrazne|velmi|vetsi|nasledne|vlastni|dalsi|planovane) ){0,3}"
_NEEDS_RENO_RE = re.compile(
    rf"\b(?:ke? {_HOW}(?:rekonstrukci|prestavbe|renovaci|demolici|zbourani|odstraneni)"
    r"|(?:urcen\w*|ceka) na (?:\w+ ){0,2}(?:rekonstrukci|opravu|demolici)"
    r"|pred (?:(?:celkovou|kompletni|nutnou|planovanou|generalni) )?rekonstrukci"
    r"|(?:nutna|nutnost|potreba|vyzaduje|vyzadujici|vyzaduji|potrebuje) (?:\w+ ){0,2}(?:rekonstrukc|renovac|oprav)\w*"
    r"|(?:spatn|horsi|havarijni|dezolatni|zchatral)\w*(?: technick\w*)? stav\w*|zchatral\w*|neobyvateln\w*|holobyt"
    r"|umakartov\w* (?:jadr|koupeln)\w*|puvodni bytove jadro|puvodnim bytovym jadrem)\b")
# "v roce 2010 došlo ke kompletní rekonstrukci", "není potřeba oprav", "garáž k rekonstrukci"
_NOT_WHOLE_BEFORE_RE = re.compile(
    r"(?:doslo|dochaz\w+|pristoup\w+|dojde|dojit)\W+(?:\w+\W+){0,4}$"
    r"|(?:neni|nejsou|bez|nevyzaduje|odpada|zadna|nemusi\w*)\W+(?:\w+\W+){0,4}$"
    r"|(?:garaz|kuln\w+|stodol\w*|chatk\w*|hospodarsk\w+ \w+|koupeln\w*|kuchyn\w*|puda|pudy|sklep\w*|bazen|balkon"
    r"|pudni prostor\w*)\W+(?:\w+\W+){0,2}$")
_NOT_WHOLE_AFTER_RE = re.compile(r"^\W*(?:\w+\W+){0,3}?doslo")
_RENOVATED_RE = re.compile(
    r"\bpo (?:\w+ ){0,2}rekonstrukci\b"
    r"|\b(?:kompletne|celkove|nove|cerstve|castecne|vkusne|zcela|kvalitne|nakladne|nadherne|krasne|stylove|moderne)"
    r" (?:z)?rekonstruovan\w*"
    r"|\b(?:byt|dum|jednotka|nemovitost|interier)\b(?:\W+\w+){0,6}\W+pros(?:el|la|lo)\W+(?:\w+\W+){0,3}?"
    r"(?:kompletni|celkovou|rozsahlou|generalni|nakladnou|peclivou|citlivou|zdarilou)\W+(?:\w+\W+){0,2}?rekonstrukci"
    r"|\bzrekonstruovano\b|\bnova kuchynska linka\b|\bluxusni|\bdesignov|\bnovostavb|\bna klic\b")
ORIGINAL_STATE_KW = _norm_all([
    "původní stav", "původním stavu", "původní zachovalý", "k modernizaci",
    "vhodný k úpravám", "stav před modernizací", "částečné rekonstrukci", "částečná rekonstrukce",
])
# Novostavba / developerský projekt z textu (Realingo a Bazoš stav neuvádějí).
_NEW_BUILD_RE = re.compile(
    r"klientsk\w+ zmen|\bv novostavbe\b|\b(?:je|jsou|aktualne|jednotka) ve vystavbe\b|\bprojektu? rezidence\b|\bnovy (?:moderni )?byt\b"
    r"|developersk\w+ projekt|(?:dokonceni|zahajeni) (?:\w+ ){0,2}(?:vystavby|stavby|projektu)|\bnovostavb\w+ (?:rodinn|bytov|radov|dvojdom)"
    r"|(?:prodej|nabiz\w+|prodeji) (?:\w+ ){0,3}novostavb")

# --- motivace prodejce --- #
MOTIVATED_KW = _norm_all([
    "dědictví", "z pozůstalosti", "po zesnul", "nutný prodej", "nutno prodat", "rychlé jednání",
    "při rychlém jednání", "sleva při rychl", "stěhování do zahraničí", "spěšný prodej",
    "výrazná sleva", "zlevněno", "cena k jednání", "cena dohodou",
])
# "rozvod" jako slovo z textu nejde: ze 683 výskytů byly všechny rozvody elektřiny, vody a topení
_MOTIVATED_RE = re.compile(r"\bspech(?:a|am|ame)\b|(?:z duvodu|kvuli|duvodem \w+ je|po) rozvodu?\b(?! (?:elektr|vod|top|plyn|tepl))")

# --- rizika: neblokují, ale MUSÍ být ve zprávě vidět --- #
RISK_KW: dict[str, tuple[str, ...]] = {
    "tenant": _norm_all(["s nájemníkem", "nájemní smlouva na dobu", "pronajatý", "obsazený nájemník"]),
    "easement": _norm_all(["věcné břemeno", "věcným břemenem", "doživotní užívání", "služebnost"]),
    "coop": _norm_all(["družstevní", "převod členských práv", "převod družstevního podílu"]),
}
# Vážná rizika (půlí skóre a berou 🔥) se čtou v souvislosti. Dřív stačilo slovo, a tak 3 ze 4
# "vážných rizik" byl běžný dům s půdou nebo byt s podílem na zahradě.
_SHARE_RE = re.compile(r"spoluvlastnick\w+ podil\w*|idealni\w* (?:spoluvlastnick\w+ )?podil\w*|\bid\. ?(?:podil|1/)|podil\w* 1/2"
                       r"|prodej podilu|podil\w* o velikosti|idealni 1/2|podilovem spoluvlastnictvi")
_SHARE_EXTRA_BEFORE_RE = re.compile(r"soucasti|nalezi|spojen|patri|sklep|vcetne|pozemk|garaz|balkon|pudni|ktery nabizi")
_SHARE_EXTRA_AFTER_RE = re.compile(r"^\W*(?:[\w/]+\W+){0,5}?na (?:\w+ ){0,2}?(?:zahrad|pozem|spolecn|predzahrad|pradeln|dvor|prilehl)")
_AUCTION_RE = re.compile(r"predmet\w* (?:\w+ ){0,3}(?:drazb|aukc)|on-?line aukc|elektronick\w+ (?:aukc|drazb)|drazebni"
                         r"|vyvolavaci cen|/drazba/|odkaz na (?:aukc|drazb)|\bdrazb[aouye]\b|\bv aukci\b|formou aukce")
_AUCTION_MAYBE_RE = re.compile(r"vice zajemcu|muze \w+ vyuzit")      # "při více zájemcích proběhne aukce" = běžný prodej
_ATTIC_RE = re.compile(r"k vybudovani bytu|nebytov\w+ (?:prostor|jednotk)\w*|\bpudni prostor\w*|\bjedna se (?:o )?pudu\b")
_ATTIC_IS_IT_RE = re.compile(r"(?:veden|evidovan|zapsan|zkolaudovan|jedna se|prodej|prodeji|nabizime)\w*\W+(?:\w+\W+){0,4}$")
_ATTIC_EXTRA_RE = re.compile(r"soucasti|nalezi|\btake\b|\bnavic\b|patri|sklep")

# --- poptávka ("Koupím dům", "Nabídněte RD") není nabídka --- #
_WANTED_RE = re.compile(
    r"^\W*(?:poptavk|poptavam|shanim|koupim|koupime|kupim|vykoupim|hledam(?:e)? (?:\w+ ){0,3}(?:dum|domek|byt|chalup|ke koupi)"
    r"|nabidnete (?:mi |nam )?(?:rd|rodinn|dum|domek|byt|chalup))")
RISK_LABELS: dict[str, str] = {
    "share": "only a share of the property (podíl)",
    "auction": "auction (dražba/aukce)",
    "tenant": "sitting tenant",
    "easement": "easement / lifelong right of use (věcné břemeno)",
    "coop": "co-op flat (družstevní) — mortgage harder",
    "attic": "attic / non-residential space, not a finished flat",
}

# --- typ domu --- #
HOUSE_SUBTYPE_KW: list[tuple[str, tuple[str, ...]]] = [
    ("Chata", _norm_all(["chata", "chaty", "chatka", "chatku", "chatu", "zahradní chat"])),
    ("Chalupa", _norm_all(["chalupa", "chalupu", "chalupy"])),
    ("Zemědělská usedlost", _norm_all(["usedlost", "statek", "zemědělská", "hospodářská stavení", "grunt"])),
    ("Vila", _norm_all(["vila", "vilu", "vily"])),
    ("Vícegenerační dům", _norm_all(["vícegenerační"])),
]
EXCLUDED_HOUSE_SUBTYPES = {"Chata", "Na klíč"}     # malá chata / novostavba na klíč = není flip
TAGGED_HOUSE_SUBTYPES = {"Chalupa"}                # může být celoroční dům, ale ověř

LAYOUT_RE = re.compile(r"\b(\d)\s*\+\s*(kk|\d)\b", re.IGNORECASE)
_M2 = r"(?:m(?:&sup2;|²|2)(?![\w])|㎡|m\.?\s*čtvere[čc]n\w*|metr\w*\s+čtvere[čc]n\w*)"
AREA_RE = re.compile(r"(\d{1,4}(?:[.,]\d+)?)\s*" + _M2, re.IGNORECASE)
LAND_RE = re.compile(r"pozem\w*[^0-9]{0,40}?(\d[\d\s.]{1,8})\s*" + _M2, re.IGNORECASE)
# výslovně pojmenovaná plocha bytu/domu má přednost před první zmínkou "m²"
LABELLED_AREA_RE = re.compile(
    r"(?:užitn|podlahov|obytn)\w*\s+ploch\w*[^0-9]{0,20}?(\d{1,4}(?:[.,]\d+)?)\s*" + _M2, re.IGNORECASE,
)
# plocha těsně za těmito slovy není plocha bytu/domu ("zahrada 200 m²", "pokoj 24 m²")
_NOT_LIVING_AREA_KW = (
    "zahrad", "pozem", "parcel", "sklep", "balkon", "lodzi", "teras", "garaz", "dvur", "pokoj",
    "kuchyn", "loznic", "koupel", "satn", "puda", "pudni", "zastaven",
)


def _any(keywords: tuple[str, ...], text_norm: str) -> bool:
    return any(kw in text_norm for kw in keywords)


def condition_from_text(text: str | None) -> str | None:
    """Hrubý stav z popisu: "needs_reno" | "original" | "renovated" | None (nic nevíme)."""
    if not text:
        return None
    t = normalize(text)
    for m in _NEEDS_RENO_RE.finditer(t):
        if not (_NOT_WHOLE_BEFORE_RE.search(t[max(0, m.start() - 60):m.start()])
                or _NOT_WHOLE_AFTER_RE.search(t[m.end():m.end() + 30])):
            return "needs_reno"
    if _RENOVATED_RE.search(t):
        return "renovated"
    if _any(ORIGINAL_STATE_KW, t):
        return "original"
    return None


@lru_cache(maxsize=4096)
def is_new_build_text(text: str | None) -> bool:
    """Novostavba nebo developerský projekt podle popisu (jen když stav není strukturovaný)."""
    # "k demolici, vhodné pro novostavbu rodinného domu" novostavba není
    return bool(text) and bool(_NEW_BUILD_RE.search(normalize(text))) and condition_from_text(text) != "needs_reno"


def is_motivated(text: str | None) -> bool:
    if not text:
        return False
    t = normalize(text)
    return _any(MOTIVATED_KW, t) or bool(_MOTIVATED_RE.search(t))


def looks_like_wanted(text: str | None) -> bool:
    """Inzerát "koupím / sháním / nabídněte" (Bazoš): nic se neprodává."""
    return bool(text) and bool(_WANTED_RE.search(normalize(text)[:150]))


def _is_share(t: str) -> bool:
    """Prodává se jen podíl? "Součástí je podíl na zahradě" u bytu riziko není."""
    return any(not _SHARE_EXTRA_BEFORE_RE.search(t[max(0, m.start() - 60):m.start()])
               and not _SHARE_EXTRA_AFTER_RE.search(t[m.end():m.end() + 70]) for m in _SHARE_RE.finditer(t))


def _is_auction(t: str) -> bool:
    return any(not _AUCTION_MAYBE_RE.search(t[max(0, m.start() - 90):m.start()]) for m in _AUCTION_RE.finditer(t))


def _is_attic(t: str) -> bool:
    """Prodává se půda nebo nebytový prostor? Půda jako příslušenství riziko není."""
    for m in _ATTIC_RE.finditer(t):
        before = t[max(0, m.start() - 60):m.start()]
        if (m.start() < 60 or _ATTIC_IS_IT_RE.search(before)) and not _ATTIC_EXTRA_RE.search(before):
            return True
    return False


def risks(text: str | None, kind: str = "byt") -> list[str]:
    """Klíče rizik nalezených v textu. Půda u domu (`kind="dum"`) riziko není, je to výhoda."""
    if not text:
        return []
    t = normalize(text)
    found = [key for key, hit in (("share", _is_share), ("auction", _is_auction)) if hit(t)]
    found += [key for key, kws in RISK_KW.items() if _any(kws, t)]
    if kind == "byt" and _is_attic(t):
        found.append("attic")
    return found


def house_subtype_from_text(text: str | None) -> str:
    """Typ domu z titulku/popisu; výchozí "Rodinný"."""
    if text:
        t = normalize(text)
        for subtype, kws in HOUSE_SUBTYPE_KW:
            # začátek slova: "vila" nesmí chytit cizí slovo, "chata" ne "chatová oblast" uprostřed
            if any(re.search(r"\b" + re.escape(kw), t) for kw in kws):
                return subtype
    return "Rodinný"


def parse_layout(text: str | None) -> str | None:
    if not text:
        return None
    m = LAYOUT_RE.search(text)
    return f"{m.group(1)}+{m.group(2).lower()}" if m else None


def parse_area(text: str | None) -> float | None:
    """Plocha bytu/domu z textu: pojmenovaná ("užitná plocha 80 m²"), jinak první
    zmínka m², která NENÍ pozemek, zahrada, sklep, pokoj apod."""
    if not text:
        return None
    m = LABELLED_AREA_RE.search(text)
    if m:
        value = float(m.group(1).replace(",", "."))
        if 10 <= value <= 2000:
            return value
    land_spans = [m.span(1) for m in LAND_RE.finditer(text)]
    for m in AREA_RE.finditer(text):
        if any(start <= m.start(1) < end for start, end in land_spans):
            continue
        # jen kus textu před číslem v rámci stejné části věty
        before = normalize(re.split(r"[,;|.\n]", text[max(0, m.start(1) - 25):m.start(1)])[-1])
        if any(kw in before for kw in _NOT_LIVING_AREA_KW):
            continue
        value = float(m.group(1).replace(",", "."))
        if 10 <= value <= 2000:
            return value
    return None


def parse_land(text: str | None) -> float | None:
    if not text:
        return None
    m = LAND_RE.search(text)
    if not m:
        return None
    digits = re.sub(r"[\s.]", "", m.group(1))
    return float(digits) if digits.isdigit() else None


def parse_price(text: str | None) -> int | None:
    """"1 290 000 Kč" -> 1290000. Text bez číslic ("Dohodou", "V RK") -> None."""
    if not text:
        return None
    digits = "".join(re.findall(r"\d+", text))
    if not digits:
        return None
    value = int(digits)
    return value if value >= 10_000 else None  # "1 Kč" / "0 Kč" = cena na dotaz


RENTAL_KW = _norm_all(["k pronájmu", "nabízíme pronájem", "pronájem bytu", "pronájem domu", "měsíční nájem",
                       "nájemné", "kč/měsíc", "kč měsíčně"])


def looks_like_rental(text: str | None) -> bool:
    """Pronájem omylem v kategorii prodej (cena je pak měsíční nájem)."""
    return bool(text) and _any(RENTAL_KW, normalize(text))
