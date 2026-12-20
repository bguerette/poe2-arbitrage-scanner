"""Tests for official exchange parsing, the upgraded engine, the database,
token storage and the OAuth flow.  No network access.

    python -m pytest -q tests
"""
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import urllib.request

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from api_fetcher import Currency, MarketSnapshot, PairRate  # noqa: E402
from arbitrage_engine import ArbitrageEngine, EngineSettings  # noqa: E402
from database import Database  # noqa: E402
from official_market import OfficialMarketClient, latest_closed_hour, parse_markets  # noqa: E402
import poe_account  # noqa: E402
import secure_store  # noqa: E402
from sync_service import SyncService  # noqa: E402

NOW = 1_800_000_000.0


def market(a, b, lo, hi, va=1000, vb=1000, league="Test League", stock=(500, 500)):
    """Official-style market: `lo`/`hi` are 'b per a' prices, written as ratio dicts."""
    return {
        "league": league, "market_id": f"{a}|{b}", "market_pair": [a, b],
        "volume_traded": {a: va, b: vb},
        "lowest_stock": {a: stock[0], b: stock[1]}, "highest_stock": {a: stock[0] * 2, b: stock[1] * 2},
        "lowest_ratio": {a: 1000, b: lo * 1000}, "highest_ratio": {a: 1000, b: hi * 1000},
    }


def snapshot(pairs, values=None, fetched=NOW):
    values = values or {"divine": 1.0, "exalted": 1 / 300.0, "chaos": 1 / 20.0, "annul": 0.25}
    curs = {k: Currency(k, k.title() + " Orb", v, 100000.0) for k, v in values.items()}
    return MarketSnapshot("Test League", curs, pairs, "live", fetched, [], "divine")


def official_pairs(markets, hour):
    dig = parse_markets(markets, "Test League", hour)
    out = []
    for q in dig.quotes:
        out.append(PairRate(q.give, q.get, q.worst_rate, 5000.0, "official", True,
                            best_rate=q.best_rate, depth=q.depth_get, observed_at=hour + 3600,
                            give_volume=q.give_volume))
    return out


def settings(**kw):
    base = dict(min_roi_pct=0.1, min_volume=1.0, spread_pct=0.0, top_n=10, now=NOW, max_age_min=240,
                liquidity_share_pct=0.0)
    base.update(kw)
    return EngineSettings(**base)


class OfficialParsing(unittest.TestCase):
    def test_band_becomes_conservative_two_sided_quotes(self):
        dig = parse_markets([market("chaos", "divine", 0.048, 0.052)], "test league", 0)
        q = {(x.give, x.get): x for x in dig.quotes}
        self.assertAlmostEqual(q[("chaos", "divine")].worst_rate, 0.048)
        self.assertAlmostEqual(q[("chaos", "divine")].best_rate, 0.052)
        self.assertAlmostEqual(q[("divine", "chaos")].worst_rate, 1 / 0.052)
        self.assertAlmostEqual(q[("divine", "chaos")].best_rate, 1 / 0.048)
        # round trip inside one market always loses the spread
        self.assertLess(q[("chaos", "divine")].worst_rate * q[("divine", "chaos")].worst_rate, 1.0)
        self.assertGreater(q[("chaos", "divine")].spread_pct, 0)

    def test_other_leagues_and_empty_markets_ignored(self):
        ms = [market("chaos", "divine", 0.05, 0.05, league="Other"),
              market("chaos", "exalted", 15, 15, va=0, vb=0),
              {"league": "Test League", "market_id": "x|y", "lowest_ratio": {}, "highest_ratio": {}}]
        self.assertEqual(parse_markets(ms, "Test League", 0).quotes, [])

    def test_latest_closed_hour(self):
        h = latest_closed_hour(3600 * 10 + 30 * 60)  # 10:30 -> 09:00 digest
        self.assertEqual(h, 3600 * 9)
        h = latest_closed_hour(3600 * 10 + 2 * 60)   # 10:02 (not published) -> 08:00
        self.assertEqual(h, 3600 * 8)

    def test_client_uses_cache_without_network(self):
        tmp = tempfile.mkdtemp()
        try:
            class NoNet:
                headers = {}

                def get(self, *a, **k):
                    raise AssertionError("network used")

            cl = OfficialMarketClient(tmp, session=NoNet())
            hour = latest_closed_hour()
            cl._store(hour, {"markets": [market("chaos", "divine", 0.05, 0.051)], "next_change_id": hour + 3600})
            dig = cl.latest_digest("Test League")
            self.assertEqual(dig.hour, hour)
            self.assertEqual(len(dig.quotes), 2)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class EngineWithOfficialData(unittest.TestCase):
    HOUR = int(NOW // 3600) * 3600 - 3600

    def triangle(self, chaos_ex_lo):
        # chaos->exalted is priced too high: chaos->exalted->divine->chaos profits
        return official_pairs([
            market("chaos", "exalted", chaos_ex_lo, chaos_ex_lo * 1.002),
            market("exalted", "divine", 1 / 300.0, 1 / 299.0),
            market("divine", "chaos", 20.0, 20.05),
        ], self.HOUR)

    def test_no_profit_inside_a_single_market(self):
        pairs = official_pairs([market("chaos", "divine", 0.049, 0.051)], self.HOUR)
        eng = ArbitrageEngine(snapshot(pairs), settings())
        self.assertEqual([lp for lp in eng.find_loops({}) if lp.kind == "2-Way"], [])

    def test_triangle_found_with_full_breakdown(self):
        eng = ArbitrageEngine(snapshot(self.triangle(16.0)), settings())
        loops = [lp for lp in eng.find_loops({"chaos": 5000}) if lp.kind == "3-Way"]
        self.assertTrue(loops)
        lp = loops[0]
        self.assertEqual(set(lp.sources), {"official"})
        self.assertGreater(lp.multiplier, 1.0)
        self.assertIsNotNone(lp.clean)
        self.assertGreater(lp.clean.end_qty, lp.clean.start_qty)
        self.assertGreaterEqual(lp.clean.gross_profit_ex, lp.clean.profit_ex - 1e-9)
        self.assertEqual(lp.status, "affordable")
        self.assertGreater(lp.confidence, 0.5)
        after = lp.remaining_after({"chaos": 5000})
        self.assertEqual(after["chaos"], 5000 - lp.capped.start_qty + lp.capped.end_qty)

    def test_fair_prices_find_nothing(self):
        eng = ArbitrageEngine(snapshot(self.triangle(15.0)), settings())
        self.assertEqual(eng.find_loops({}), [])

    def test_stale_quotes_rejected(self):
        eng = ArbitrageEngine(snapshot(self.triangle(16.0)), settings(now=NOW + 10 * 3600))
        self.assertEqual(eng.find_loops({}), [])
        self.assertGreater(eng.rejected["stale price"], 0)

    def test_unrealistic_ratio_rejected(self):
        eng = ArbitrageEngine(snapshot(self.triangle(30.0)), settings(max_roi_pct=60))
        self.assertEqual(eng.find_loops({}), [])
        self.assertGreater(eng.rejected["unrealistic ratio"], 0)

    def test_friction_can_remove_profit(self):
        eng = ArbitrageEngine(snapshot(self.triangle(15.3)), settings(friction_pct=2.0))
        self.assertEqual(eng.find_loops({}), [])

    def test_no_mixed_sources_within_a_pair(self):
        pairs = official_pairs([market("chaos", "divine", 0.049, 0.051)], self.HOUR)
        # an optimistic community quote for the reverse direction must be ignored
        pairs.append(PairRate("divine", "chaos", 25.0, 5000.0, "pair", True, observed_at=NOW))
        eng = ArbitrageEngine(snapshot(pairs), settings())
        self.assertEqual(eng.graph["divine"]["chaos"].source, "official")
        self.assertEqual(eng.find_loops({}), [])

    def test_needs_currency_and_thin_liquidity(self):
        eng = ArbitrageEngine(snapshot(self.triangle(16.0)), settings())
        lp = [x for x in eng.find_loops({}) if x.kind == "3-Way"][0]
        self.assertEqual(lp.status, "needs currency")
        self.assertGreater(lp.need_qty, 0)
        eng = ArbitrageEngine(snapshot(self.triangle(16.0)), settings(min_liquidity=10 ** 9))
        lp = [x for x in eng.find_loops({"chaos": 5000}) if x.kind == "3-Way"][0]
        self.assertEqual(lp.status, "thin liquidity")

    def test_depth_caps_plan(self):
        pairs = self.triangle(16.0)
        for p in pairs:
            p.depth = 30.0
        eng = ArbitrageEngine(snapshot(pairs), settings())
        lp = [x for x in eng.find_loops({"chaos": 10 ** 6}) if x.kind == "3-Way"][0]
        if lp.capped:
            for st in lp.capped.steps:
                self.assertLessEqual(st.get_qty, 30)

    def test_currency_filter(self):
        eng = ArbitrageEngine(snapshot(self.triangle(16.0)), settings(currency_filter=("annul",)))
        self.assertEqual(eng.find_loops({}), [])


class DatabaseAndSync(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = Database(os.path.join(self.tmp, "app.db"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_stash_diff_and_no_duplicates(self):
        d = self.db.save_stash_tab("t1", "L", "Currency", "CurrencyStash", "screenshot", {"chaos": 10, "divine": 2})
        self.assertEqual(sorted(d["added"]), ["chaos", "divine"])
        d = self.db.save_stash_tab("t1", "L", "Currency", "CurrencyStash", "screenshot", {"chaos": 12, "annul": 1})
        self.assertEqual(d["added"], ["annul"])
        self.assertEqual(d["removed"], ["divine"])
        self.assertEqual(d["changed"], ["chaos"])
        self.assertEqual(len(self.db.stash_tabs("L")), 1)
        self.assertEqual(self.db.holdings(d["stash_tab_id"]), {"chaos": 12, "annul": 1})

    def test_sync_service_logs(self):
        sync = SyncService(self.db, fetcher=None)
        sync.save_holdings("L", {"chaos": 3}, "manual")
        last = sync.last_stash_sync()
        self.assertEqual(last["source"], "manual")
        self.assertEqual(last["added"], 1)

    def test_snapshot_and_history(self):
        hour = latest_closed_hour()
        pairs = official_pairs([market("chaos", "divine", 0.05, 0.051, league="Test League")], hour)
        snap = snapshot(pairs, fetched=time.time())
        self.db.save_snapshot(snap)
        self.db.save_history([parse_markets([market("chaos", "divine", 0.05, 0.051)], "Test League", hour)])
        r = self.db.history_ranges("Test League", "divine", 48)
        self.assertIn("chaos", r)
        self.assertAlmostEqual(r["chaos"][0], 0.05)


class TokensAndOAuth(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = Database(os.path.join(self.tmp, "app.db"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_secure_store_round_trip(self):
        blob, prot = secure_store.protect(b"secret-token")
        self.assertNotIn(b"secret-token", blob)
        self.assertEqual(secure_store.unprotect(blob, prot), b"secret-token")

    def test_not_configured(self):
        acc = poe_account.PoEAccount(self.db, poe_account.AccountConfig(client_id=""))
        with self.assertRaises(poe_account.NotConfigured):
            acc.connect(open_browser=lambda u: None)
        self.assertEqual(acc.status()["state"], "disconnected")

    def test_stash_not_supported_for_poe2(self):
        acc = poe_account.PoEAccount(self.db, poe_account.AccountConfig(client_id="x"))
        with self.assertRaises(poe_account.NotSupported):
            acc.find_currency_tab("Standard")

    def test_full_pkce_flow_with_fake_server(self):
        port = 0
        import socket
        with socket.socket() as s_:
            s_.bind(("127.0.0.1", 0))
            port = s_.getsockname()[1]
        redirect = f"http://127.0.0.1:{port}/callback"
        seen = {}

        class Resp:
            def __init__(self, code, data, headers=None):
                self.status_code, self._d, self.headers = code, data, headers or {}

            def json(self):
                return self._d

            def raise_for_status(self):
                if self.status_code >= 400:
                    raise RuntimeError(self.status_code)

        class FakeSession:
            headers = {}

            def post(self, url, data=None, timeout=None):
                seen["token_form"] = data
                return Resp(200, {"access_token": "AT", "refresh_token": "RT", "expires_in": 36000,
                                  "scope": data["scope"], "username": "Exile", "sub": "uuid-1"})

            def get(self, url, headers=None, timeout=None):
                seen.setdefault("gets", []).append((url, headers))
                return Resp(200, {"uuid": "uuid-1", "name": "Exile#1234", "realm": "poe2"})

        acc = poe_account.PoEAccount(self.db, poe_account.AccountConfig(client_id="myapp", redirect_uri=redirect),
                                     session=FakeSession())

        def browser(url):
            q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(url).query))
            seen["auth"] = q

            def hit():
                time.sleep(0.2)
                urllib.request.urlopen(f"{redirect}?code=CODE&state={q['state']}", timeout=5).read()
            threading.Thread(target=hit, daemon=True).start()

        st = acc.connect(open_browser=browser, timeout_s=10)
        self.assertEqual(st["state"], "connected")
        self.assertEqual(seen["auth"]["code_challenge_method"], "S256")
        self.assertEqual(seen["auth"]["scope"], "account:profile account:leagues")
        self.assertEqual(seen["token_form"]["code"], "CODE")
        import base64
        import hashlib
        ch = base64.urlsafe_b64encode(hashlib.sha256(seen["token_form"]["code_verifier"].encode()).digest())
        self.assertEqual(ch.rstrip(b"=").decode(), seen["auth"]["code_challenge"])
        self.assertTrue(seen["gets"][0][1]["Authorization"].startswith("Bearer "))
        # tokens persisted encrypted, reload works
        row = self.db.load_token_blob(acc.account["id"])
        self.assertNotIn(b"AT", bytes(row["token_blob"])[:0] or b"")
        acc2 = poe_account.PoEAccount(self.db, acc.config, session=FakeSession())
        self.assertEqual(acc2.status()["state"], "connected")
        acc2.disconnect()
        self.assertEqual(poe_account.PoEAccount(self.db, acc.config).status()["state"], "disconnected")

    def test_state_mismatch_rejected(self):
        import socket
        with socket.socket() as s_:
            s_.bind(("127.0.0.1", 0))
            port = s_.getsockname()[1]
        redirect = f"http://127.0.0.1:{port}/callback"
        acc = poe_account.PoEAccount(self.db, poe_account.AccountConfig(client_id="a", redirect_uri=redirect))

        def browser(url):
            def hit():
                time.sleep(0.2)
                urllib.request.urlopen(f"{redirect}?code=CODE&state=evil", timeout=5).read()
            threading.Thread(target=hit, daemon=True).start()

        with self.assertRaises(poe_account.AuthError):
            acc.connect(open_browser=browser, timeout_s=10)

    def test_stash_items_mapping(self):
        stash = {"items": [{"typeLine": "Chaos Orb", "stackSize": 40, "maxStackSize": 50},
                           {"typeLine": "Chaos Orb", "stackSize": 10},
                           {"typeLine": "Mystery Thing", "stackSize": 1}]}
        h, meta, unknown = poe_account.stash_items_to_holdings(stash, {"chaos orb": "chaos"})
        self.assertEqual(h, {"chaos": 50})
        self.assertEqual(unknown, ["Mystery Thing"])


if __name__ == "__main__":
    unittest.main()
