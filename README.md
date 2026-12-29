# Flip finder: Olomoucký kraj

Watches **flats and houses for sale** in the bigger towns of Olomoucký kraj, scores each one on how good a
**flip** it looks (buy → renovate → sell), and sends them to **Telegram**.
Personal, non-commercial use.

**Towns:** about 40 towns of roughly 2,000+ people in all five okresy (Olomouc, Prostějov,
Přerov, Šumperk, Jeseník); small villages are left out. The list, with approximate
populations, is in `flip/towns.py` — add or remove a town there.
On Bazoš and Realingo the town is picked by the **exact postal code (PSČ)**, not by the town
name: a village ad that says "Olomouc" but has a village PSČ (Šumvald 783 85) is left out.
Change the list with `BAZOS_PSC` in `.env` (see `.env.example`).

**Sites:** Sreality · Realingo · Bazoš · reality-sumperk.cz

## What you get on Telegram

- **🏠 Every new listing** in your towns up to the budget (default 5 M Kč), with its score.
- **💸 Pricier places too**, when their price per m² is at least 20 % below the town's typical
  price (`OVER_BUDGET_DISCOUNT_PCT`; 0 = stick to the budget).
- **🔥** for strong ones: score ≥ 65, or an estimated flip margin ≥ 20 %. Never when the app's own
  flip estimate is a loss.
- **📉 Price drop** when a listing you've already seen gets ≥ 3 % cheaper, including when the
  same property shows up cheaper on another site.
- **🔁 Ads deleted and posted again** (sellers do this to look new, often with a lower price) are
  recognised by their text, size, layout and street. You don't get them again as new: the price story
  continues, a lower price comes as 📉, and the message says how many times the ad was re-posted and
  since when. In November and December 2026 about 480 of 1,477 messages were such repeats.
- **🔁 Back online** when a listing you were told is gone returns: the sale probably fell through.
- **First run:** instead of 50+ messages you get one summary with the top 10 (🔥 ones also in full).
- **Realingo hides the price of a new listing for about 2 days.** Its listings without a price wait
  up to 3 days for it, so you get them once, with the price. A listing you did get without a price
  gets one short **💰 Price now shown** line when the price appears.
- **⚠️ Suspiciously low price** (under a quarter of what similar listings cost per m²: usually a share,
  an auction, a euro price or a typo): sent with a warning, but no flip estimate and never 🔥.
  Made-up prices like 1 234 567 or 13 987 654 Kč and prices in euro count as "price on request".
- **⚠️ A warning** if a site fails 3 runs in a row (sent once, not every run). A run that reads the
  site but can't save its listings counts as failed too, and so does a site that saves nothing for a
  day. `/status` shows how many listings each site gave in the last 24 hours. You also get one warning
  when a site sends flats but no houses at all for 2 days (or the other way round).
- **🔄 One summary after a break:** when a site comes back after 2+ days without data (an error, or
  the NAS was off), you get one message with the best new listings and biggest price drops instead of
  one for each. When more than 8 listings you were sent disappear at once, that's one message too.
- **🔎 Similar nearby button** under each listing: tap it and the bot replies with comparable
  listings in the same town (same type, similar size), their price per m² and how this one compares.
  Works while the app is running (`python main.py`), only in your own chat.
- **📊 Weekly town prices:** once a week, a table of the typical asking price per m² in each town
  (flats and houses, renovated vs. to renovate) with the change since last week. Each week is also
  added to `data/town_prices.csv`, which opens in Excel. Change with `TOWN_REPORT_DAYS`.

The same property listed on several sites is sent **once**, with "also on …" links. Similar size
and price alone are not enough: when both ads have a description, the texts must not be completely
different unless they name the same street (in December 2026, 249 different flats had been merged
this way and never sent), and when the two addresses name different streets the text has to be the same.
What one site leaves out (condition, size) is filled in from the copy on another site. When the site of the first ad drops it but the copy is still online
elsewhere, the copy takes over under the same `#number`.

Example:
```
🔥 91/100 · Flat 3+1 · Šumperk
72 m²
1 290 000 Kč · 17 917 Kč/m² (-46 % vs median, 11 similar in Šumperk)
🔨 Před rekonstrukcí, energy G
💰 Flip estimate: sells ~4.18M after reno · reno ~1.8M · costs ~154k → ✅ +597k (+18 %)
   from 6 renovated listings in okres Šumperk; asking prices, not sale prices
📉 9 % cheaper than when first seen
📍 Šumperk, Temenická
🔗 Sreality · also on Bazoš
```

## How the score works (0–100)

| Signal | Weight | Meaning |
|---|---|---|
| Condition | 30 % | Needs renovation? Uses the site's structured condition first, then the text ("k rekonstrukci", "původní stav", umakart…); energy class F/G adds a bit |
| Flip margin | 30 % | `price after renovation × 0.92 − price − renovation − 5 % costs`. Full points at 25 % margin |
| Price vs market | 25 % | Price per m² vs the median of similar listings (same type, similar size, and the same condition when there are enough: to-renovate vs. to-renovate). Full points at 40 % below median |
| Motivated seller | 15 % | Price drops, months on the market, "dědictví / rychlé jednání" in the text |

- **Price after renovation** = median price per m² of similar listings that are already renovated × size.
- **Renovation cost:** 25,000 Kč/m² for flats and 30,000 Kč/m² for houses (`RENO_COST_*`).
- **Comparison area:** the listing's **own town** first (Olomouc and a village have very different
  prices). If there are fewer than 5 similar listings there, it widens to the watched towns of the
  same okres, then to the whole kraj. Sreality stores the whole kraj for exactly this reason.
  Listings from other towns are **scaled to this town's price level** (per m², Olomouc flats cost
  about 2.5× Moravský Beroun ones, houses about 3.5×), so a small town no longer looks like a bargain
  next to city prices.
- **Left out of every comparison:** new builds and developer projects (other prices: VAT, finish),
  and prices far from their town's level (typos). A project selling 10 apartments counts as one listing.
- **`python main.py towns`** prints each town's typical price per m² (flats and houses), plus
  renovated vs. to-renovate where there are enough listings — a quick view of where flips can work.
- **Missing data is never guessed.** That signal is skipped and its weight goes to the others.
- **Serious risks halve the score and never get 🔥:** only a share of the property (podíl), an
  auction, or an attic space. They are still shown in the message, together with co-op flats,
  sitting tenants and easements. A house that has an attic, or a flat with a share of the shared
  garden or land, is not a risk.
- **"Wanted to buy" ads** ("Koupím dům…") are left out.
- **Excluded entirely:** small cabins (chata), new builds and projects (`SKIP_NEW_BUILDS=false`
  sends them again), plots.
- **Chalupy** are included but tagged, so you check they're livable year-round.

⚠️ All prices are **asking prices**; sites don't publish what properties actually sold for.
For houses, price per m² ignores the land. Treat the numbers as a pointer to what's worth a
look, not as a valuation.

## Run it

```bash
cp .env.example .env              # fill in TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID
pip install -r requirements.txt

python main.py check              # test every site live: how many listings, which towns
python main.py test-telegram      # test the bot can reach your chat
python main.py once               # one pass over all sites
python main.py                    # keep running (each site on its own interval)
python main.py top                # best current listings from the database
python main.py towns              # typical price per m² in each town
python main.py report             # send the weekly town-price table to Telegram now
python main.py drops 14           # biggest price cuts in the last 14 days
python main.py stale 60           # listings online 60+ days, most cut first
python main.py best 10            # best listings still online, re-scored today
python main.py find 1234          # listing #1234 with renovated and similar ones nearby
```

### Synology NAS (Container Manager)

GitHub builds a ready-made image after every change to `main`
(`.github/workflows/docker.yml` → `ghcr.io/kuvycz/scraper:latest`, ARM and x86).
The NAS only downloads it, so there is no ZIP upload and no local Build.

1. In File Station create `docker/flip-scraper` with an empty `data/` folder inside, and put
   `docker-compose.yml`, `update-on-nas.sh` and `.env` (from `.env.example`, with the
   Telegram token and chat id filled in) into it.
2. Container Manager → **Project → Create** → point it at the folder → it pulls the image and starts.
   It runs permanently and survives NAS restarts.
3. Control Panel → **Task Scheduler** → Create → Scheduled Task → User-defined script,
   user `root`, daily, script `sh /volume1/docker/flip-scraper/update-on-nas.sh`.
   It downloads a new version when there is one and restarts the scraper with it
   (your data stays). To update right away: select the task → **Run**.
   After each update the bot says "✅ Scraper is now running version …".

The GitHub package has to be **public** once, so the NAS can download it without a password:
GitHub → your profile → Packages → `scraper` → Package settings → Change visibility → Public.

### Getting the data: Telegram commands

Write these to the bot (it only answers your own `TELEGRAM_CHAT_ID`):

| Command | What you get back |
|---|---|
| `/data` | `listings_<date>.csv` (all listings in your towns with first price, cuts, days online and whether they're gone; opens in Excel), `town_prices.csv` (weekly prices per town) and `flip_<date>.db` (the full database, e.g. to attach for Claude) |
| `/status` | how many listings are stored, price cuts and gone listings in the last 7 days, when each site last ran, which version is running |
| `/latest` | the newest listings re-scored against today's prices (`/latest 15`) |
| `/drops` | the biggest price cuts in your towns in the last 7 days, also ones too small for a 📉 message or over budget (`/drops 14`) |
| `/stale` | listings online 60+ days, most cut first: sellers most likely to take a lower offer (`/stale 30`) |
| `/best` | the best listings still online, re-scored against today's prices (`/best 15`) |
| `/find 1234` | listing #1234 re-scored, renovated listings of similar size nearby (what it could sell for after renovation) and similar ones. Sending just `1234` works too |
| `/fav 1234 note` | save to favourites (or tap ⭐ Save under any listing). Favourites report **every** price change and when they disappear |
| `/favs`, `/unfav 1234` | list favourites with their current price / remove one |

| `/help` | the list of commands |

Every listing has a short number (`#1234`) in messages, `/drops`, `/stale`, `/best` and the Excel file.

### What the history is used for

- **Gone listings.** Sreality, Realingo and reality-sumperk.cz see (nearly) every listing on each
  run. A listing missing for 2+ days is marked *gone*: most likely sold or withdrawn. Realingo stops
  after `REALINGO_MAX_PAGES` pages per okres, cheapest first, so there only listings below the
  last price it read are judged. Bazoš can't tell this, it only reads the newest pages.
- **Price story** in every message: `3.79M → 3.55M → 3.45M in 18 days (2 cuts, −9 %)`.
  Listings that were already online when watching started say "online 28+ days".
- **🏁 Gone note**: when a listing you were sent (or a favourite) disappears and isn't on another
  site either, one line: how long it was online and its last price.
- **Fairer comparisons**: listings that went offline within 60 days (most likely sold) count 1.5×,
  listings sitting 120+ days count 0.5×. Houses are compared with houses on similar land first.
- **Measured haggling**: once 30+ listings watched from the start have gone, the profit estimate uses
  how much their asking price really fell (per okres, else kraj) plus 5 % haggling, instead of the
  fixed `SALE_FACTOR`.
- **Fresh details**: listings in your towns that are still online get their description re-read
  every 2 weeks (30 per run, ones never read first), so a new "sleva" or condition shows up.
- **Cheaper on another site**: the same flat on another site counts as a duplicate even with up to
  15 % price difference when both name the same street; if it's cheaper there, you get a message.
- **Weekly table**: price change vs ~3 months ago (or ~4 weeks, or last week while there is
  no older table yet), shown only for towns with 10+ listings (fewer swing ±30 % by chance),
  plus a *market speed* table per town: new, gone, price cuts and the
  typical number of days a listing stays online. Once there's enough data, a *score check* says
  whether the 🔥 listings really went faster than the rest.

The bot answers between site checks, so during a long run (the first Sreality pass) a reply
can take a few minutes.

The first Sreality run fetches details for the whole okres (~10 min). After that it only
fetches new listings and is quick.

## After deploying: please run `check`

House categories on Realingo and Bazoš could **not be verified live**
when this was written (flats were verified earlier). `python main.py check` shows, per site, how
many flats and houses it found and in which towns. If one says *"no houses at all"*, fix the
path in `flip/sources/selectors/*.json`; no code change is needed. Realingo also logs any
category codes it doesn't recognise.

## Code map

| Path | What |
|---|---|
| `main.py` | entry point and commands |
| `flip/towns.py` | the watched towns, their PSČ and parts, address matching |
| `flip/sources/*.py` | one module per site + `selectors/*.json` |
| `flip/pipeline.py` | one run: fetch → store → dedupe → score → notify |
| `flip/market.py` | comparable listings, median, price after renovation |
| `flip/scoring.py` | flip score and margin estimate |
| `flip/dedup.py` | is it the same property? (size, price, layout, street, description text) |
| `flip/sanity.py` | throws out obvious data errors: rentals, made-up and euro prices, plot as house size |
| `flip/text.py` | reading condition, risks and house type from listing text |
| `flip/store.py` | SQLite: listings, price history, what was sent, source health |
| `flip/notifier.py` | Telegram messages |
| `flip/export.py` | `/data`, `/status`, `/help` commands and the "updated" message |
| `flip/insights.py` | `/drops` and `/stale` from the price history |
| `flip/lookup.py` | `/find`, `/best`, favourites (`/fav`, `/favs`, `/unfav`, ⭐ Save) |
| `flip/report.py` | weekly town-price table and market speed |
| `tests/` | `python -m unittest discover -s tests -t .` (no extra dependencies) |
| `legacy/` | the old Olomoucký-kraj monitor, archived and not used |
