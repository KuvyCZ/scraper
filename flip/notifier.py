"""flip/notifier.py — Telegram zprávy (Bot API, parse_mode HTML).

Nikdy nevyhazuje výjimku ven: chyba se zaloguje a vrátí False (zpráva se pak
zkusí znovu příští běh, protože se neoznačí jako odeslaná). dry_run jen loguje.
"""

from __future__ import annotations

import html
import json
import logging
import re
import time
from datetime import datetime
from types import SimpleNamespace
from typing import Any, Mapping

import httpx

from flip.market import scope_label
from flip.model import Listing
from flip.scoring import ScoreResult
from flip.sources import DISPLAY_NAMES
from flip.text import RISK_LABELS, TAGGED_HOUSE_SUBTYPES
from flip.towns import normalize

log = logging.getLogger("flip.notifier")

API_URL = "https://api.telegram.org/bot{token}/sendMessage"
METHOD_URL = "https://api.telegram.org/bot{token}/{method}"
SIMILAR_PREFIX = "sim:"           # callback_data tlačítka "🔎 Similar nearby": sim:{source}:{external_id}
FAV_PREFIX = "fav:"               # callback_data tlačítka "⭐ Save": fav:{source}:{external_id}
MAX_LEN = 4000  # Telegram limit 4096 znaků, počítá se VIDITELNÝ text (bez HTML značek a adres odkazů)


def e(value: object) -> str:
    return html.escape(str(value)) if value is not None else "—"


def visible_len(text: str) -> int:
    """Délka, jak ji počítá Telegram: bez značek, v jednotkách UTF-16 (emoji = 2)."""
    return len(html.unescape(re.sub(r"<[^>]+>", "", text)).encode("utf-16-le")) // 2


def split_message(text: str, limit: int = MAX_LEN) -> list[str]:
    """Dlouhá zpráva -> víc zpráv, dělí se jen mezi řádky (blok <pre> se zavře a znovu otevře).
    Dřív se text uřízl na 4000. znaku i s adresami odkazů: /best 25 tak skončil uprostřed
    <a href=…>, Telegram ho odmítl a nepřišlo nic."""
    if visible_len(text) <= limit:
        return [text]
    parts: list[str] = []
    current: list[str] = []
    size, in_pre = 0, False
    for line in text.split("\n"):
        n = visible_len(line) + 1
        if n > limit:                      # jediný obří řádek: bez značek, ať se nerozbije HTML
            line = html.escape(html.unescape(re.sub(r"<[^>]+>", "", line))[: limit // 2] + "…")
            n = visible_len(line) + 1
        if current and size + n > limit:
            parts.append("\n".join(current) + ("</pre>" if in_pre else ""))
            current, size = (["<pre>" + line] if in_pre else [line]), n
        else:
            current.append(line)
            size += n
        in_pre = (in_pre or "<pre>" in line) and "</pre>" not in line
    parts.append("\n".join(current))
    return [p for p in parts if visible_len(p.strip())]


def czk(value: float | None) -> str:
    """2450000 -> '2 450 000 Kč'."""
    if value is None:
        return "—"
    return f"{round(value):,} Kč".replace(",", " ")


def czk_short(value: float | None) -> str:
    """2450000 -> '2.45M', 480000 -> '480k'."""
    if value is None:
        return "—"
    sign = "−" if value < 0 else "+"
    v = abs(value)
    body = f"{v / 1_000_000:.2f}".rstrip("0").rstrip(".") + "M" if v >= 1_000_000 else f"{round(v / 1000)}k"
    return f"{sign}{body}"


def money_short(value: float | None) -> str:
    return czk_short(value).lstrip("+")


def short_date(iso_ts: str | None) -> str:
    """'2026-10-12T08:00:00+00:00' -> '12 Oct'."""
    if not iso_ts:
        return "—"
    try:
        dt = datetime.fromisoformat(iso_ts)
    except ValueError:
        return iso_ts[:10]
    return f"{dt.day} {dt.strftime('%b')}"


def price_story(steps: list[tuple[int, str]], *, max_steps: int = 5) -> str | None:
    """[(3790000, t0), (3550000, t1), (3450000, t2)] -> '3.79M → 3.55M → 3.45M in 18 days (2 cuts, −9 %)'.
    None = cena se nikdy neměnila."""
    if len(steps) < 2:
        return None
    prices = [p for p, _ in steps]
    shown = [money_short(p) for p in prices[-max_steps:]]
    if len(prices) > max_steps:
        shown.insert(0, "…")
    cuts = sum(1 for a, b in zip(prices, prices[1:]) if b < a)
    rises = len(prices) - 1 - cuts
    try:
        days = (datetime.fromisoformat(steps[-1][1]) - datetime.fromisoformat(steps[0][1])).days
    except ValueError:
        days = None
    total = (prices[-1] / prices[0] - 1) * 100
    bits = []
    if cuts:
        bits.append(f"{cuts} cut{'s' if cuts > 1 else ''}")
    if rises:
        bits.append(f"{rises} rise{'s' if rises > 1 else ''}")
    bits.append(f"{total:+.0f} %".replace("-", "−"))
    when = f" in {days} day{'s' if days != 1 else ''}" if days else ""
    return f"{' → '.join(shown)}{when} ({', '.join(bits)})"


def link(url: str, text: str) -> str:
    return f'<a href="{html.escape(url, quote=True)}">{e(text)}</a>'


def describe_kind(lst: Listing) -> str:
    if lst.kind == "byt":
        return f"Flat {lst.subtype}" if lst.subtype else "Flat"
    sub = {
        "Rodinný": "Family house", "Vila": "Villa", "Chalupa": "Chalupa (cottage)",
        "Zemědělská usedlost": "Farmhouse", "Vícegenerační dům": "Multi-generation house",
        "Památka/jiné": "Historic/other house",
    }.get(lst.subtype or "", lst.subtype or "House")
    return sub


def _body(lst: Listing, res: ScoreResult) -> list[str]:
    lines: list[str] = []

    size = []
    if lst.area_m2:
        size.append(f"{lst.area_m2:g} m²")
    if lst.land_m2:
        size.append(f"land {lst.land_m2:,.0f} m²".replace(",", " "))
    if size:
        lines.append(" · ".join(size))

    price = f"<b>{czk(lst.price)}</b>" if lst.price else "<b>price on request</b>"
    if res.ppm2:
        price += f" · {czk(res.ppm2)}/m²"
        if res.vs_median_pct is not None:
            price += f" ({res.vs_median_pct:+.0f} % vs median, {comparison_text(lst, res)})"
    lines.append(price)
    if res.price_suspect:
        lines.append("⚠️ price is suspiciously low for its size (a share, auction, euro price or typo?). "
                     "Check the listing; no flip estimate or 🔥 for this one.")

    if res.condition_label:
        lines.append(f"🔨 {e(res.condition_label)}")
    else:
        lines.append("🔨 condition unknown — check photos")

    est = res.estimate
    if est:
        verdict = "✅" if est.margin > 0 else "❌"
        lines.append(
            f"💰 Flip estimate: sells ~{money_short(est.arv)} after reno · reno ~{money_short(est.reno_cost)}"
            f" · costs ~{money_short(est.holding_cost)} → {verdict} <b>{czk_short(est.margin)} ({est.margin_pct:+.0f} %)</b>"
        )
        where = scope_label(res.market.arv_scope, lst.town)
        if res.market.arv_adjusted:
            where += f", scaled to {e(lst.town)} prices"
        sale = res.market.sale
        haggle = (f"sale price assumes asking prices fall {sale.drop_pct:.0f} % before selling, as {sale.n} gone "
                  f"listings did{' in this okres' if sale.scope == 'okres' else ''}, plus 5 % haggling"
                  if sale else "sale price assumes the usual haggling off asking")
        lines.append(f"   <i>from {res.market.arv_n} renovated listings in {where}; {haggle}</i>")
    elif res.needs_work:
        lines.append("💰 Flip estimate: not enough renovated listings nearby yet to estimate resale price")

    extra = []
    if story := price_story(res.price_steps):
        icon = "📉" if res.price_steps[-1][0] < res.price_steps[0][0] else "💲"
        extra.append(f"{icon} {story}")
    elif res.price_drop_pct and res.price_drop_pct > 0:
        extra.append(f"📉 {res.price_drop_pct:.0f} % cheaper than when first seen")
    days = res.days_on_market or 0
    if res.listed_before_start:
        since = f"online {days}+ days" if days >= 1 else "already online"
        extra.append(f"⏳ {since} (already up when first seen)")
    elif days >= 30:
        extra.append(f"⏳ {days} days on market")
    if lst.reposts:
        extra.append(f"🔁 ad deleted and posted again {lst.reposts}×, first seen {short_date(lst.first_posted)}")
    if res.motivated_text:
        extra.append("🏃 seller sounds motivated")
    lines.extend(extra)

    for risk in res.risks:
        lines.append(f"⚠️ {e(RISK_LABELS[risk])}")
    if lst.subtype in TAGGED_HOUSE_SUBTYPES:
        lines.append("⚠️ listed as chalupa — check it's livable year-round")
    if lst.parse_confidence == "low":
        lines.append("❓ size/layout not clearly stated — check the listing")

    if lst.locality:
        # Bazoš píše u inzerátu často "Šumperk", i když PSČ patří jiné obci — ukaž, co platí
        if lst.town and normalize(lst.town) not in normalize(lst.locality):
            lines.append(f"📍 {e(lst.town)} (site says: {e(lst.locality)})")
        else:
            lines.append(f"📍 {e(lst.locality)}")
    src = link(lst.url, DISPLAY_NAMES.get(lst.source, lst.source))
    if lst.duplicate_sources:
        others = ", ".join(link(u, DISPLAY_NAMES.get(s, s)) for s, u in lst.duplicate_sources)
        src += f" · also on {others}"
    lines.append(f"🔗 {src}")
    return lines


def comparison_text(lst: Listing, res: ScoreResult) -> str:
    """'9 similar to-renovate in okres Šumperk, other towns scaled to Zábřeh prices'."""
    m = res.market
    what = {"needs_reno": " to-renovate", "renovated": " renovated"}.get(m.basis or "", "")
    land = " with similar land" if m.land_matched else ""
    scaled = f", other towns scaled to {e(lst.town)} prices" if m.adjusted else ""
    return f"{m.comps_n} similar{what}{land} in {scope_label(m.scope, lst.town)}{scaled}"


def code_tag(code: int | None) -> str:
    return f" · #{code}" if code else ""


def header_title(lst: Listing, res: ScoreResult) -> str:
    score = f"{res.score}/100" if res.score is not None else "?/100"
    return f"<b>{score}</b> · {e(describe_kind(lst))} · {e(lst.town)}{code_tag(lst.code)}"


def format_new(lst: Listing, res: ScoreResult) -> str:
    icon = "🔥" if res.hot else "🏠"
    return "\n".join([f"{icon} {header_title(lst, res)}", *_body(lst, res)])


def format_drop(lst: Listing, res: ScoreResult, old_price: int, *, other_site: bool = False) -> str:
    """`other_site` = stará cena je z jiného webu: stejná nemovitost je tady levnější."""
    icon = "🔥📉" if res.hot else "📉"
    diff = (lst.price or 0) - old_price
    pct = diff / old_price * 100 if old_price else 0
    site = e(DISPLAY_NAMES.get(lst.source, lst.source))
    if other_site:
        head = (f"{icon} <b>Cheaper on {site} {czk_short(diff)} ({pct:.0f} %)</b>: {czk(old_price)} on the site"
                f" you got it from → {czk(lst.price)} here")
    else:
        head = (f"{icon} <b>Price drop {czk_short(diff)} ({pct:.0f} %)</b>: {czk(old_price)} → {czk(lst.price)}"
                f" on {site}")
    return "\n".join([head, header_title(lst, res), *_body(lst, res)])


def format_gone(row: Mapping[str, Any], steps: list[tuple[int, str]], days: int | None,
                listed_before_start: bool, score: int | None, hot_score: int, *,
                code: int | None = None, favorite: bool = False) -> str:
    """🏁 inzerát, o kterém přišla zpráva (nebo oblíbený), zmizel z webu (nejspíš prodaný)."""
    kind = describe_kind(SimpleNamespace(kind=row["kind"], subtype=row["subtype"]))
    age = "" if days is None else f" after {days}{'+' if listed_before_start else ''} day{'s' if days != 1 else ''}"
    star = "⭐ Favourite " if favorite else ""
    lines = [f"🏁 <b>{star}Gone{age}</b> · {e(kind)} · {e(row['town'])}{code_tag(code)}"]
    price = f"Last price {czk(row['price'])}" if row["price"] else "Last price on request"
    if story := price_story(steps):
        price += f" ({story})"
    lines.append(price)
    if score is not None:
        lines.append(f"You got it as {score}/100{' 🔥' if score >= hot_score else ''}")
    lines.append("Most likely sold or withdrawn. — " + link(row["url"], DISPLAY_NAMES.get(row["source"], row["source"])))
    return "\n".join(lines)


def format_back_online(lst: Listing, res: ScoreResult, gone_at: str) -> str:
    """🔁 nemovitost, o které přišlo 🏁 (zmizela), je zase v nabídce — prodej nejspíš nevyšel."""
    head = f"🔁 <b>Back online</b> (it disappeared on {short_date(gone_at)}, so the sale may have fallen through)"
    return "\n".join([head, header_title(lst, res), *_body(lst, res)])


def format_favorite_change(lst: Listing, old_price: int, steps: list[tuple[int, str]]) -> str:
    """⭐ oblíbená nemovitost změnila cenu (i o méně než PRICE_DROP_ALERT_PCT)."""
    pct = ((lst.price or 0) / old_price - 1) * 100 if old_price else 0
    lines = [f"⭐ <b>Favourite{code_tag(lst.code)}: {czk(old_price)} → {czk(lst.price)} ({pct:+.0f} %)</b>".replace("-", "−"),
             f"{e(describe_kind(lst))} · {e(lst.town)}"]
    if story := price_story(steps):
        lines.append(f"📉 {story}" if steps[-1][0] < steps[0][0] else f"💲 {story}")
    lines.append("🔗 " + link(lst.url, DISPLAY_NAMES.get(lst.source, lst.source)))
    return "\n".join(lines)


def format_summary_line(lst: Listing, res: ScoreResult) -> str:
    icon = "🔥" if res.hot else "•"
    bits = [f"{res.score if res.score is not None else '?'}", e(describe_kind(lst)), e(lst.town),
            czk(lst.price) if lst.price else "price on request"]
    if lst.area_m2:
        bits.append(f"{lst.area_m2:g} m²")
    if res.estimate:
        bits.append(f"flip {czk_short(res.estimate.margin)}")
    return f"{icon} {' · '.join(bits)}{code_tag(lst.code)} — {link(lst.url, 'open')}"


def format_price_shown(lst: Listing, res: ScoreResult) -> str:
    """💰 zpráva o nemovitosti šla bez ceny ("na dotaz", nebo ji Realingo ještě skrýval) a cena je teď známá."""
    icon = "🔥💰" if res.hot else "💰"
    head = f"{icon} <b>Price now shown: {czk(lst.price)}</b> (you got this one without a price)"
    return "\n".join([head, header_title(lst, res), *_body(lst, res)])


def format_catch_up(items: list[tuple[Listing, ScoreResult]], hidden: int, top_n: int) -> str:
    """🔄 jednorázové shrnutí po aktualizaci: inzeráty, které teď splňují podmínky a ještě nepřišly.
    `hidden` = kolik z nich bylo dřív omylem schovaných jako kopie jiné nemovitosti."""
    ranked = sorted(items, key=lambda x: (x[1].hot, x[1].score or 0), reverse=True)[:top_n]
    lines = [f"🔄 <b>After the update: {len(items)} listing{'s' if len(items) != 1 else ''} you weren't sent before</b>"]
    if hidden:
        lines.append(f"{hidden} were hidden by mistake as copies of another listing: same size and similar price, "
                     "but a different description and street, so really a different place.")
    if len(items) > hidden:
        lines.append(f"{len(items) - hidden} now qualify because prices are compared more fairly (with places in "
                     "the same condition, without new builds).")
    lines.append("From now on they're tracked like any other.")
    lines.append(f"\n<b>Top {len(ranked)}:</b>")
    lines += [format_summary_line(lst, res) for lst, res in ranked]
    if len(items) > len(ranked):
        lines.append("\n/best and /latest show the rest.")
    return "\n".join(lines)


def format_outage(name: str, days: int, new: list[tuple[Listing, ScoreResult]],
                  drops: list[tuple[Listing, ScoreResult, int]], top_n: int) -> str:
    """🔄 zdroj po výpadku zase běží: jedno shrnutí místo desítek zpráv o tom, co přibylo a zlevnilo."""
    lines = [f"🔄 <b>{e(name)} is back after {days} days without data</b>"]
    if not new and not drops:
        lines.append("Nothing new for you in that time.")
        return "\n".join(lines)
    lines.append(f"In that time: {len(new)} new listing{'s' if len(new) != 1 else ''} and "
                 f"{len(drops)} price drop{'s' if len(drops) != 1 else ''} on ones you were sent.")
    if new:
        ranked = sorted(new, key=lambda x: (x[1].hot, x[1].score or 0), reverse=True)[:top_n]
        lines.append(f"\n<b>Top {len(ranked)} new:</b>")
        lines += [format_summary_line(lst, res) for lst, res in ranked]
    if drops:
        biggest = sorted(drops, key=lambda x: x[0].price / x[2])[:top_n]
        lines.append(f"\n<b>Biggest price drop{'s' if len(biggest) != 1 else ''}:</b>")
        lines += [f"📉 {(lst.price / old - 1) * 100:.0f} % ".replace("-", "−")
                  + format_summary_line(lst, res).partition(" ")[2] for lst, res, old in biggest]
    lines.append("\n/best, /latest and /drops show the rest. From now on you get each one as usual.")
    return "\n".join(lines)


def format_no_kind(name: str, kind: str) -> str:
    """⚠️ zdroj běží, ale jeden typ nemovitostí z něj vůbec nechodí."""
    missing, other = ("flats", "houses") if kind == "byt" else ("houses", "flats")
    return (f"⚠️ <b>{e(name)} shows no {missing}</b>\nIt has sent {other} but not a single {missing[:-1]} for two "
            f"days. The address of its {missing} page has probably changed, so the program needs a fix. "
            "Everything else keeps working.")


def format_gone_digest(rows: list[tuple[Mapping[str, Any], int | None, bool, int | None]], top_n: int) -> str:
    """🏁 víc zmizelých naráz = jedna zpráva. rows: (řádek, dní online, "aspoň"?, číslo)."""
    lines = [f"🏁 <b>{len(rows)} listings you were sent are gone</b> (most likely sold or withdrawn)", ""]
    for row, days, at_least, code in rows[:top_n]:
        bits = [e(describe_kind(SimpleNamespace(kind=row["kind"], subtype=row["subtype"]))), e(row["town"]),
                czk(row["price"]) if row["price"] else "price on request"]
        if days is not None:
            bits.append(f"{days}{'+' if at_least else ''} days online")
        lines.append(f"• {' · '.join(bits)}{code_tag(code)} — "
                     + link(row["url"], DISPLAY_NAMES.get(row["source"], row["source"])))
    if len(rows) > top_n:
        lines.append(f"…and {len(rows) - top_n} more")
    return "\n".join(lines)


class Notifier:
    def __init__(self, token: str, chat_id: str, *, dry_run: bool = False, timeout: float = 15.0) -> None:
        self.token = token
        self.chat_id = chat_id
        self.dry_run = dry_run
        self.timeout = timeout

    def send(self, text: str, *, similar_key: tuple[str, str] | None = None) -> bool:
        """`similar_key` = (source, external_id): pod zprávu přidá tlačítka 🔎 Similar nearby a ⭐ Save."""
        parts = split_message(text)
        for part in parts[:-1]:
            if not self._send_one(part):
                return False
        return self._send_one(parts[-1], similar_key=similar_key) if parts else False

    def _send_one(self, text: str, *, similar_key: tuple[str, str] | None = None) -> bool:
        if self.dry_run:
            log.info("[dry_run] Telegram:\n%s", text)
            return True
        data = {"chat_id": self.chat_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": "true"}
        if similar_key:
            ref = f"{similar_key[0]}:{similar_key[1]}"
            data["reply_markup"] = json.dumps({"inline_keyboard": [[   # limit Telegramu 64 B na callback
                {"text": "🔎 Similar nearby", "callback_data": f"{SIMILAR_PREFIX}{ref}"[:64]},
                {"text": "⭐ Save", "callback_data": f"{FAV_PREFIX}{ref}"[:64]},
            ]]})
        for attempt in range(2):
            try:
                resp = httpx.post(API_URL.format(token=self.token), data=data, timeout=self.timeout)
                if resp.status_code == 429 and attempt == 0:   # flood limit -> počkej, co Telegram řekne
                    retry_after = (resp.json().get("parameters") or {}).get("retry_after", 5)
                    time.sleep(min(int(retry_after), 60))
                    continue
                resp.raise_for_status()
                time.sleep(1.0)   # max ~1 zpráva/s do jednoho chatu
                return True
            except Exception as exc:  # noqa: BLE001 – Telegram nesmí shodit běh
                log.error("Telegram selhal: %s", exc)
                return False
        return False

    def call(self, method: str, http_timeout: float | None = None, **params: object) -> dict | None:
        """Obecné volání Bot API (getUpdates, answerCallbackQuery). None = chyba."""
        try:
            resp = httpx.post(METHOD_URL.format(token=self.token, method=method), data=params,
                              timeout=http_timeout or self.timeout)
            resp.raise_for_status()
            return resp.json()
        except Exception as exc:  # noqa: BLE001
            log.warning("Telegram %s selhal: %s", method, exc)
            return None

    def send_document(self, filename: str, content: bytes, caption: str = "") -> bool:
        """Pošle soubor do chatu (sendDocument, max 50 MB). False = chyba (zalogovaná)."""
        if self.dry_run:
            log.info("[dry_run] Telegram soubor %s (%d B): %s", filename, len(content), caption)
            return True
        try:
            resp = httpx.post(METHOD_URL.format(token=self.token, method="sendDocument"),
                              data={"chat_id": self.chat_id, "caption": caption},
                              files={"document": (filename, content)}, timeout=120)
            resp.raise_for_status()
            return True
        except Exception as exc:  # noqa: BLE001
            log.error("Telegram sendDocument %s selhal: %s", filename, exc)
            return False

    def send_crash_warning(self, source: str, failures: int, error: str) -> bool:
        """Web odpověděl, ale inzeráty se nepodařilo zpracovat nebo uložit -> chyba programu."""
        return self.send(
            f"⚠️ <b>{e(DISPLAY_NAMES.get(source, source))}: nothing saved, {failures} runs in a row.</b>\n"
            f"The site answers, but the scraper fails on its listings, so you get nothing new from it.\n"
            f"Error: {e(error[:500])}\n"
            "This is a bug in the scraper, not something you set wrong. Send this message to Claude."
        )

    def send_failure_warning(self, source: str, failures: int, error: str) -> bool:
        return self.send(
            f"⚠️ <b>{e(DISPLAY_NAMES.get(source, source))} failed {failures}× in a row.</b>\n"
            f"Last error: {e(error[:500])}\n"
            "Other sources keep running. If it keeps failing, the site may have changed — "
            "run <code>python main.py check</code>."
        )
