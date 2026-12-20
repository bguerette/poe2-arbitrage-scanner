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
FALLBACK_LEAGUES = [
    "Conquerors of Wraeclast",
    "HC Conquerors of Wraeclast",
    "Standard",
    "Hardcore",
]

ProgressFn = Optional[Callable[[str], None]]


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


@dataclass
class PairRate:
    base: str               # currency you GIVE
    quote: str              # currency you RECEIVE
    rate: float             # units of `quote` received per 1 unit of `base`
    volume: float = 0.0     # pair volume in reference-unit value
    source: str = "pair"    # "pair" (direct pair data) | "index" | "mock"
    explicit: bool = True   # False if this direction was inferred as 1/rate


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
            pairs=[PairRate(**p) for p in d["pairs"]],
            source=d.get("source", "cache"),
            fetched_at=float(d.get("fetched_at", 0)),
            notes=list(d.get("notes", [])),
            reference=d.get("reference", "divine"),
        )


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
        detail_count: int = 16,
        request_gap_s: float = 0.6,
        timeout_s: float = 15.0,
    ):
        self.cache_dir = cache_dir
        os.makedirs(cache_dir, exist_ok=True)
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
            self._save_cache(snap)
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

        say(f"Fetching currency index for '{league}' ...")
        ov = self._get("/economy/exchange/current/overview", league=league, type="Currency")
        items = {it.get("id"): it for it in ov.get("items", []) if it.get("id")}
        reference = (ov.get("core") or {}).get("primary", "divine")

        currencies: dict = {}
        lines = ov.get("lines", [])
        for line in lines:
            cid, val = line.get("id"), line.get("primaryValue")
            if not cid or not val or val <= 0:
                continue
            it = items.get(cid, {})
            currencies[cid] = Currency(
                id=cid,
                name=it.get("name") or cid.replace("-", " ").title(),
                value=float(val),
                volume=float(line.get("volumePrimaryValue") or 0.0),
                category=it.get("category", "Currency"),
            )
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
                        PairRate(cid, q, float(r), float(p.get("volumePrimaryValue") or 0.0), "pair", True)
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
            f"Live poe.ninja data: {len(currencies)} currencies, {len(pairs)} pair quotes "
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
