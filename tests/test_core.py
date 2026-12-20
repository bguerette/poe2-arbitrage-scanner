"""Core tests for the PoE2 arbitrage scanner.

Run from the project folder:
    python -m unittest discover -s tests -v
"""
import math
import os
import shutil
import sys
import tempfile
import unittest

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

# These tests never touch the network. If `requests` is not installed yet,
# provide a tiny stand-in so api_fetcher still imports.
try:
    import requests  # noqa: F401
except ImportError:
    import types

    _req = types.ModuleType("requests")

    class _StubSession:
        def __init__(self):
            self.headers = {}

        def get(self, *a, **k):
            raise ConnectionError("requests not installed (test stub)")

    _req.Session = _StubSession
    sys.modules["requests"] = _req

from api_fetcher import (  # noqa: E402
    CORE_IDS,
    CooldownActive,
    MarketFetcher,
    MarketSnapshot,
    build_mock_snapshot,
)
from arbitrage_engine import (  # noqa: E402
    ArbitrageEngine,
    EngineSettings,
    consolidate,
)

EPS = 1e-9


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def make_settings(**overrides):
    kw = dict(
        min_roi_pct=2.0,
        min_volume=20.0,
        spread_pct=1.0,
        top_n=25,
        include_2way=True,
        include_3way=True,
        include_nway=True,
        gold_enabled=False,
        liquidity_share_pct=5.0,
        cap_mode="stock",
    )
    kw.update(overrides)
    return EngineSettings(**kw)


def loop_nodes(loop):
    return {e.src for e in loop.edges}


def find_loop(loops, kind, nodes):
    for lp in loops:
        if lp.kind == kind and loop_nodes(lp) == set(nodes):
            return lp
    return None


def simulate(edges, start_qty):
    """Floor-simulate a loop: each step gives the entire previous output."""
    qty = start_qty
    for e in edges:
        qty = math.floor(qty * e.rate + EPS)
    return qty


def describe(loops):
    return [(lp.kind, sorted(loop_nodes(lp)), round(lp.roi_pct, 3)) for lp in loops]


class EngineTestBase(unittest.TestCase):
    def setUp(self):
        self.snap = build_mock_snapshot(seed=1)

    def loops(self, inventory=None, **overrides):
        eng = ArbitrageEngine(self.snap, make_settings(**overrides))
        return eng, eng.find_loops(inventory if inventory is not None else {})

    def assertChain(self, plan, edges=None):
        """Plan quantities are integers and chain step-to-step."""
        self.assertIsNotNone(plan)
        self.assertGreater(len(plan.steps), 0)
        self.assertEqual(plan.steps[0].give_qty, plan.start_qty)
        for i, st in enumerate(plan.steps):
            for q in (st.give_qty, st.get_qty):
                self.assertIsInstance(q, int, f"step {i} quantity {q!r} is not an int")
            if i + 1 < len(plan.steps):
                self.assertEqual(st.get_qty, plan.steps[i + 1].give_qty, f"step {i} -> {i + 1} broken")
                self.assertEqual(st.get_id, plan.steps[i + 1].give_id)
            if edges is not None:
                e = edges[i]
                self.assertEqual(st.give_id, e.src)
                self.assertEqual(st.get_id, e.dst)
                self.assertEqual(st.get_qty, math.floor(st.give_qty * e.rate + EPS), f"step {i} rounding")
        self.assertEqual(plan.steps[-1].get_qty, plan.end_qty)
        self.assertEqual(plan.steps[-1].get_id, plan.steps[0].give_id)
        self.assertEqual(plan.profit_qty, plan.end_qty - plan.start_qty)


# --------------------------------------------------------------------------- #
# mock snapshot
# --------------------------------------------------------------------------- #
class TestMockSnapshot(unittest.TestCase):
    def test_core_currencies_present(self):
        snap = build_mock_snapshot(seed=1)
        for cid in CORE_IDS:
            self.assertIn(cid, snap.currencies)
        self.assertEqual(snap.source, "mock")
        self.assertTrue(snap.is_mock)
        self.assertGreater(len(snap.pairs), 0)

    def test_value_in_round_trip(self):
        snap = build_mock_snapshot(seed=1)
        self.assertAlmostEqual(snap.value_in("divine", "divine"), 1.0)
        for a in ("chaos", "exalted", "annul", "regal"):
            for b in CORE_IDS:
                fwd, back = snap.value_in(a, b), snap.value_in(b, a)
                self.assertIsNotNone(fwd)
                self.assertAlmostEqual(fwd * back, 1.0, places=9)
        self.assertIsNone(snap.value_in("nope", "divine"))

    def test_deterministic_with_seed(self):
        a, b = build_mock_snapshot(seed=1), build_mock_snapshot(seed=1)
        self.assertEqual(a.to_dict()["currencies"], b.to_dict()["currencies"])
        self.assertEqual(a.to_dict()["pairs"], b.to_dict()["pairs"])

    def test_dict_round_trip(self):
        snap = build_mock_snapshot(seed=1)
        back = MarketSnapshot.from_dict(snap.to_dict())
        self.assertEqual(back.to_dict(), snap.to_dict())
        self.assertEqual(back.currencies["chaos"].value, snap.currencies["chaos"].value)


# --------------------------------------------------------------------------- #
# loop discovery
# --------------------------------------------------------------------------- #
class TestFindLoops(EngineTestBase):
    def test_finds_chaos_exalted_divine_triangle(self):
        _, loops = self.loops()
        self.assertIsNotNone(
            find_loop(loops, "3-Way", {"chaos", "exalted", "divine"}), describe(loops)
        )

    def test_finds_annul_chaos_divine_triangle(self):
        _, loops = self.loops()
        self.assertIsNotNone(find_loop(loops, "3-Way", {"annul", "chaos", "divine"}), describe(loops))

    def test_finds_regal_chaos_two_way(self):
        _, loops = self.loops()
        self.assertIsNotNone(find_loop(loops, "2-Way", {"regal", "chaos"}), describe(loops))

    def test_all_loops_meet_min_roi(self):
        _, loops = self.loops()
        self.assertGreater(len(loops), 0)
        for lp in loops:
            self.assertGreaterEqual(lp.roi_pct, 2.0 - 1e-9, (lp.kind, lp.path))

    def test_loop_basic_shape(self):
        _, loops = self.loops()
        for lp in loops:
            n = len(lp.edges)
            if lp.kind == "2-Way":
                self.assertEqual(n, 2)
            elif lp.kind == "3-Way":
                self.assertEqual(n, 3)
            # edges form a closed cycle starting at loop.start
            self.assertEqual(lp.edges[0].src, lp.start)
            self.assertEqual(lp.edges[-1].dst, lp.start)
            for a, b in zip(lp.edges, lp.edges[1:]):
                self.assertEqual(a.dst, b.src)
            prod = 1.0
            for e in lp.edges:
                prod *= e.rate
            self.assertAlmostEqual(lp.multiplier, prod, places=9)
            self.assertTrue(lp.key)
        keys = [lp.key for lp in loops]
        self.assertEqual(len(keys), len(set(keys)), "duplicate loops (rotations not deduped?)")

    def test_high_min_roi_yields_none(self):
        _, loops = self.loops(min_roi_pct=50.0)
        self.assertEqual(loops, [], describe(loops))

    def test_big_spread_kills_loops(self):
        _, loops = self.loops(spread_pct=10.0)
        self.assertEqual(loops, [], describe(loops))

    def test_disable_kinds(self):
        _, loops = self.loops(include_3way=False, include_nway=False)
        self.assertTrue(all(lp.kind == "2-Way" for lp in loops), describe(loops))
        self.assertIsNotNone(find_loop(loops, "2-Way", {"regal", "chaos"}))


# --------------------------------------------------------------------------- #
# clean plan
# --------------------------------------------------------------------------- #
class TestCleanPlan(EngineTestBase):
    def test_clean_plan_invariants(self):
        _, loops = self.loops()
        checked = 0
        for lp in loops:
            plan = lp.clean
            if plan is None:
                continue
            checked += 1
            with self.subTest(loop=lp.path):
                self.assertChain(plan, lp.edges)
                self.assertGreater(plan.end_qty, plan.start_qty)
                self.assertGreaterEqual(plan.start_qty, 1)
                self.assertEqual(simulate(lp.edges, plan.start_qty), plan.end_qty)
                # no smaller integer start works
                for s in range(1, plan.start_qty):
                    self.assertLessEqual(
                        simulate(lp.edges, s), s, f"start {s} < {plan.start_qty} already profits"
                    )
        self.assertGreater(checked, 0, "no loop had a clean plan")

    def test_known_loops_have_clean_plans(self):
        _, loops = self.loops()
        for kind, nodes in (("3-Way", {"chaos", "exalted", "divine"}), ("3-Way", {"annul", "chaos", "divine"})):
            lp = find_loop(loops, kind, nodes)
            self.assertIsNotNone(lp)
            self.assertIsNotNone(lp.clean, f"{nodes} has no clean plan")


# --------------------------------------------------------------------------- #
# capped plan
# --------------------------------------------------------------------------- #
class TestCappedPlan(EngineTestBase):
    def _pick_loop(self):
        _, loops = self.loops(liquidity_share_pct=0.0)
        lp = find_loop(loops, "3-Way", {"chaos", "exalted", "divine"})
        if lp is None or lp.clean is None:
            lp = next((x for x in loops if x.clean is not None), None)
        self.assertIsNotNone(lp, "no loop with a clean plan")
        return lp

    def test_capped_scales_by_stock(self):
        base = self._pick_loop()
        start, cq = base.start, base.clean.start_qty
        extra = min(3, cq - 1)  # remainder that must not buy an extra round
        inventory = {start: cq * 7 + extra}
        _, loops = self.loops(inventory=inventory, liquidity_share_pct=0.0)
        lp = next((x for x in loops if x.key == base.key), None)
        self.assertIsNotNone(lp, "loop disappeared when inventory was supplied")
        self.assertEqual(lp.start, start, "engine re-rooted the loop; test assumption broken")
        clean, capped = lp.clean, lp.capped
        self.assertIsNotNone(capped, f"capped None, note={lp.capped_note!r}")
        self.assertEqual(capped.start_qty, 7 * clean.start_qty)
        self.assertEqual(capped.profit_qty, 7 * clean.profit_qty)
        self.assertEqual(capped.end_qty, 7 * clean.end_qty)
        self.assertEqual(len(capped.steps), len(clean.steps))
        for cs, ks in zip(clean.steps, capped.steps):
            self.assertEqual(ks.give_qty, 7 * cs.give_qty)
            self.assertEqual(ks.get_qty, 7 * cs.get_qty)
        self.assertChain(capped)

    def test_zero_stock_capped_none(self):
        base = self._pick_loop()
        _, loops = self.loops(inventory={}, liquidity_share_pct=0.0)
        lp = next((x for x in loops if x.key == base.key), None)
        self.assertIsNotNone(lp)
        self.assertIsNone(lp.capped)
        self.assertTrue(lp.capped_note, "capped_note should explain why there is no capped plan")


# --------------------------------------------------------------------------- #
# custom plan
# --------------------------------------------------------------------------- #
class TestCustomPlan(EngineTestBase):
    def test_custom_plan_1000(self):
        eng, loops = self.loops()
        self.assertGreater(len(loops), 0)
        planned = 0
        for lp in loops:
            with self.subTest(loop=lp.path):
                plan = eng.custom_plan(lp, 1000)
                if plan is None:
                    # only acceptable when some step floors to zero (e.g. buying a Mirror)
                    qty, hit_zero = 1000, False
                    for e in lp.edges:
                        qty = math.floor(qty * e.rate + EPS)
                        hit_zero = hit_zero or qty <= 0
                    self.assertTrue(hit_zero, "custom_plan returned None for a feasible quantity")
                    continue
                planned += 1
                self.assertEqual(plan.start_qty, 1000)
                self.assertChain(plan, lp.edges)
        self.assertGreater(planned, 0)

    def test_custom_plan_zero(self):
        eng, loops = self.loops()
        self.assertIsNone(eng.custom_plan(loops[0], 0))


# --------------------------------------------------------------------------- #
# consolidate
# --------------------------------------------------------------------------- #
class TestConsolidate(unittest.TestCase):
    def setUp(self):
        self.snap = build_mock_snapshot(seed=1)

    def test_manual_math(self):
        totals, unknown = consolidate({"divine": 2, "chaos": 45}, self.snap)
        self.assertFalse(unknown)
        div = 2 + 45 * self.snap.value_in("chaos", "divine")
        self.assertAlmostEqual(totals["divine"], div, places=6)
        self.assertAlmostEqual(totals["chaos"], div * self.snap.value_in("divine", "chaos"), places=4)
        self.assertAlmostEqual(totals["exalted"], div * self.snap.value_in("divine", "exalted"), places=3)

    def test_unknown_reported(self):
        totals, unknown = consolidate({"chaos": 10, "not-a-real-orb": 5}, self.snap)
        self.assertIn("not-a-real-orb", list(unknown))
        self.assertAlmostEqual(totals["chaos"], 10.0, places=6)


# --------------------------------------------------------------------------- #
# gold
# --------------------------------------------------------------------------- #
class TestGold(EngineTestBase):
    def test_gold_costs(self):
        _, loops = self.loops(gold_enabled=True, gold_per_trade=1000, gold_per_exalt=100)
        checked = 0
        for lp in loops:
            plan = lp.clean
            if plan is None:
                continue
            checked += 1
            with self.subTest(loop=lp.path):
                self.assertAlmostEqual(plan.gold, len(plan.steps) * 1000, places=6)
                self.assertAlmostEqual(plan.gold_ex, plan.gold / 100.0, places=6)
                self.assertAlmostEqual(plan.net_ex, plan.profit_ex - plan.gold / 100.0, places=6)
        self.assertGreater(checked, 0)

    def test_gold_disabled_is_free(self):
        _, loops = self.loops()
        for lp in loops:
            if lp.clean is not None:
                self.assertEqual(lp.clean.gold, 0)
                self.assertAlmostEqual(lp.clean.net_ex, lp.clean.profit_ex, places=9)


# --------------------------------------------------------------------------- #
# MarketFetcher cooldown / fallback
# --------------------------------------------------------------------------- #
class TestFetcherCooldown(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="poe2arb_test_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_fallback_then_cooldown(self):
        f = MarketFetcher(cache_dir=self.tmp, cooldown_s=120)

        def boom(league, progress, notes):
            raise ConnectionError("offline (test)")

        f._fetch_live = boom
        snap = f.refresh("Standard")
        self.assertTrue(snap.is_mock)
        self.assertTrue(snap.notes)
        self.assertTrue(any("offline (test)" in n for n in snap.notes), snap.notes)
        self.assertGreater(f.cooldown_remaining(), 0)
        with self.assertRaises(CooldownActive) as cm:
            f.refresh("Standard")
        self.assertGreater(cm.exception.remaining, 0)

    def test_cache_preferred_over_mock(self):
        f = MarketFetcher(cache_dir=self.tmp, cooldown_s=0)
        f._save_cache(build_mock_snapshot("Standard", seed=1))

        def boom(league, progress, notes):
            raise ConnectionError("offline (test)")

        f._fetch_live = boom
        snap = f.refresh("Standard")
        self.assertEqual(snap.source, "cache")


# --------------------------------------------------------------------------- #
# stash scanner (optional module)
# --------------------------------------------------------------------------- #
try:
    import stash_scanner  # noqa: E402
    _SCANNER_ERR = None
except Exception as exc:  # missing module or missing optional deps
    stash_scanner = None
    _SCANNER_ERR = exc

try:
    from PIL import Image  # noqa: E402
except Exception:
    Image = None


@unittest.skipIf(stash_scanner is None, f"stash_scanner unavailable: {_SCANNER_ERR}")
@unittest.skipIf(Image is None, "Pillow not installed")
class TestStashScanner(unittest.TestCase):
    def test_scan_blank_image(self):
        cls = getattr(stash_scanner, "StashScanner", None)
        if cls is None:
            self.skipTest("no StashScanner class")
        try:
            scanner = cls()
        except TypeError as exc:
            self.skipTest(f"StashScanner needs constructor args: {exc}")
        img = Image.new("RGB", (800, 600), (0, 0, 0))
        result = scanner.scan(img)
        self.assertIsInstance(result, tuple)
        self.assertEqual(len(result), 2)
        self.assertIsInstance(result[0], list)
        self.assertIsInstance(result[1], list)


if __name__ == "__main__":
    unittest.main()
