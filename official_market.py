"""
official_market.py - Grinding Gear Games' official Currency Exchange history API.

Endpoint (documented at https://www.pathofexile.com/developer/docs/reference,
section "Currency Exchange", marked as accessible publicly):

    GET https://web.poecdn.com/api/currency-exchange/poe2/<hour>

* ``<hour>`` is a unix timestamp truncated to the hour.  The response is the
  digest of that *closed* hour; the current hour is never available.  An hour
  that is not published yet returns ``next_change_id == <hour>`` (seen as
  HTTP 404 in practice).  Closed hours never change, so they are cached on
  disk forever and never downloaded twice.
* Each digest covers every league.  Per market:
  ``league``, ``market_id`` ("A|B"), ``market_pair``, and per-currency dicts
  ``volume_traded``, ``lowest_stock``, ``highest_stock``, ``lowest_ratio``,
  ``highest_ratio`` keyed by currency id.

How rates are derived
---------------------
A ratio dict such as ``{"chaos": 30, "divine": 1}`` means 30 Chaos traded for
1 Divine.  ``lowest_ratio`` and ``highest_ratio`` give the two extremes seen in
that hour, i.e. an observed price band.  For a market A|B we compute both
implied rates "B per A" and treat the band as a bid/ask spread:

* selling A for B (A -> B) uses the WORSE of the two (min B-per-A);
* selling B for A (B -> A) uses the worse one in that direction
  (1 / max B-per-A).

That is deliberately conservative: a round trip A -> B -> A inside one market
can never look profitable, and a cross-market loop is only reported when it
survives the worst observed price on every hop.  ``lowest_stock`` of the
receiving currency is kept as a conservative order-book depth estimate.

Rules followed: GGG's required User-Agent format, at most one request per
second, Retry-After / X-Rate-Limit headers obeyed, and only hours that have
actually closed are requested.
"""
from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

import requests

CX_BASE = "https://web.poecdn.com/api/currency-exchange/poe2"
APP_NAME = "poe2-arbitrage-scanner"
APP_VERSION = "1.1.0"
CONTACT = "https://github.com/bguerette/poe2-arbitrage-scanner"
USER_AGENT = f"OAuth {APP_NAME}/{APP_VERSION} (contact: {CONTACT})"
PUBLISH_DELAY_S = 6 * 60          # a closed hour appears a few minutes later
MIN_GAP_S = 1.0
MAX_RESPONSE_BYTES = 32 * 1024 * 1024

ProgressFn = Optional[Callable[[str], None]]


class OfficialUnavailable(Exception):
    pass


@dataclass
class OfficialQuote:
    """One direction of one official market for one hour."""
    give: str                 # currency you give
    get: str                  # currency you receive
    worst_rate: float         # conservative units of `get` per 1 `give`
    best_rate: float          # best rate seen in the hour
    give_volume: float        # units of `give` traded that hour
    get_volume: float         # units of `get` traded that hour
    depth_get: float          # conservative stock of `get` (lowest_stock)
    hour: int                 # unix hour the digest covers
    market_id: str = ""

    @property
    def mid_rate(self) -> float:
        return (self.worst_rate * self.best_rate) ** 0.5

    @property
    def spread_pct(self) -> float:
        if self.best_rate <= 0:
            return 100.0
        return max(0.0, (1.0 - self.worst_rate / self.best_rate) * 100.0)


@dataclass
class OfficialDigest:
    league: str
    hour: int
    quotes: list = field(default_factory=list)       # list[OfficialQuote]
    currencies: set = field(default_factory=set)
    raw_markets: list = field(default_factory=list)  # original market dicts

    @property
    def closes_at(self) -> int:
        return self.hour + 3600


def _num(d, key) -> Optional[float]:
    try:
        v = float((d or {}).get(key))
    except (TypeError, ValueError):
        return None
    return v if v == v and v not in (float("inf"), float("-inf")) else None


def _pair_ids(market: dict) -> Optional[tuple]:
    pair = market.get("market_pair")
    if isinstance(pair, (list, tuple)) and len(pair) == 2:
        return str(pair[0]), str(pair[1])
    if isinstance(pair, dict) and len(pair) == 2:
        return tuple(str(k) for k in pair.keys())
    mid = market.get("market_id") or ""
    if isinstance(mid, str) and "|" in mid:
        a, b = mid.split("|", 1)
        return a, b
    return None


def _league_match(a: str, b: str) -> bool:
    return (a or "").strip().casefold() == (b or "").strip().casefold()


def parse_markets(markets: list, league: str, hour: int) -> OfficialDigest:
    """Turn the raw markets of one hourly digest into directional quotes."""
    dig = OfficialDigest(league=league, hour=hour)
    for m in markets or []:
        if not isinstance(m, dict) or not _league_match(str(m.get("league", "")), league):
            continue
        ids = _pair_ids(m)
        if not ids or ids[0] == ids[1]:
            continue
        a, b = ids
        rates = []  # implied "b per a" for both band edges
        for key in ("lowest_ratio", "highest_ratio"):
            r = m.get(key) or {}
            ra, rb = _num(r, a), _num(r, b)
            if ra and rb and ra > 0 and rb > 0:
                rates.append(rb / ra)
        if not rates:
            continue
        lo, hi = min(rates), max(rates)
        vol = m.get("volume_traded") or {}
        va, vb = _num(vol, a) or 0.0, _num(vol, b) or 0.0
        if va <= 0 and vb <= 0:
            continue  # nothing traded: no price evidence
        lstock = m.get("lowest_stock") or {}
        sa, sb = _num(lstock, a) or 0.0, _num(lstock, b) or 0.0
        mid = str(m.get("market_id") or f"{a}|{b}")
        dig.quotes.append(OfficialQuote(a, b, lo, hi, va, vb, sb, hour, mid))
        dig.quotes.append(OfficialQuote(b, a, 1.0 / hi, 1.0 / lo, vb, va, sa, hour, mid))
        dig.currencies.update((a, b))
        dig.raw_markets.append(m)
    return dig


def latest_closed_hour(now: Optional[float] = None) -> int:
    now = time.time() if now is None else now
    return int((now - PUBLISH_DELAY_S) // 3600) * 3600 - 3600


class OfficialMarketClient:
    """Downloads and caches hourly official digests (immutable once closed)."""

    def __init__(self, cache_dir: str, timeout_s: float = 30.0, session=None):
        self.cache_dir = os.path.join(cache_dir, "official_cx")
        os.makedirs(self.cache_dir, exist_ok=True)
        self.timeout_s = timeout_s
        self.session = session or requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT, "Accept": "application/json"})
        self._last_request = 0.0
        self._blocked_until = 0.0
        self._lock = threading.Lock()

    # -- cache -------------------------------------------------------------
    def _path(self, hour: int) -> str:
        return os.path.join(self.cache_dir, f"{hour}.json")

    def _load_cached(self, hour: int) -> Optional[list]:
        try:
            with open(self._path(hour), encoding="utf-8") as f:
                return json.load(f).get("markets", [])
        except Exception:
            return None

    def _store(self, hour: int, data: dict) -> None:
        try:
            tmp = self._path(hour) + ".part"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"markets": data.get("markets", []), "next_change_id": data.get("next_change_id")}, f)
            os.replace(tmp, self._path(hour))
        except OSError:
            pass

    def prune(self, keep_hours: int = 24 * 14) -> None:
        cutoff = latest_closed_hour() - keep_hours * 3600
        for name in os.listdir(self.cache_dir):
            try:
                if name.endswith(".json") and int(name[:-5]) < cutoff:
                    os.remove(os.path.join(self.cache_dir, name))
            except (ValueError, OSError):
                continue

    # -- HTTP --------------------------------------------------------------
    def _respect_limits(self, resp) -> None:
        """Parse GGG's X-Rate-Limit-*-State headers; back off before a lockout."""
        rules = (resp.headers.get("X-Rate-Limit-Rules") or "").split(",")
        for rule in filter(None, (r.strip() for r in rules)):
            limits = resp.headers.get(f"X-Rate-Limit-{rule}") or ""
            state = resp.headers.get(f"X-Rate-Limit-{rule}-State") or ""
            for lim, st in zip(limits.split(","), state.split(",")):
                try:
                    max_hits, period, _ = (int(x) for x in lim.split(":"))
                    hits, _, restricted = (int(x) for x in st.split(":"))
                except ValueError:
                    continue
                if restricted > 0:
                    self._blocked_until = max(self._blocked_until, time.time() + restricted)
                elif hits >= max_hits - 1:
                    self._blocked_until = max(self._blocked_until, time.time() + period)

    def _fetch_hour(self, hour: int) -> Optional[dict]:
        with self._lock:
            if time.time() < self._blocked_until:
                raise OfficialUnavailable(
                    f"rate limited by pathofexile.com for {self._blocked_until - time.time():.0f}s more")
            gap = MIN_GAP_S - (time.monotonic() - self._last_request)
            if gap > 0:
                time.sleep(gap)
            self._last_request = time.monotonic()
            r = self.session.get(f"{CX_BASE}/{hour}", timeout=self.timeout_s, stream=True)
        try:
            self._respect_limits(r)
            if r.status_code == 429:
                wait = float(r.headers.get("Retry-After") or 60)
                self._blocked_until = time.time() + wait
                raise OfficialUnavailable(f"rate limited (retry after {wait:.0f}s)")
            if r.status_code == 404:
                return None  # hour not published yet
            r.raise_for_status()
            body = r.raw.read(MAX_RESPONSE_BYTES + 1, decode_content=True)
            if len(body) > MAX_RESPONSE_BYTES:
                raise OfficialUnavailable("official digest larger than expected; skipped")
            data = json.loads(body.decode("utf-8"))
        finally:
            r.close()
        if not isinstance(data, dict):
            raise OfficialUnavailable("unexpected response format")
        try:
            if int(data.get("next_change_id") or 0) == hour:
                return None  # documented: hour not closed yet
        except (TypeError, ValueError):
            pass
        return data

    def markets_for_hour(self, hour: int) -> Optional[list]:
        cached = self._load_cached(hour)
        if cached is not None:
            return cached
        data = self._fetch_hour(hour)
        if data is None:
            return None
        self._store(hour, data)
        return data.get("markets", [])

    # -- public ------------------------------------------------------------
    def latest_digest(self, league: str, progress: ProgressFn = None, max_back: int = 3) -> OfficialDigest:
        """Most recent published hour that has data for `league`."""
        hour = latest_closed_hour()
        last_err = None
        for i in range(max_back):
            h = hour - i * 3600
            if progress:
                progress(f"Fetching official exchange data ({time.strftime('%H:00', time.localtime(h))}) ...")
            try:
                markets = self.markets_for_hour(h)
            except OfficialUnavailable:
                raise
            except Exception as exc:
                last_err = exc
                continue
            if markets is None:
                continue
            dig = parse_markets(markets, league, h)
            if dig.quotes:
                return dig
            last_err = OfficialUnavailable(f"no official markets for league '{league}' in that hour")
        raise OfficialUnavailable(str(last_err or "no published hour found"))

    def history(self, league: str, hours: int = 24, progress: ProgressFn = None) -> list:
        """Digests for the last `hours` closed hours (cached ones cost nothing)."""
        out = []
        start = latest_closed_hour()
        failures = 0
        for i in range(hours):
            h = start - i * 3600
            if progress and self._load_cached(h) is None:
                progress(f"Fetching official price history {i + 1}/{hours} ...")
            try:
                markets = self.markets_for_hour(h)
            except OfficialUnavailable:
                break
            except Exception:
                failures += 1
                if failures >= 2:   # offline or blocked: stop instead of hammering
                    break
                continue
            if markets:
                dig = parse_markets(markets, league, h)
                if dig.quotes:
                    out.append(dig)
        return out
