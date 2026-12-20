"""
database.py - Local SQLite storage (data/app.db) for accounts, stash data,
market prices, price history, detected opportunities and sync history.

Everything stays on the user's PC.  OAuth tokens are never stored in plain
text: ``secure_store`` encrypts them with Windows DPAPI (bound to the Windows
user account) before they reach this database.

Standard library only; safe to call from worker threads (one connection per
call, WAL mode, short transactions).
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from typing import Iterable, Optional

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY,
    account_name TEXT NOT NULL UNIQUE,
    realm TEXT NOT NULL DEFAULT 'poe2',
    uuid TEXT,
    scopes TEXT,
    connected_at REAL,
    last_seen_at REAL,
    status TEXT NOT NULL DEFAULT 'connected'      -- connected | expired | disconnected
);

CREATE TABLE IF NOT EXISTS auth_tokens (
    account_id INTEGER PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,
    token_blob BLOB NOT NULL,                     -- DPAPI-encrypted JSON
    protection TEXT NOT NULL,                     -- dpapi | obfuscated
    access_expires_at REAL,
    refresh_expires_at REAL,
    updated_at REAL
);

CREATE TABLE IF NOT EXISTS stash_tabs (
    id INTEGER PRIMARY KEY,
    tab_id TEXT NOT NULL,                         -- official stash id, or local:<hash> for screenshots
    league TEXT NOT NULL,
    name TEXT,
    type TEXT,                                    -- e.g. CurrencyStash
    source TEXT NOT NULL,                         -- api | screenshot | manual
    account_id INTEGER REFERENCES accounts(id) ON DELETE SET NULL,
    raw_json TEXT,                                -- original API response (kept for later use)
    content_hash TEXT,
    first_seen_at REAL,
    last_synced_at REAL,
    UNIQUE (tab_id, league)
);

CREATE TABLE IF NOT EXISTS currency_holdings (
    stash_tab_id INTEGER NOT NULL REFERENCES stash_tabs(id) ON DELETE CASCADE,
    currency_id TEXT NOT NULL,
    name TEXT,
    quantity INTEGER NOT NULL,
    stack_size INTEGER,
    max_stack_size INTEGER,
    metadata_json TEXT,
    updated_at REAL,
    PRIMARY KEY (stash_tab_id, currency_id)
);

CREATE TABLE IF NOT EXISTS market_prices (
    league TEXT NOT NULL,
    currency_id TEXT NOT NULL,
    name TEXT,
    value_divine REAL,
    volume_divine REAL,
    source TEXT NOT NULL,
    observed_at REAL,
    PRIMARY KEY (league, currency_id, source)
);

CREATE TABLE IF NOT EXISTS exchange_rates (
    league TEXT NOT NULL,
    give_id TEXT NOT NULL,
    get_id TEXT NOT NULL,
    source TEXT NOT NULL,                         -- official | pair | index | mock
    rate REAL NOT NULL,                           -- conservative units of get per give
    best_rate REAL,
    volume_divine REAL,
    depth REAL,
    observed_at REAL,
    PRIMARY KEY (league, give_id, get_id, source)
);

CREATE TABLE IF NOT EXISTS price_history (
    league TEXT NOT NULL,
    give_id TEXT NOT NULL,
    get_id TEXT NOT NULL,
    source TEXT NOT NULL,
    hour INTEGER NOT NULL,                        -- unix hour
    worst_rate REAL,
    best_rate REAL,
    volume REAL,
    PRIMARY KEY (league, give_id, get_id, source, hour)
);

CREATE TABLE IF NOT EXISTS arbitrage_opportunities (
    id INTEGER PRIMARY KEY,
    league TEXT NOT NULL,
    route_key TEXT NOT NULL,
    kind TEXT NOT NULL,
    roi_pct REAL,
    net_profit_ex REAL,
    min_investment INTEGER,
    start_currency TEXT,
    confidence REAL,
    sources TEXT,
    data_time REAL,
    detected_at REAL NOT NULL,
    last_seen_at REAL NOT NULL,
    UNIQUE (league, route_key)
);

CREATE TABLE IF NOT EXISTS sync_history (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,                           -- stash | market
    league TEXT,
    source TEXT,
    started_at REAL NOT NULL,
    finished_at REAL,
    ok INTEGER NOT NULL DEFAULT 0,
    message TEXT,
    added INTEGER DEFAULT 0,
    removed INTEGER DEFAULT 0,
    changed INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_sync_kind ON sync_history(kind, finished_at);
"""


class Database:
    def __init__(self, path: str):
        self.path = path
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self._lock = threading.RLock()
        with self.connect() as c:
            c.executescript(SCHEMA)
            c.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', ?)",
                      (str(SCHEMA_VERSION),))

    @contextmanager
    def connect(self):
        with self._lock:
            conn = sqlite3.connect(self.path, timeout=10)
            conn.row_factory = sqlite3.Row
            try:
                conn.execute("PRAGMA foreign_keys = ON")
                conn.execute("PRAGMA journal_mode = WAL")
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    # -- accounts / tokens ------------------------------------------------------
    def upsert_account(self, name: str, realm: str, uuid: str = "", scopes: str = "") -> int:
        now = time.time()
        with self.connect() as c:
            c.execute(
                """INSERT INTO accounts(account_name, realm, uuid, scopes, connected_at, last_seen_at, status)
                   VALUES(?,?,?,?,?,?, 'connected')
                   ON CONFLICT(account_name) DO UPDATE SET realm=excluded.realm, uuid=excluded.uuid,
                   scopes=excluded.scopes, last_seen_at=excluded.last_seen_at, status='connected'""",
                (name, realm, uuid, scopes, now, now))
            return c.execute("SELECT id FROM accounts WHERE account_name=?", (name,)).fetchone()["id"]

    def set_account_status(self, account_id: int, status: str) -> None:
        with self.connect() as c:
            c.execute("UPDATE accounts SET status=?, last_seen_at=? WHERE id=?", (status, time.time(), account_id))

    def active_account(self) -> Optional[dict]:
        with self.connect() as c:
            r = c.execute("SELECT * FROM accounts WHERE status != 'disconnected' "
                          "ORDER BY last_seen_at DESC LIMIT 1").fetchone()
            return dict(r) if r else None

    def save_token_blob(self, account_id: int, blob: bytes, protection: str,
                        access_exp: float, refresh_exp: float) -> None:
        with self.connect() as c:
            c.execute(
                """INSERT OR REPLACE INTO auth_tokens(account_id, token_blob, protection,
                   access_expires_at, refresh_expires_at, updated_at) VALUES(?,?,?,?,?,?)""",
                (account_id, sqlite3.Binary(blob), protection, access_exp, refresh_exp, time.time()))

    def load_token_blob(self, account_id: int) -> Optional[dict]:
        with self.connect() as c:
            r = c.execute("SELECT * FROM auth_tokens WHERE account_id=?", (account_id,)).fetchone()
            return dict(r) if r else None

    def delete_tokens(self, account_id: int) -> None:
        with self.connect() as c:
            c.execute("DELETE FROM auth_tokens WHERE account_id=?", (account_id,))
            c.execute("UPDATE accounts SET status='disconnected' WHERE id=?", (account_id,))

    # -- stash tabs / holdings --------------------------------------------------
    def save_stash_tab(self, tab_id: str, league: str, name: str, tab_type: str, source: str,
                       holdings: dict, account_id: Optional[int] = None, raw: Optional[dict] = None,
                       meta: Optional[dict] = None, names: Optional[dict] = None) -> dict:
        """Store a tab and its holdings; returns {'added','removed','changed','unchanged'}.

        Holdings are replaced atomically, so re-syncing never creates
        duplicate rows; currencies that vanished from the tab are removed.
        """
        meta = meta or {}
        names = names or {}
        clean = {str(k): int(v) for k, v in (holdings or {}).items() if int(v or 0) > 0}
        digest = hashlib.sha256(json.dumps(sorted(clean.items())).encode()).hexdigest()
        now = time.time()
        with self.connect() as c:
            c.execute(
                """INSERT INTO stash_tabs(tab_id, league, name, type, source, account_id, raw_json,
                   content_hash, first_seen_at, last_synced_at) VALUES(?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(tab_id, league) DO UPDATE SET name=excluded.name, type=excluded.type,
                   source=excluded.source, account_id=excluded.account_id,
                   raw_json=COALESCE(excluded.raw_json, stash_tabs.raw_json),
                   content_hash=excluded.content_hash, last_synced_at=excluded.last_synced_at""",
                (tab_id, league, name, tab_type, source, account_id,
                 json.dumps(raw) if raw is not None else None, digest, now, now))
            sid = c.execute("SELECT id FROM stash_tabs WHERE tab_id=? AND league=?",
                            (tab_id, league)).fetchone()["id"]
            old = {r["currency_id"]: r["quantity"] for r in
                   c.execute("SELECT currency_id, quantity FROM currency_holdings WHERE stash_tab_id=?", (sid,))}
            added = [k for k in clean if k not in old]
            removed = [k for k in old if k not in clean]
            changed = [k for k in clean if k in old and old[k] != clean[k]]
            c.execute("DELETE FROM currency_holdings WHERE stash_tab_id=?", (sid,))
            for cid, qty in clean.items():
                m = meta.get(cid) or {}
                c.execute(
                    """INSERT INTO currency_holdings(stash_tab_id, currency_id, name, quantity, stack_size,
                       max_stack_size, metadata_json, updated_at) VALUES(?,?,?,?,?,?,?,?)""",
                    (sid, cid, names.get(cid, cid), qty, m.get("stack_size"), m.get("max_stack_size"),
                     json.dumps(m) if m else None, now))
        return {"added": added, "removed": removed, "changed": changed,
                "unchanged": len(clean) - len(added) - len(changed), "stash_tab_id": sid}

    def stash_tabs(self, league: Optional[str] = None) -> list:
        with self.connect() as c:
            if league:
                rows = c.execute("SELECT * FROM stash_tabs WHERE league=? ORDER BY last_synced_at DESC",
                                 (league,))
            else:
                rows = c.execute("SELECT * FROM stash_tabs ORDER BY last_synced_at DESC")
            return [dict(r) for r in rows]

    def holdings(self, stash_tab_id: int) -> dict:
        with self.connect() as c:
            return {r["currency_id"]: r["quantity"] for r in
                    c.execute("SELECT currency_id, quantity FROM currency_holdings WHERE stash_tab_id=?",
                              (stash_tab_id,))}

    # -- market data --------------------------------------------------------------
    def save_snapshot(self, snap) -> None:
        now = time.time()
        with self.connect() as c:
            c.executemany(
                """INSERT OR REPLACE INTO market_prices(league, currency_id, name, value_divine, volume_divine,
                   source, observed_at) VALUES(?,?,?,?,?,?,?)""",
                [(snap.league, cur.id, cur.name, cur.value, cur.volume,
                  "mock" if snap.source == "mock" else "poe.ninja", snap.fetched_at or now)
                 for cur in snap.currencies.values()])
            c.execute("DELETE FROM exchange_rates WHERE league=?", (snap.league,))
            c.executemany(
                """INSERT OR REPLACE INTO exchange_rates(league, give_id, get_id, source, rate, best_rate,
                   volume_divine, depth, observed_at) VALUES(?,?,?,?,?,?,?,?,?)""",
                [(snap.league, p.base, p.quote, p.source, p.rate, getattr(p, "best_rate", 0) or None,
                  p.volume, getattr(p, "depth", 0) or None, getattr(p, "observed_at", 0) or snap.fetched_at)
                 for p in snap.pairs])

    def save_history(self, digests: Iterable) -> int:
        rows = []
        for d in digests:
            for q in d.quotes:
                rows.append((d.league, q.give, q.get, "official", d.hour, q.worst_rate, q.best_rate, q.give_volume))
        if not rows:
            return 0
        with self.connect() as c:
            c.executemany(
                """INSERT OR IGNORE INTO price_history(league, give_id, get_id, source, hour, worst_rate,
                   best_rate, volume) VALUES(?,?,?,?,?,?,?,?)""", rows)
        return len(rows)

    def history(self, league: str, give_id: str, get_id: str, hours: int = 48) -> list:
        since = int(time.time()) - hours * 3600
        with self.connect() as c:
            return [dict(r) for r in c.execute(
                """SELECT hour, worst_rate, best_rate, volume FROM price_history
                   WHERE league=? AND give_id=? AND get_id=? AND hour>=? ORDER BY hour""",
                (league, give_id, get_id, since))]

    def history_ranges(self, league: str, get_id: str = "divine", hours: int = 24) -> dict:
        """{give_id: (lowest worst_rate, highest best_rate, hours seen)} for one quote currency."""
        since = int(time.time()) - hours * 3600
        with self.connect() as c:
            return {r["give_id"]: (r["lo"], r["hi"], r["n"]) for r in c.execute(
                """SELECT give_id, MIN(worst_rate) lo, MAX(COALESCE(best_rate, worst_rate)) hi, COUNT(*) n
                   FROM price_history WHERE league=? AND get_id=? AND hour>=? GROUP BY give_id""",
                (league, get_id, since))}

    # -- opportunities ----------------------------------------------------------------
    def save_opportunities(self, league: str, loops: list, snap) -> None:
        now = time.time()
        with self.connect() as c:
            for lp in loops:
                plan = lp.capped or lp.clean
                if plan is None:
                    continue
                c.execute(
                    """INSERT INTO arbitrage_opportunities(league, route_key, kind, roi_pct, net_profit_ex,
                       min_investment, start_currency, confidence, sources, data_time, detected_at, last_seen_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(league, route_key) DO UPDATE SET roi_pct=excluded.roi_pct,
                       net_profit_ex=excluded.net_profit_ex, min_investment=excluded.min_investment,
                       confidence=excluded.confidence, sources=excluded.sources,
                       data_time=excluded.data_time, last_seen_at=excluded.last_seen_at""",
                    (league, lp.key, lp.kind, lp.roi_pct, plan.net_ex,
                     lp.clean.start_qty if lp.clean else None, lp.start, lp.confidence,
                     ",".join(lp.sources), lp.observed_at or snap.fetched_at, now, now))
            c.execute("DELETE FROM arbitrage_opportunities WHERE last_seen_at < ?", (now - 14 * 86400,))

    def opportunity_first_seen(self, league: str, route_key: str) -> Optional[float]:
        with self.connect() as c:
            r = c.execute("SELECT detected_at FROM arbitrage_opportunities WHERE league=? AND route_key=?",
                          (league, route_key)).fetchone()
            return r["detected_at"] if r else None

    # -- sync history -------------------------------------------------------------------
    def log_sync(self, kind: str, league: str, source: str, started: float, ok: bool, message: str = "",
                 added: int = 0, removed: int = 0, changed: int = 0) -> None:
        with self.connect() as c:
            c.execute(
                """INSERT INTO sync_history(kind, league, source, started_at, finished_at, ok, message,
                   added, removed, changed) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (kind, league, source, started, time.time(), 1 if ok else 0, message, added, removed, changed))
            c.execute("DELETE FROM sync_history WHERE id NOT IN "
                      "(SELECT id FROM sync_history ORDER BY id DESC LIMIT 500)")

    def last_sync(self, kind: str, ok_only: bool = True) -> Optional[dict]:
        with self.connect() as c:
            q = "SELECT * FROM sync_history WHERE kind=?" + (" AND ok=1" if ok_only else "") + \
                " ORDER BY finished_at DESC LIMIT 1"
            r = c.execute(q, (kind,)).fetchone()
            return dict(r) if r else None

    def recent_syncs(self, limit: int = 20) -> list:
        with self.connect() as c:
            return [dict(r) for r in c.execute("SELECT * FROM sync_history ORDER BY id DESC LIMIT ?", (limit,))]
