# PoE 2 Currency Exchange Arbitrage Scanner

A Windows desktop app (Python + CustomTkinter) that looks for **2-way and 3-way
arbitrage loops** in the Path of Exile 2 currency exchange, using public market
data from [poe.ninja](https://poe.ninja/poe2/economy). It can also read the
currency you own from a **stash screenshot**, so loops can be sized to your
actual capital.

Main features:

- **Market scan:** you refresh manually (120 s cooldown between refreshes).
  When the API can't be reached it falls back to cached or built-in demo data.
- **Arbitrage finder:** finds 2-way and 3-way loops and ranks them by ROI. Each
  trade's ROI includes a spread haircut that you can adjust.
- **Capital** in Exalted, Chaos or Divine Orbs.
- **Loop sizing:**
  - *Clean whole-number loop:* the smallest whole-unit amounts that run the loop.
  - *Capital-capped loop:* the largest loop your capital can pay for.
  - *Custom calculator:* enter your own amounts.
- **Gold fee estimate** for the trades in a loop.
- **Stash scanner:** you teach it currency icons (OpenCV template matching).
  Tesseract OCR reads stack counts, and the results go into a table you can edit.
- **? help button** that opens an in-app explanation.

---

## Terms of Service compliance

The app is designed to stay inside the Path of Exile Terms of Use:

- It **does not read game memory** and doesn't inject into or modify the game client.
- It **does not sniff packets** or watch the game's network traffic.
- It **does not automate input.** No clicks, keypresses, macros or bots.
- It **does not send whispers** or trade messages for you.
- Its only online data is **public aggregator data from poe.ninja**. It downloads
  that data only when you press Refresh, and the cooldown limits how often.
- It only looks at **screenshots you give it**. It doesn't capture your screen.

You make every trade yourself, by hand, in Alva's Currency Exchange in game.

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

## Teaching icon templates (stash scanner)

The scanner doesn't come with icons. You teach it from your own screenshots, so
the icons match your resolution and UI scale.

1. In game, open the stash tab that holds your currency and take a screenshot
   (for example `Win + Shift + S`, or the Print Screen key, then save it as PNG).
2. In the app's stash scanner, load the screenshot.
3. Click **Teach Icons**, select one currency icon, and choose which currency it
   is. The app saves it in `templates\` as `<currency-id>.png`.
4. Repeat for each currency you hold. You can teach more than one picture for
   the same currency (saved as `<id>__2.png` and so on). This helps when
   screenshots differ.
5. Scan the screenshot. The table lists each currency it finds and its stack
   count (read by OCR when Tesseract is installed). **Check and correct the
   table.** You can always edit the amounts by hand.

See `templates\README.txt` for the naming rules.

---

## Reading the results

- **ROI** is the profit of the whole loop after the **per-trade spread
  haircut** setting is applied to every trade. Raise the haircut to be more
  conservative.
- **Rates are recent averages from poe.ninja, not live bids or asks.** Before
  trading, always check the current order book in **Alva's Currency
  Exchange**. An opportunity may already be gone, or it may be smaller than
  shown.
- **2-way vs 3-way loops:** a 2-way loop (A → B → A) needs separate buy and
  sell prices for the same pair. poe.ninja publishes one average rate per pair,
  so live results are mostly **3-way / N-way** loops (for example
  Chaos → Exalted → Divine → Chaos). Demo data includes a 2-way example.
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
| Icons are not detected | Teach the icons again from a screenshot taken at your current resolution and UI scale, or add an extra template (`<id>__2.png`). |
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
├── arbitrage_engine.py  Loop detection, ROI, whole-number/capital sizing, fees
├── stash_scanner.py     OpenCV template matching + Tesseract OCR
├── templates/           Your taught icon templates (<currency-id>.png)
├── data/                Cache, settings and app.log (created automatically)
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
folder next to the `.exe`. The app saves its data in the folder that holds the
`.exe`. Tesseract OCR still has to be installed separately.

---

*This is a fan-made tool. It is not affiliated with or endorsed by Grinding
Gear Games or poe.ninja.*
