"""
sync_service.py - Keeps the local database in step with the market and the
user's Currency Stash Tab.  No UI code here; the GUI calls these from worker
threads.

* Market: poe.ninja + official GGG hourly digest (via MarketFetcher), then a
  background top-up of official hourly price history.  Closed hours are
  immutable and cached, so history costs one request per new hour.
* Stash: from the official API when GGG supports it for PoE2, otherwise from
  the screenshot scanner / manual entry.  Every sync is diffed against the
  previous one (added / removed / changed currencies) and logged.
"""
from __future__ import annotations

import hashlib
import time
from typing import Callable, Optional

from official_market import latest_closed_hour

ProgressFn = Optional[Callable[[str], None]]
SCREENSHOT_TAB_ID = "local:currency-stash"
MIN_STASH_API_INTERVAL_S = 5 * 60


class SyncService:
    def __init__(self, db, fetcher, account=None):
        self.db = db
        self.fetcher = fetcher
        self.account = account
        self._last_api_stash = 0.0

    # -- market ------------------------------------------------------------------
    def save_market(self, snap) -> None:
        started = time.time()
        try:
            self.db.save_snapshot(snap)
            dig = getattr(self.fetcher, "last_official", None)
            if dig is not None and dig.league.casefold() == snap.league.casefold():
                self.db.save_history([dig])
            n_off = sum(1 for p in snap.pairs if p.source == "official")
            self.db.log_sync("market", snap.league, snap.source, started, snap.source in ("live", "cache"),
                             f"{len(snap.currencies)} currencies, {len(snap.pairs)} quotes ({n_off} official)")
        except Exception as exc:
            self.db.log_sync("market", snap.league, snap.source, started, False, str(exc))

    def top_up_history(self, league: str, hours: int = 12, progress: ProgressFn = None) -> int:
        off = getattr(self.fetcher, "official", None)
        if off is None or not getattr(self.fetcher, "use_official", False):
            return 0
        try:
            digs = off.history(league, hours, progress)
        except Exception:
            return 0
        return self.db.save_history(digs)

    @staticmethod
    def new_official_hour_available(last_hour: Optional[int]) -> bool:
        return last_hour is None or latest_closed_hour() > int(last_hour)

    # -- stash -------------------------------------------------------------------
    def save_holdings(self, league: str, holdings: dict, source: str, names: Optional[dict] = None,
                      tab_id: str = SCREENSHOT_TAB_ID, tab_name: str = "Currency Stash Tab",
                      raw: Optional[dict] = None, meta: Optional[dict] = None) -> dict:
        started = time.time()
        acc = self.account.account if self.account is not None else None
        diff = self.db.save_stash_tab(tab_id, league, tab_name, "CurrencyStash", source, holdings,
                                      account_id=acc["id"] if acc else None, raw=raw, meta=meta, names=names)
        msg = (f"{len(diff['added'])} new, {len(diff['removed'])} removed, "
               f"{len(diff['changed'])} changed, {diff['unchanged']} unchanged")
        self.db.log_sync("stash", league, source, started, True, msg,
                         len(diff["added"]), len(diff["removed"]), len(diff["changed"]))
        diff["message"] = msg
        return diff

    def sync_stash_api(self, league: str, names_to_ids: dict, force: bool = False) -> dict:
        """Official Currency Stash Tab import (raises NotSupported for PoE2 today)."""
        from poe_account import NotSupported, stash_items_to_holdings
        if self.account is None:
            raise NotSupported("No account connected.")
        if not force and time.time() - self._last_api_stash < MIN_STASH_API_INTERVAL_S:
            raise NotSupported("Stash was synced less than 5 minutes ago; skipping to respect rate limits.")
        started = time.time()
        try:
            tab = self.account.find_currency_tab(league)
            stash = self.account.fetch_currency_tab(league, tab)
        except Exception as exc:
            self.db.log_sync("stash", league, "api", started, False, str(exc))
            raise
        self._last_api_stash = time.time()
        holdings, meta, unknown = stash_items_to_holdings(stash, names_to_ids)
        diff = self.save_holdings(league, holdings, "api", tab_id=str(tab.get("id")),
                                  tab_name=tab.get("name") or "Currency", raw=stash, meta=meta)
        diff["unknown"] = unknown
        diff["tab"] = {"id": tab.get("id"), "name": tab.get("name"), "type": tab.get("type")}
        return diff

    def last_stash_sync(self) -> Optional[dict]:
        return self.db.last_sync("stash")

    def last_market_sync(self) -> Optional[dict]:
        return self.db.last_sync("market")


def local_tab_id(league: str) -> str:
    """Stable id for the screenshot-imported tab of a league."""
    return SCREENSHOT_TAB_ID + ":" + hashlib.sha1(league.casefold().encode()).hexdigest()[:10]
