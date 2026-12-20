# PoE 2 Currency Exchange Arbitrage Scanner

A Windows desktop app (Python + CustomTkinter) that looks for **2-way and 3-way
arbitrage loops** in the Path of Exile 2 currency exchange, using GGG's
**official Currency Exchange data** plus community data from
[poe.ninja](https://poe.ninja/poe2/economy). It can also read the currency you
own from a **stash screenshot**, so loops can be sized to your actual capital.

Main features:

- **Every currency-type item:** all poe.ninja PoE 2 exchange categories (currency,
  fragments, runes, essences, soul cores, idols, omens, bones, expedition,
  delirium, breach, uncut/lineage gems, verisium, forgemarks). No gear.
- **Market data:** official GGG hourly exchange digests (lowest/highest ratio,
  volume and order-book stock per market) plus poe.ninja pair rates. Manual
  refresh (120 s cooldown) or *Auto-refresh hourly* when a new official hour is
  published. Falls back to cached data (or clearly-marked demo data) offline.
- **Arbitrage dashboard:** tabs for 2-Way, 3-Way and Multi-hop loops plus a
  Currency Overview. Graph search over all currency pairs; each loop shows
  net ROI, net and gross profit, costs, minimum investment, liquidity, book
  depth, confidence, data age, source and whether *you* can afford it.
- **Realistic pricing:** official data always uses the worse side of the
  observed bid/ask band; community data gets a spread haircut; optional
  friction and gold fees; whole-number rounding; stale or unrealistic quotes
  are rejected; one pair never mixes data sources.
- **Account connection:** official Path of Exile OAuth (PKCE) sign-in in your
  browser, tokens encrypted with Windows DPAPI. See the limits below.
- **Local database** (`data/app.db`, SQLite): accounts, encrypted tokens, stash
  tabs, holdings, prices, exchange rates, official price history, detected
  opportunities and sync history.
- **Capital** in Exalted, Chaos or Divine Orbs.
- **Loop sizing:**
  - *Clean whole-number loop:* the smallest whole-unit amounts that run the loop.
  - *Capital-capped loop:* the largest loop your capital can pay for.
  - *Custom calculator:* enter your own amounts.
- **Gold fee estimate** for the trades in a loop.
- **Stash scanner:** paste one screenshot of your Currency Stash Tab and it
  recognises every currency automatically (no manual labelling). It
  auto-calibrates to your screen, Tesseract OCR reads stack counts, and the
  results go into a table you can edit.
- **? help button** that opens an in-app explanation.

---

## Terms of Service compliance

The app is designed to stay inside the Path of Exile Terms of Use:

- It **does not read game memory** and doesn't inject into or modify the game client.
- It **does not sniff packets** or watch the game's network traffic.
- It **does not automate input.** No clicks, keypresses, macros or bots.
- It **does not send whispers** or trade messages for you.
- Its online data is **GGG's public Currency Exchange API** and **public
  aggregator data from poe.ninja**. It downloads market data only when you
  press Refresh (or once per new hour with Auto-refresh), follows GGG's
  User-Agent and rate-limit rules, and caches closed hours forever.
- Account sign-in (optional) uses GGG's official OAuth page. The app never
  sees your password.
  The official currency icons are downloaded once from poe.ninja's public image
  server (on the first stash scan or refresh) and cached locally.
- It only looks at **screenshots you give it**. It doesn't capture your screen.

You make every trade yourself, by hand, in Alva's Currency Exchange in game.

---

## Path of Exile 2 account and stash: what's possible today

Checked against GGG's [developer docs](https://www.pathofexile.com/developer/docs)
in December 2026:

| Feature | Official API status | What the app does |
|---|---|---|
| Sign in with your PoE account | OAuth 2.1 with PKCE for desktop ("public") clients, loopback redirect | **Connect Path of Exile 2 Account** button: browser sign-in, scopes `account:profile` + `account:leagues`, encrypted tokens, auto refresh, disconnect/reconnect, expiry handling |
| Client id for this app | GGG issues one per registered app; their page currently says *"We are currently unable to process new applications."* | Client id + redirect are settings in the account dialog; without one the app explains why it can't connect instead of faking it |
| Read the **PoE 2** Currency Stash Tab | `account:stashes` is documented as **PoE 1 only** | Opt-in switch for when GGG adds PoE 2 support (finds the `CurrencyStash` tab automatically, keeps the raw response). Until then, paste a screenshot: it is saved and diffed as your Currency Stash Tab |
| Currency prices | Official Currency Exchange API: public, hourly history | Used as the preferred source |

### Import your Currency Stash Tab from the trade site (recommended)

GGG told PoeStash in December 2026 that PoE 2 stash endpoints "aren't planned
on their API for now". Like PoeStash, this app works around that with a small
**browser extension** (`browser-extension/` folder, included in both downloads)
that reads your **public** stash tabs from the official trade site inside your
own logged-in browser. The app never sees your password or session cookie.

1. Chrome/Edge → `chrome://extensions` → turn on **Developer mode** →
   **Load unpacked** → pick the `browser-extension` folder.
2. In game, set your Currency Stash Tab to **Public**.
3. While logged in at pathofexile.com, click the extension, enter your account
   name (`Name#1234`) and league, and press **Read my public currency stash**.
4. In the app press **Import from Trade Site**.

This uses the trade site's undocumented API, so GGG could change or block it at
any time. The screenshot scanner still works as a fallback.

---

## Windows 11 setup (step by step)

### 1. Install Python 3.12

Pick one:

- Download it from <https://www.python.org/downloads/>. In the installer, tick
  **"Add python.exe to PATH"** and then click *Install Now*.
- Or open *Terminal* / *PowerShell* and run:

  ```
  winget install Python.Python.3.12
  ```

Python 3.10 or newer works. 3.12 is the recommended version.

### 2. Install Tesseract OCR (optional)

Tesseract reads the stack counts in stash screenshots. You can skip it: the app
still works, and you type the amounts into the table yourself.

- Download the Windows installer from the UB Mannheim builds:
  <https://github.com/UB-Mannheim/tesseract/wiki>
- Keep the default install folder, `C:\Program Files\Tesseract-OCR`. The app
  looks for `tesseract.exe` there.

### 3. Run `setup.bat`

Double-click `setup.bat` in the app folder. It:

1. finds Python (it tries `py -3` first, then `python`),
2. creates a private virtual environment in `.venv`,
3. upgrades pip and installs the packages in `requirements.txt`.

Wait until it says **Setup complete**, then press a key to close it. You only
need to do this once, or again after updating the app.

### 4. Run `run.bat`

Double-click `run.bat` whenever you want to start the app. It activates `.venv`
and runs `pythonw main.py`, so no console window stays open.

### First run: demo data

When the app starts it doesn't touch the network. It shows the last cached
snapshot for your league. If there is none, it shows built-in **DEMO data** that
contains deliberate mispricings, so you can see what results look like.
**Demo prices are not real.** Choose your league and press **Refresh Market
Data** to load live poe.ninja rates.

---

## Stash scanner (automatic)

All you need to do is paste **one screenshot of your open Currency Stash Tab**.
There is nothing to label or teach.

1. In game, open your **Currency Stash Tab** and take a full-screen screenshot
   (`Print Screen`, or `Win + Shift + S`).
2. In the app, press `Ctrl + V` (or click **Paste Screenshot (Ctrl+V)**), or
   click **Upload Screenshot** for a saved PNG. **Snip screen** lets you drag a
   box over the stash instead.
3. The first scan downloads the official currency icons once and
   **auto-calibrates**: it finds the stash panel and its slot grid, works out
   your resolution, UI scale and brightness/HDR, and saves a local screen
   profile. The badge then shows **Auto-Calibrated for Your Screen**, and later
   scans are instant.
4. **Check the table.** Amber values were filled by the scan; orange
   *Please confirm* values were ambiguous matches. Stack counts are read by OCR
   when Tesseract is installed; otherwise type them in.
5. **Correcting a value teaches the scanner.** If a slot was read as the wrong
   currency, set that currency to 0 and enter the amount on the right one. The
   scanner quietly updates its screen profile so it gets that slot right next
   time.

Local caches (safe to delete; they are rebuilt automatically):

- `data\icons\` holds the currency icons from poe.ninja's public CDN.
- `data\scanner_profile\` holds your screen calibration profile.

**Optional override:** if one icon is still misread, load a screenshot and
click **Fix a misread icon...**, drag a box around that icon and pick its
correct name. It is saved in `templates\` as `<currency-id>.png` (see
`templates\README.txt`) and is used alongside the automatic icons.

---

## Reading the results

- **How loops are found:** currencies are graph nodes and rates are directed
  edges. For a cycle with rates r1, r2, r3 the app computes R = r1 × r2 × r3;
  R > 1 is only a *theoretical* opportunity. A loop is listed only if, after
  spread, friction, gold fees and whole-number rounding, the plan still ends
  with more of the start currency.
- **Net ROI** is net profit divided by the starting investment.
- **Official data** gives each market's lowest and highest ratio for the hour.
  The app always uses the worse one for your direction, so a single pair's
  buy/sell spread is built in and a round trip on one official pair never
  looks profitable. **Community data** (poe.ninja averages) gets the
  *Spread % (community)* haircut on every trade.
- **Confidence** (High/Medium/Low) combines data source, age, volume and
  spread. **Status** says whether you can afford a loop now, how much of the
  start currency you'd need, or whether its liquidity is too thin.
- **Rates are published market history, not a live order book.** Before
  trading, always check the current order book in **Alva's Currency
  Exchange**. An opportunity may already be gone, or it may be smaller than
  shown.
- **Clean whole-number loop:** the currency exchange trades whole units, so
  this shows the smallest whole-number amounts that make the loop work.
- **Capital-capped loop:** the same loop, scaled to the most your capital
  (Exalted, Chaos or Divine) can pay for.
- **Custom calculator:** enter your own starting amount to see what each step
  should return.
- **Volume** is a rough guide to liquidity. Loops through thinly traded
  currencies are risky.

### Gold fee settings

The currency exchange charges a **gold** fee for each trade. The app estimates
the total gold cost of a loop from the fee settings. Adjust them to match what
you see in game. The figure is an estimate and is not included in the currency
ROI. Check that you have enough gold before you start a loop.

---

## Troubleshooting

| Problem | What to do |
|---|---|
| `DLL load failed ... The filename or extension is too long` during setup/start | The project folder path is too long for Windows. Move the folder somewhere short, such as `C:\PoE2Arb`, delete `.venv`, and run `setup.bat` again. |
| Loops with very high ROI (20 %+) on live data | poe.ninja pair rates are recent averages. In a fast-moving market (league start, a crash) different pairs are averaged over different trades, so big "gaps" are often stale. Treat them as leads and confirm every step in Alva's exchange. |
| "No currency data returned" / empty results | Check the **league name**. It must match the name poe.ninja uses (for example `Standard`, or the current challenge league). The list updates after a successful refresh. |
| Refresh button is disabled or says cooldown | Refreshes are limited to one every **120 s**, to be polite to poe.ninja. Wait for the timer. |
| HTTP **429** (rate limited) | poe.ninja asked the app to slow down. The app stops early and keeps the data it already has. Wait a few minutes before refreshing again. |
| "API unreachable" / still showing DEMO | Check your internet connection or firewall. The app falls back to cached or demo data when it can't connect. |
| OCR reads wrong numbers | Correct the numbers in the editable table. Use full-resolution PNG screenshots, not scaled or JPEG ones. Check that Tesseract is installed in `C:\Program Files\Tesseract-OCR`. |
| Icons are not detected | Make sure the whole Currency Stash Tab is visible in a full-resolution PNG screenshot. If you changed resolution or UI scale, just paste a new screenshot (it re-calibrates), or delete `data\scanner_profile\`. If icons failed to download, check your connection and scan again. For one stubborn icon, use **Fix a misread icon...**. |
| Window is blurry or wrongly sized on a high-DPI screen | Right-click `pythonw.exe` (in `.venv\Scripts`) → *Properties* → *Compatibility* → *Change high DPI settings* → tick *Override high DPI scaling* (Application). Or change Windows display scaling. |
| "Missing packages" message at start-up | Run `setup.bat` again, or run `pip install -r requirements.txt` inside `.venv`. |
| App closes with an error | Look in `data\app.log` for the full error message. |

---

## Project structure

```
poe2_arbitrage/
├── main.py              Entry point: dependency check, logging, starts the UI
├── ui.py                CustomTkinter interface (tabs, tables, help modal)
├── api_fetcher.py       poe.ninja fetching, cooldown, cache, demo data
├── official_market.py   GGG's official Currency Exchange API (hourly digests)
├── arbitrage_engine.py  Graph loop detection, bid/ask, liquidity, sizing, fees, confidence
├── poe_account.py       Official Path of Exile OAuth (PKCE) + stash API client
├── secure_store.py      Windows DPAPI encryption for tokens
├── database.py          Local SQLite database (data/app.db)
├── sync_service.py      Market/stash sync, change detection, sync history
├── trade_import.py      Reads the browser extension's stash export
├── browser-extension/   Chrome/Edge extension: reads your public stash tabs on the trade site
├── stash_scanner.py     Automatic icon recognition, screen calibration + Tesseract OCR
├── templates/           Optional "Fix a misread icon" overrides (<currency-id>.png)
├── data/                Cache, settings, app.db and app.log (created automatically)
│   ├── icons/           Currency icons cached from poe.ninja's CDN
│   └── scanner_profile/ Your saved screen calibration profile
├── tests/               Unit tests
├── requirements.txt     Python dependencies
├── setup.bat            One-time setup (creates .venv, installs packages)
└── run.bat              Starts the app
```

---

## Optional: build a standalone .exe

From the app folder, in a terminal with `.venv` activated:

```
pip install pyinstaller
pyinstaller --noconfirm --windowed --name PoE2ArbitrageScanner --collect-all customtkinter main.py
```

The program is created in `dist\PoE2ArbitrageScanner\`. Copy the `templates`
folder next to the `.exe` if you saved any overrides. The app saves its data in the folder that holds the
`.exe`. Tesseract OCR still has to be installed separately.

---

*This is a fan-made tool. It is not affiliated with or endorsed by Grinding
Gear Games or poe.ninja.*
