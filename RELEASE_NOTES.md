# PoE2 Exchange Arbitrage Scanner

A Windows desktop app that pulls Path of Exile 2 currency exchange prices from poe.ninja, finds profitable trade loops, and reads your Currency Stash Tab from a pasted screenshot. It only looks at screenshots you give it. It never reads game memory or automates anything.

## What's new in 1.3

- **Every currency-type item on poe.ninja**, not just orbs. Refresh Market Data now loads all of poe.ninja's PoE 2 exchange categories: Currency, Fragments, Runes, Essences, Soul Cores, Idols, Omens (Ritual), Abyss (bones), Expedition, Delirium, Breach, Uncut Gems, Lineage Support Gems, Verisium and Forgemarks. That's about 650 items in a live league, up from about 50. No gear is included.
- Imports from the trade site now recognise omens, bones, runes and Greater/Perfect orbs, and they're valued in the Currency Overview and your total capital.
- Pair data is fetched for the 30 most-traded items (up from 16), so the arbitrage search covers more of the market. A refresh now takes about 30 seconds.

## What's new in 1.2

- **Import your Currency Stash Tab from the trade site.** A small Chrome/Edge extension (in the `browser-extension` folder) reads your **public** stash tabs from the official trade site, in your own logged-in browser. Then click **Import from Trade Site** in the app. GGG's API still has no PoE 2 stash access, so this follows the same approach as PoeStash. The app never sees your password or session cookie. It is unofficial, so GGG could change or block the trade site at any time. The screenshot scanner still works as a fallback.
- Setup steps are in the app (Stash Scanner → **Extension setup...**) and in the README.

## What's new in 1.1

- **Official GGG Currency Exchange data** is now the preferred price source. Every hop uses the worse side of the hour's observed price band, so loops already include the buy/sell spread.
- **New arbitrage dashboard** with 2-Way, 3-Way and Multi-hop tabs plus a **Currency Overview**. Each loop shows net ROI, net and gross profit, costs, minimum investment, liquidity, book depth, confidence, status, data age and source.
- **Personal stash**: each loop says whether you can afford it, how much more you'd need, or that liquidity is too thin. The simulator shows every step and what you'd hold afterwards.
- **Filters**: min ROI, min net profit, min liquidity, max data age, friction, currency, price source and status.
- **Auto-refresh hourly**, and a local database that stores prices, official price history, opportunities, your stash and sync history.
- **Connect Path of Exile 2 Account** (official OAuth sign-in). GGG's stash API is still PoE 1 only, and GGG isn't issuing new app client ids right now, so the screenshot scanner remains the way to import your Currency Stash Tab. See the README.

## Downloads

### Option 1: Windows app (`...-windows-exe.zip`), no Python needed
1. Download and unzip it anywhere.
2. Open the `PoE2ArbitrageScanner` folder and run `PoE2ArbitrageScanner.exe`.
3. The app isn't code-signed, so Windows may say **"Windows protected your PC"**. Click **More info**, then **Run anyway**.

If **Smart App Control** is turned on on your PC, Windows blocks unsigned apps completely. Use Option 2 instead.

### Option 2: Source version (`...-source.zip`), needs Python
1. Install Python 3.12 from https://www.python.org/downloads/ and tick "Add python.exe to PATH" (or run `winget install Python.Python.3.12`).
2. Unzip, then double-click `setup.bat` once.
3. Double-click `run.bat` to start the app.

This version works with Smart App Control on.

## Using the stash scanner
Open your Currency Stash Tab in game, take a screenshot, and paste it into the scanner. It downloads currency icons once and calibrates to your screen on its own. Slots it isn't sure about are highlighted orange for you to confirm. Reading stack numbers automatically is optional and needs [Tesseract OCR](https://github.com/UB-Mannheim/tesseract/wiki) installed. Without it you type the amounts.
