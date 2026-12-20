"""
api_fetcher.py - Passive, user-initiated market data fetching for Path of Exile 2.

ToS / safety notes
------------------
* Only PUBLIC third-party aggregator endpoints are queried (poe.ninja's PoE 2
  currency-exchange data). Nothing here touches the game client, its memory,
  its files or its network traffic.
* Requests only happen when the user presses "Refresh Market Data".  A
  cooldown (default 120 s) blocks repeated refreshes, and individual requests
  inside one refresh are paced (default 0.6 s apart) and capped in number.
* If the network is unavailable, a cached snapshot or built-in mock data is
  used so the app always works out of the box.

Data model
----------
poe.ninja exposes, per league:
  /poe2/api/data/index-state                                -> league list
  /poe2/api/economy/exchange/current/overview?league=&type= -> index price of
        every currency (in Divine Orbs) + traded volume
  /poe2/api/economy/exchange/current/details?league=&type=&id=
        -> the *direct trading pairs* of one currency, e.g. Chaos<->Exalted,
           with their own observed rate and volume.

Index prices are internally consistent, so they can never show an arbitrage on
their own.  The direct pair rates, however, are observed separately for each
market pair, and when e.g. Chaos->Exalted trades at a different rate than
Chaos->Divine->Exalted implies, a triangular opportunity shows up.
"""
from __future__ import annotations

import json
import os
import random
import re
import threading
import time
from dataclasses import asdict, dataclass, field
from typing import Callable, Optional

import requests

NINJA_BASE = "https://poe.ninja/poe2/api"
USER_AGENT = "PoE2-Exchange-Arbitrage-Scanner/1.0 (desktop tool; manual refresh only)"
CORE_IDS = ("divine", "exalted", "chaos")
# Every poe.ninja PoE 2 exchange category (currency-style items only, no gear).
EXCHANGE_TYPES = (
    "Currency", "Fragments", "Runes", "Essences", "SoulCores", "Idols", "Ritual", "Abyss",
    "Expedition", "Delirium", "Breach", "UncutGems", "LineageSupportGems", "Verisium", "Forgemarks",
)
FALLBACK_LEAGUES = [
    "Conquerors of Wraeclast",
    "HC Conquerors of Wraeclast",
    "Standard",
    "Hardcore",
]

ProgressFn = Optional[Callable[[str], None]]

# Currency icons are only ever fetched from poe.ninja's public asset CDN.
ICON_URL_PREFIX = "https://assets.poe.ninja/"
ICON_REQUEST_GAP_S = 0.15
_UNSAFE_FILENAME = re.compile(r'[\\/:*?"<>|\s]+')


def icon_filename(cid: str, url: str = "") -> str:
    """Local file name for a currency icon: <safe-id>.<ext from URL> (default .webp)."""
    ext = os.path.splitext(url.split("?", 1)[0])[1].lower()
    if ext not in (".webp", ".png", ".jpg", ".jpeg"):
        ext = ".webp"
    return (_UNSAFE_FILENAME.sub("_", cid).strip("._") or "item") + ext


def cur_name(snap: "MarketSnapshot", cid: str) -> str:
    return snap.name(cid)


# --------------------------------------------------------------------------- #
# Data classes
# --------------------------------------------------------------------------- #
@dataclass
class Currency:
    id: str
    name: str
    value: float            # value in the reference unit (Divine Orbs)
    volume: float = 0.0     # traded volume, expressed in reference-unit value
    category: str = "Currency"
    image: str = ""         # icon URL on poe.ninja's asset CDN (used by the stash scanner)


@dataclass
class PairRate:
    base: str               # currency you GIVE
    quote: str              # currency you RECEIVE
    rate: float             # units of `quote` received per 1 unit of `base`
    volume: float = 0.0     # pair volume in reference-unit value
    source: str = "pair"    # "official" | "pair" (poe.ninja direct pair) | "index" | "mock"
    explicit: bool = True   # False if this direction was inferred as 1/rate
    best_rate: float = 0.0  # best rate seen (official band); 0 = unknown
    depth: float = 0.0      # conservative stock of `quote` on the book; 0 = unknown
    observed_at: float = 0.0  # unix time the rate was observed (0 = snapshot time)
    give_volume: float = 0.0  # units of `base` traded in the window; 0 = unknown

    @property
    def spread_pct(self) -> float:
        if self.best_rate and self.best_rate > 0 and self.rate > 0:
            return max(0.0, (1.0 - self.rate / self.best_rate) * 100.0)
        return 0.0


@dataclass
class MarketSnapshot:
    league: str
    currencies: dict        # id -> Currency
    pairs: list             # list[PairRate]
    source: str             # "live" | "cache" | "mock"
    fetched_at: float
    notes: list = field(default_factory=list)
    reference: str = "divine"

    # -- helpers ------------------------------------------------------------
    def value_in(self, cid: str, target: str) -> Optional[float]:
        """How many `target` one unit of `cid` is worth (index price)."""
        c = self.currencies.get(cid)
        t = self.currencies.get(target)
        if c is None or t is None or t.value <= 0:
            return None
        return c.value / t.value

    def name(self, cid: str) -> str:
        c = self.currencies.get(cid)
        return c.name if c else cid

    @property
    def is_mock(self) -> bool:
        return self.source == "mock"

    # -- (de)serialisation for the disk cache --------------------------------
    def to_dict(self) -> dict:
        return {
            "league": self.league,
            "currencies": {k: asdict(v) for k, v in self.currencies.items()},
            "pairs": [asdict(p) for p in self.pairs],
            "source": self.source,
            "fetched_at": self.fetched_at,
            "notes": list(self.notes),
            "reference": self.reference,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "MarketSnapshot":
        return cls(
            league=d["league"],
            currencies={k: Currency(**v) for k, v in d["currencies"].items()},
            pairs=[PairRate(**{k: v for k, v in p.items() if k in _PAIR_FIELDS}) for p in d["pairs"]],
            source=d.get("source", "cache"),
            fetched_at=float(d.get("fetched_at", 0)),
            notes=list(d.get("notes", [])),
            reference=d.get("reference", "divine"),
        )


_PAIR_FIELDS = set(PairRate.__dataclass_fields__)


class CooldownActive(Exception):
    def __init__(self, remaining: float):
        super().__init__(f"Refresh is on cooldown - try again in {remaining:.0f}s")
        self.remaining = remaining


class RateLimited(Exception):
    pass


# --------------------------------------------------------------------------- #
# Fetcher
# --------------------------------------------------------------------------- #
def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_") or "league"


class MarketFetcher:
    def __init__(
        self,
        cache_dir: str,
        cooldown_s: int = 120,
        detail_count: int = 30,
        request_gap_s: float = 0.6,
        timeout_s: float = 15.0,
        icons_dir: Optional[str] = None,
        use_official: bool = True,
        exchange_types: tuple = EXCHANGE_TYPES,
    ):
        self.exchange_types = tuple(exchange_types) or ("Currency",)
        self.cache_dir = cache_dir
        self.use_official = use_official
        self.official = None
        self.last_official = None   # OfficialDigest of the last refresh
        try:
            from official_market import OfficialMarketClient
            self.official = OfficialMarketClient(cache_dir)
        except Exception:  # pragma: no cover - module always ships
            self.official = None
        os.makedirs(cache_dir, exist_ok=True)
        self.icons_dir = icons_dir
        if icons_dir:
            os.makedirs(icons_dir, exist_ok=True)
        self.cooldown_s = cooldown_s
        self.detail_count = detail_count
        self.request_gap_s = request_gap_s
        self.timeout_s = timeout_s
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT, "Accept": "application/json"})
        self._last_refresh = 0.0
        self._lock = threading.Lock()

    # -- cooldown -----------------------------------------------------------
    def cooldown_remaining(self) -> float:
        if not self._last_refresh:
            return 0.0
        return max(0.0, self.cooldown_s - (time.monotonic() - self._last_refresh))

    # -- HTTP ---------------------------------------------------------------
    def _get(self, path: str, **params) -> dict:
        r = self.session.get(f"{NINJA_BASE}{path}", params=params, timeout=self.timeout_s)
        if r.status_code == 429:
            raise RateLimited(f"HTTP 429 (retry after {r.headers.get('Retry-After', '?')}s)")
        r.raise_for_status()
        return r.json()

    # -- leagues ------------------------------------------------------------
    def cached_leagues(self) -> list:
        try:
            with open(os.path.join(self.cache_dir, "leagues.json"), encoding="utf-8") as f:
                leagues = json.load(f)
            return leagues or list(FALLBACK_LEAGUES)
        except Exception:
            return list(FALLBACK_LEAGUES)

    def _fetch_leagues(self) -> list:
        data = self._get("/data/index-state")
        names = [lg["name"] for lg in data.get("economyLeagues", []) if not lg.get("isPrivate")]
        if names:
            with open(os.path.join(self.cache_dir, "leagues.json"), "w", encoding="utf-8") as f:
                json.dump(names, f)
        return names

    # -- snapshot cache -----------------------------------------------------
    def _cache_path(self, league: str) -> str:
        return os.path.join(self.cache_dir, f"snapshot_{_slug(league)}.json")

    def _save_cache(self, snap: MarketSnapshot) -> None:
        try:
            with open(self._cache_path(snap.league), "w", encoding="utf-8") as f:
                json.dump(snap.to_dict(), f)
        except OSError:
            pass

    def load_cached(self, league: str) -> Optional[MarketSnapshot]:
        try:
            with open(self._cache_path(league), encoding="utf-8") as f:
                snap = MarketSnapshot.from_dict(json.load(f))
            snap.source = "cache"
            return snap
        except Exception:
            return None

    def load_startup_snapshot(self, league: str) -> MarketSnapshot:
        """No network at startup: use the disk cache, otherwise demo data."""
        snap = self.load_cached(league)
        if snap:
            snap.notes = ["Showing cached market data from your last refresh. Press Refresh for new rates."]
            return snap
        snap = build_mock_snapshot(league)
        snap.notes = ["Showing built-in DEMO data. Press 'Refresh Market Data' to load live rates."]
        return snap

    # -- main entry point -----------------------------------------------------
    def refresh(self, league: str, progress: ProgressFn = None) -> MarketSnapshot:
        with self._lock:
            remaining = self.cooldown_remaining()
            if remaining > 0:
                raise CooldownActive(remaining)
            self._last_refresh = time.monotonic()

        notes: list = []
        try:
            snap = self._fetch_live(league, progress, notes)
            self.attach_official(snap, progress)
            self._save_cache(snap)
            if self.icons_dir:
                self.download_icons(snap, progress)
            return snap
        except Exception as exc:  # network down, league typo, API change ...
            notes.append(f"Live fetch failed: {exc}")
            cached = self.load_cached(league)
            if cached:
                cached.notes = notes + ["Using the last cached snapshot for this league."]
                return cached
            mock = build_mock_snapshot(league)
            mock.notes = notes + ["API unreachable and no cache: showing built-in DEMO data."]
            return mock

    # -- official GGG exchange data ---------------------------------------------
    def attach_official(self, snap: MarketSnapshot, progress: ProgressFn = None) -> int:
        """Add conservative official Currency Exchange quotes to `snap`.

        Only currencies poe.ninja also knows are used (names, icons and index
        values come from there).  Returns the number of quotes added.
        """
        if not (self.use_official and self.official):
            return 0
        from official_market import OfficialUnavailable
        try:
            dig = self.official.latest_digest(snap.league, progress)
        except OfficialUnavailable as exc:
            snap.notes.append(f"Official exchange data unavailable: {exc}")
            return 0
        except Exception as exc:
            snap.notes.append(f"Official exchange data unavailable: {exc}")
            return 0
        self.last_official = dig
        added = 0
        unknown = set()
        observed = float(dig.closes_at)
        for q in dig.quotes:
            if q.give not in snap.currencies or q.get not in snap.currencies:
                unknown.update(c for c in (q.give, q.get) if c not in snap.currencies)
                continue
            give_cur = snap.currencies[q.give]
            vol_value = q.give_volume * give_cur.value  # Divine-value traded
            snap.pairs.append(PairRate(
                q.give, q.get, q.worst_rate, vol_value, "official", True,
                best_rate=q.best_rate, depth=q.depth_get, observed_at=observed,
                give_volume=q.give_volume,
            ))
            added += 1
        hour_txt = time.strftime("%H:00", time.localtime(dig.hour))
        snap.notes.insert(1 if snap.notes else 0,
                          f"Official GGG exchange: {added} directional quotes from the {hour_txt} hour "
                          "(worst observed price used on every hop).")
        if unknown:
            snap.notes.append(f"{len(unknown)} official currency id(s) not in poe.ninja's list were skipped.")
        try:
            self.official.prune()
        except Exception:
            pass
        return added

    # -- currency icons for the stash scanner ----------------------------------
    def ensure_icons(self, snap: MarketSnapshot, progress: ProgressFn = None) -> int:
        """Make sure every currency icon is cached (triggered by the user's first scan).

        If the snapshot has no icon URLs (demo data or an old cache), the league
        index is fetched once just to learn them.  Independent of the market
        refresh cooldown; already-cached icons are never downloaded again.
        """
        if not self.icons_dir:
            return 0
        source = snap
        if not any(c.image for c in snap.currencies.values()):
            if progress:
                progress("Looking up currency icons (first time only) ...")
            ov = self._get("/economy/exchange/current/overview", league=snap.league, type="Currency")
            curs = {}
            for it in ov.get("items", []):
                cid = it.get("id")
                if cid:
                    curs[cid] = Currency(cid, it.get("name") or cid, 1.0, image=it.get("image") or "")
            source = MarketSnapshot(snap.league, curs, [], "icons", time.time())
        return self.download_icons(source, progress)

    def download_icons(self, snap: MarketSnapshot, progress: ProgressFn = None) -> int:
        """Download icons that are not cached yet (part of a user-triggered refresh).

        Icons come from poe.ninja's public asset CDN and are stored locally as
        <currency-id>.<ext> so the stash scanner can recognise every currency
        without the user teaching it.  Already-cached icons are never re-fetched.
        Returns the number of icons downloaded.
        """
        if not self.icons_dir:
            return 0
        missing = []
        for cid, cur in snap.currencies.items():
            url = cur.image or ""
            if getattr(cur, "category", "Currency") not in ("Currency", ""):
                continue  # the stash scanner only reads the Currency Stash Tab
            if not url.startswith(ICON_URL_PREFIX):
                continue
            if not os.path.exists(os.path.join(self.icons_dir, icon_filename(cid, url))):
                missing.append((cid, url))
        done = 0
        for i, (cid, url) in enumerate(missing, 1):
            if progress:
                progress(f"Downloading currency icons {i}/{len(missing)} ...")
            try:
                r = self.session.get(url, timeout=self.timeout_s, headers={"Accept": "image/*"})
                if r.status_code == 429:
                    snap.notes.append("Icon download paused (rate limited) - the rest will load on a later refresh.")
                    break
                r.raise_for_status()
                if not r.content or len(r.content) > 2_000_000:
                    continue
                path = os.path.join(self.icons_dir, icon_filename(cid, url))
                with open(path + ".part", "wb") as f:
                    f.write(r.content)
                os.replace(path + ".part", path)
                done += 1
            except Exception as exc:
                snap.notes.append(f"Icon for {cur_name(snap, cid)} not downloaded: {exc}")
            time.sleep(ICON_REQUEST_GAP_S)
        if done:
            snap.notes.append(f"Downloaded {done} currency icon(s) for automatic stash recognition.")
        return done

    def _fetch_live(self, league: str, progress: ProgressFn, notes: list) -> MarketSnapshot:
        def say(msg: str) -> None:
            if progress:
                progress(msg)

        say("Fetching league list ...")
        try:
            self._fetch_leagues()
        except Exception as exc:
            notes.append(f"League list unavailable ({exc})")
        time.sleep(self.request_gap_s)

        currencies: dict = {}
        items: dict = {}
        lines: list = []
        reference = "divine"
        for ti, etype in enumerate(self.exchange_types, 1):
            say(f"Fetching {etype} prices ({ti}/{len(self.exchange_types)}) for '{league}' ...")
            try:
                if ti > 1:
                    time.sleep(self.request_gap_s)
                ov = self._get("/economy/exchange/current/overview", league=league, type=etype)
            except RateLimited as exc:
                notes.append(f"Stopped category fetching early: {exc}")
                break
            except Exception as exc:
                if etype == "Currency":
                    raise
                notes.append(f"No {etype} data: {exc}")
                continue
            primary = (ov.get("core") or {}).get("primary", "divine")
            if etype == "Currency":
                reference = primary
            elif primary != reference:
                notes.append(f"Skipped {etype}: priced in {primary}, not {reference}")
                continue
            for it in ov.get("items", []):
                if it.get("id"):
                    items.setdefault(it["id"], it)
            for line in ov.get("lines", []):
                cid, val = line.get("id"), line.get("primaryValue")
                if not cid or not val or val <= 0 or cid in currencies:
                    continue
                it = items.get(cid, {})
                currencies[cid] = Currency(
                    id=cid,
                    name=it.get("name") or cid.replace("-", " ").title(),
                    value=float(val),
                    volume=float(line.get("volumePrimaryValue") or 0.0),
                    category=etype,
                    image=it.get("image") or "",
                )
                lines.append(line)
        if not currencies:
            raise ValueError(f"no currency data returned for league '{league}' (check the league name)")

        # Which currencies get detailed pair data: core three + most traded.
        ranked = sorted(currencies.values(), key=lambda c: c.volume, reverse=True)
        wanted = [c for c in CORE_IDS if c in currencies] + [c.id for c in ranked]
        detail_ids = list(dict.fromkeys(wanted))[: self.detail_count]

        pairs: list = []
        detailed: set = set()
        for i, cid in enumerate(detail_ids, 1):
            say(f"Fetching pair rates {i}/{len(detail_ids)}: {currencies[cid].name}")
            details_id = items.get(cid, {}).get("detailsId") or cid
            try:
                time.sleep(self.request_gap_s)
                d = self._get(
                    "/economy/exchange/current/details", league=league, type="Currency", id=details_id
                )
            except RateLimited as exc:
                notes.append(f"Stopped pair fetching early: {exc}")
                break
            except Exception as exc:
                notes.append(f"No pair data for {currencies[cid].name}: {exc}")
                continue
            for p in d.get("pairs", []):
                q, r = p.get("id"), p.get("rate")
                if q in currencies and r and r > 0:
                    pairs.append(
                        PairRate(cid, q, float(r), float(p.get("volumePrimaryValue") or 0.0), "pair", True,
                                 observed_at=time.time())
                    )
            detailed.add(cid)

        # Index-implied edges for currencies without detailed pair data, so
        # they can still be valued and routed (they never create profit alone).
        for line in lines:
            cid = line.get("id")
            mvc, mvr = line.get("maxVolumeCurrency"), line.get("maxVolumeRate")
            if cid in detailed or cid not in currencies or mvc not in currencies or not mvr or mvr <= 0:
                continue
            # maxVolumeRate = units of `cid` per 1 unit of `mvc`
            pairs.append(PairRate(mvc, cid, float(mvr), currencies[cid].volume, "index", True))

        notes.insert(
            0,
            f"Live poe.ninja data: {len(currencies)} items in {len({c.category for c in currencies.values()})} "
            f"categories, {len(pairs)} pair quotes "
            f"({len(detailed)} with direct pair data). Rates are recent averages - always confirm "
            "the live order book in Alva's Currency Exchange.",
        )
        return MarketSnapshot(league, currencies, pairs, "live", time.time(), notes, reference)


# --------------------------------------------------------------------------- #
# Mock data (works offline, contains a few deliberate mispricings)
# --------------------------------------------------------------------------- #
_MOCK_CURRENCIES = [
    # id, name, value in Divine Orbs, traded volume (div)
    ("divine", "Divine Orb", 1.0, 150000),
    ("exalted", "Exalted Orb", 1 / 300.0, 13000),
    ("chaos", "Chaos Orb", 1 / 22.5, 170000),
    ("annul", "Orb of Annulment", 0.27, 7200),
    ("fracturing-orb", "Fracturing Orb", 1.73, 3400),
    ("perfect-exalted-orb", "Perfect Exalted Orb", 2.22, 9200),
    ("perfect-chaos-orb", "Perfect Chaos Orb", 1.68, 6100),
    ("greater-chaos-orb", "Greater Chaos Orb", 0.129, 3000),
    ("greater-exalted-orb", "Greater Exalted Orb", 0.0347, 780),
    ("scrap", "Armourer's Scrap", 0.0088, 770),
    ("vaal", "Vaal Orb", 0.012, 400),
    ("chance", "Orb of Chance", 0.038, 480),
    ("gcp", "Gemcutter's Prism", 0.0106, 320),
    ("alch", "Orb of Alchemy", 0.0038, 290),
    ("regal", "Regal Orb", 0.0031, 90),
    ("bauble", "Glassblower's Bauble", 0.0081, 73),
    ("aug", "Orb of Augmentation", 0.0008, 40),
    ("artificers", "Artificer's Orb", 0.0037, 35),
    ("transmute", "Orb of Transmutation", 0.00025, 60),
    ("mirror", "Mirror of Kalandra", 380.0, 900),
]

# (give, receive) -> multiplier vs. fair price.  > 1 means you get "too much".
_MOCK_DISTORTIONS = {
    ("chaos", "exalted"): 1.075,   # Chaos -> Exalted -> Divine -> Chaos triangle
    ("annul", "chaos"): 1.065,     # Annul -> Chaos -> Divine -> Annul triangle
    ("regal", "chaos"): 1.032,     # with the explicit reverse quote below = 2-way
}
# Explicit reverse quotes (bid/ask style) that create a 2-way discrepancy.
_MOCK_REVERSE = {("chaos", "regal"): 1.025}


def build_mock_snapshot(league: str = "Standard", seed: Optional[int] = None) -> MarketSnapshot:
    rng = random.Random(seed if seed is not None else int(time.time() // 60))
    currencies = {
        cid: Currency(cid, name, val * rng.uniform(0.995, 1.005) if cid != "divine" else 1.0, vol)
        for cid, name, val, vol in _MOCK_CURRENCIES
    }
    pairs: list = []

    def add(base: str, quote: str, mult: float = 1.0, explicit: bool = True) -> None:
        fair = currencies[base].value / currencies[quote].value
        vol = min(currencies[base].volume, currencies[quote].volume) * 0.35
        noise = rng.uniform(0.997, 1.003)
        pairs.append(PairRate(base, quote, fair * mult * noise, vol, "mock", explicit))

    for cid in currencies:
        for core in CORE_IDS:
            if cid == core or (cid in CORE_IDS and CORE_IDS.index(cid) > CORE_IDS.index(core)):
                continue
            add(cid, core, _MOCK_DISTORTIONS.get((cid, core), 1.0))
    for (base, quote), mult in _MOCK_DISTORTIONS.items():
        if base in CORE_IDS and quote in CORE_IDS:
            # replace the plain core-core quote with the distorted one
            pairs[:] = [p for p in pairs if not (p.base == quote and p.quote == base)]
            add(base, quote, mult)
    for (base, quote), mult in _MOCK_REVERSE.items():
        add(base, quote, mult)

    return MarketSnapshot(
        league=league,
        currencies=currencies,
        pairs=pairs,
        source="mock",
        fetched_at=time.time(),
        notes=["DEMO data with deliberate mispricings - not real market prices."],
    )
