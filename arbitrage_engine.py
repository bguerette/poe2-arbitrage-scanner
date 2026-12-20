"""
arbitrage_engine.py - Finds currency-exchange arbitrage loops in a MarketSnapshot.

Approach
--------
1. Graph.  Every PairRate (base -> quote at `rate`) yields two directed edges:
   base -> quote at `rate` (explicit as reported) and quote -> base at
   1 / rate (always "inferred").  When several quotes exist for the same
   direction, the most trustworthy one wins: direct pair / mock data beats
   index-implied data, explicit beats inferred, and on a tie the LOWER rate
   is kept (conservative).  Edges whose pair volume is below
   `min_volume` (Divine-value units) are dropped.  Each edge also carries a
   haircut rate = raw_rate * (1 - spread) that models the price you really
   get when you cross the book.

2. Nodes.  Only the `top_n` most traded currencies are searched (plus Divine,
   Exalted and Chaos which are always included when present).

3. Loop search (all on the haircut rates).
   * 2-way: every pair a<->b where both directions exist.
   * 3-way: every triple, in both orientations.
   * N-way (4..6 hops): Bellman-Ford on weights -log(rate).  A negative cycle
     is a profitable loop.  After a cycle is extracted, its first edge is
     banned and the search is rerun, collecting up to 8 distinct cycles.
   Loops with ROI below `min_roi_pct` are discarded.

4. Orientation.  Each loop is rotated so it starts at the currency the user
   holds the most of (by Exalted value), falling back to Exalted, Divine,
   Chaos, then the most traded currency.

5. Whole-number plans.  Real trades are integers, so the loop is simulated
   with floor() at every hop, handing the entire output of one hop into the
   next.  The "clean" plan is the smallest start quantity that still ends with
   more than it started.  The "capped" plan scales the clean plan by the
   largest integer k allowed by the user's stock/capital and by a maximum
   share of each pair's traded volume.

6. Money.  Profit is valued in Exalted Orbs via index prices; optional gold
   fees (per trade + per Divine traded) are converted to Exalted with the
   user's gold-per-Exalt figure and subtracted to give a net result.

Pure standard library only.
"""
from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass
from itertools import combinations
from typing import Optional

CORE_IDS = ("divine", "exalted", "chaos")
_SOURCE_RANK = {"pair": 2, "mock": 2, "index": 1}
_START_PREF = {"exalted": 3, "divine": 2, "chaos": 1}
_MAX_NWAY_CYCLES = 8
_MAX_NWAY_ATTEMPTS = 40
_EPS = 1e-12


# --------------------------------------------------------------------------- #
# Data classes
# --------------------------------------------------------------------------- #
@dataclass
class EngineSettings:
    min_roi_pct: float = 2.0
    min_volume: float = 20.0          # min pair volume (Divine-value units)
    spread_pct: float = 1.0           # haircut per trade applied to every rate
    top_n: int = 25                   # most-traded currencies considered
    include_2way: bool = True
    include_3way: bool = True
    include_nway: bool = True
    gold_enabled: bool = False
    gold_per_trade: float = 0.0
    gold_per_div: float = 0.0         # gold per 1 Divine of value traded
    gold_per_exalt: float = 0.0       # gold worth of 1 Exalted (0 = don't convert)
    liquidity_share_pct: float = 5.0  # max share of a pair's volume per step (0 = off)
    cap_mode: str = "stock"           # "stock" | "capital"
    max_clean_iters: int = 50000


@dataclass
class Edge:
    src: str
    dst: str
    raw_rate: float
    rate: float          # raw_rate * (1 - spread)
    volume: float
    source: str


@dataclass
class TradeStep:
    give_id: str
    give_qty: int
    get_id: str
    get_qty: int


@dataclass
class LoopPlan:
    steps: list
    start_qty: int
    end_qty: int
    profit_qty: int
    profit_ex: float
    gold: float
    gold_ex: float
    net_ex: float
    limited_by: str = ""


@dataclass
class ArbLoop:
    kind: str                     # "2-Way" | "3-Way" | "N-Way"
    edges: list                   # list[Edge]
    multiplier: float
    clean: Optional[LoopPlan] = None
    capped: Optional[LoopPlan] = None
    capped_note: str = ""

    @property
    def start(self) -> str:
        return self.edges[0].src

    @property
    def path(self) -> list:
        return [e.src for e in self.edges] + [self.edges[0].src]

    @property
    def roi_pct(self) -> float:
        return (self.multiplier - 1.0) * 100.0

    @property
    def min_volume(self) -> float:
        return min((e.volume for e in self.edges), default=0.0)

    @property
    def key(self) -> str:
        return "->".join(self.path)

    @property
    def uses_index(self) -> bool:
        return any(e.source == "index" for e in self.edges)


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def consolidate(inventory: dict, snap) -> tuple:
    """Total inventory value expressed in Exalted, Chaos and Divine Orbs."""
    total = 0.0
    unknown = []
    for cid, qty in (inventory or {}).items():
        cur = snap.currencies.get(cid)
        if cur is None:
            unknown.append(cid)
            continue
        try:
            total += float(qty) * float(cur.value)
        except (TypeError, ValueError):
            unknown.append(cid)
    result = {}
    for target in ("exalted", "chaos", "divine"):
        t = snap.currencies.get(target)
        result[target] = (total / t.value) if (t is not None and t.value > 0) else None
    return result, unknown


def _finite_pos(x) -> bool:
    try:
        return math.isfinite(x) and x > 0
    except TypeError:
        return False


def _normalize_cycle(nodes: list) -> tuple:
    """Rotation-normalised tuple (starts at the lexicographically smallest id)."""
    i = min(range(len(nodes)), key=lambda k: nodes[k])
    return tuple(nodes[i:] + nodes[:i])


# --------------------------------------------------------------------------- #
# Engine
# --------------------------------------------------------------------------- #
class ArbitrageEngine:
    def __init__(self, snapshot, settings: Optional[EngineSettings] = None):
        self.snap = snapshot
        self.settings = settings or EngineSettings()
        self.spread = max(0.0, min(0.99, float(self.settings.spread_pct) / 100.0))
        self.graph: dict = self._build_graph()
        self.nodes: list = self._pick_nodes()

    # -- graph ---------------------------------------------------------------
    def _build_graph(self) -> dict:
        cur = self.snap.currencies
        best: dict = {}  # (src, dst) -> (priority_key, Edge)

        def offer(src, dst, raw, volume, source, explicit):
            if src == dst or src not in cur or dst not in cur or not _finite_pos(raw):
                return
            try:
                volume = float(volume or 0.0)
            except (TypeError, ValueError):
                volume = 0.0
            if not math.isfinite(volume):
                volume = 0.0
            prio = (_SOURCE_RANK.get(source, 0), 1 if explicit else 0, -raw)
            old = best.get((src, dst))
            if old is None or prio > old[0]:
                edge = Edge(src, dst, raw, raw * (1.0 - self.spread), volume, source)
                best[(src, dst)] = (prio, edge)

        for p in self.snap.pairs:
            try:
                rate = float(p.rate)
            except (TypeError, ValueError):
                continue
            if not _finite_pos(rate):
                continue
            offer(p.base, p.quote, rate, p.volume, p.source, bool(p.explicit))
            offer(p.quote, p.base, 1.0 / rate, p.volume, p.source, False)

        graph: dict = defaultdict(dict)
        for (src, dst), (_, edge) in best.items():
            if edge.volume < self.settings.min_volume:
                continue
            graph[src][dst] = edge
        return dict(graph)

    def _pick_nodes(self) -> list:
        cur = self.snap.currencies
        ranked = sorted(cur.values(), key=lambda c: c.volume, reverse=True)
        top = [c.id for c in ranked[: max(0, int(self.settings.top_n))]]
        nodes = [c for c in CORE_IDS if c in cur] + top
        return list(dict.fromkeys(nodes))

    def _edge(self, a: str, b: str) -> Optional[Edge]:
        return self.graph.get(a, {}).get(b)

    # -- loop search -----------------------------------------------------------
    def _loop_from_nodes(self, cycle: list, kind: str) -> Optional[ArbLoop]:
        edges = []
        m = 1.0
        for i, a in enumerate(cycle):
            e = self._edge(a, cycle[(i + 1) % len(cycle)])
            if e is None:
                return None
            edges.append(e)
            m *= e.rate
        if not math.isfinite(m):
            return None
        return ArbLoop(kind, edges, m)

    def _find_2way(self) -> list:
        out = []
        for a, b in combinations(self.nodes, 2):
            lp = self._loop_from_nodes([a, b], "2-Way")
            if lp:
                out.append(lp)
        return out

    def _find_3way(self) -> list:
        out = []
        for a, b, c in combinations(self.nodes, 3):
            for cyc in ([a, b, c], [a, c, b]):
                lp = self._loop_from_nodes(cyc, "3-Way")
                if lp:
                    out.append(lp)
        return out

    def _find_nway(self) -> list:
        nodes = self.nodes
        node_set = set(nodes)
        n = len(nodes)
        if n < 4:
            return []
        all_edges = []
        for a in nodes:
            for b, e in self.graph.get(a, {}).items():
                if b in node_set and e.rate > 0:
                    all_edges.append((a, b, -math.log(e.rate)))

        banned: set = set()
        seen: set = set()
        found = []
        for _ in range(_MAX_NWAY_ATTEMPTS):
            if len(found) >= _MAX_NWAY_CYCLES:
                break
            edges = [t for t in all_edges if (t[0], t[1]) not in banned]
            dist = {v: 0.0 for v in nodes}
            pred = {v: None for v in nodes}
            x = None
            for it in range(n):
                x = None
                for a, b, w in edges:
                    nd = dist[a] + w
                    if nd < dist[b] - _EPS:
                        dist[b] = nd
                        pred[b] = a
                        x = b
                if x is None:
                    break
            if x is None:
                break  # no negative cycle left
            # walk back n times to land inside the cycle
            y = x
            for _ in range(n):
                y = pred[y]
                if y is None:
                    break
            if y is None:
                break
            cycle = [y]
            cur = pred[y]
            guard = 0
            while cur is not None and cur != y and guard <= n:
                cycle.append(cur)
                cur = pred[cur]
                guard += 1
            if cur != y:
                break
            cycle.reverse()  # forward order: cycle[i] -> cycle[i+1]
            # ban the cycle's first edge before the next run
            banned.add((cycle[0], cycle[1 % len(cycle)]))
            if not (4 <= len(cycle) <= 6) or len(set(cycle)) != len(cycle):
                continue
            norm = _normalize_cycle(cycle)
            if norm in seen:
                continue
            lp = self._loop_from_nodes(cycle, "N-Way")
            if lp is None or lp.multiplier <= 1.0:
                continue
            seen.add(norm)
            found.append(lp)
        return found

    # -- orientation -----------------------------------------------------------
    def _rotate(self, loop: ArbLoop, inventory: dict) -> ArbLoop:
        def score(i: int):
            cid = loop.edges[i].src
            v_ex = self.snap.value_in(cid, "exalted") or 0.0
            try:
                held = float(inventory.get(cid, 0) or 0) * v_ex
            except (TypeError, ValueError):
                held = 0.0
            c = self.snap.currencies.get(cid)
            return (held, _START_PREF.get(cid, 0), c.volume if c else 0.0)

        best = max(range(len(loop.edges)), key=score)
        if best:
            loop.edges = loop.edges[best:] + loop.edges[:best]
        return loop

    # -- simulation / plans -------------------------------------------------------
    @staticmethod
    def _simulate(edges: list, start_qty: int) -> Optional[list]:
        steps = []
        qty = int(start_qty)
        if qty < 1:
            return None
        for e in edges:
            got = int(math.floor(qty * e.rate + 1e-9))
            if got < 1:
                return None
            steps.append(TradeStep(e.src, qty, e.dst, got))
            qty = got
        return steps

    def _make_plan(self, steps: list, limited_by: str = "") -> LoopPlan:
        snap, st = self.snap, self.settings
        start_qty = steps[0].give_qty
        end_qty = steps[-1].get_qty
        profit_qty = end_qty - start_qty
        v_ex = snap.value_in(steps[0].give_id, "exalted")
        profit_ex = profit_qty * v_ex if v_ex is not None else 0.0
        gold = gold_ex = 0.0
        if st.gold_enabled:
            traded_div = 0.0
            for s in steps:
                vd = snap.value_in(s.give_id, "divine")
                if vd is not None:
                    traded_div += s.give_qty * vd
            gold = len(steps) * float(st.gold_per_trade) + traded_div * float(st.gold_per_div)
            gold_ex = gold / st.gold_per_exalt if st.gold_per_exalt > 0 else 0.0
        return LoopPlan(
            steps=steps,
            start_qty=start_qty,
            end_qty=end_qty,
            profit_qty=profit_qty,
            profit_ex=profit_ex,
            gold=gold,
            gold_ex=gold_ex,
            net_ex=profit_ex - gold_ex,
            limited_by=limited_by,
        )

    def _clean_plan(self, loop: ArbLoop) -> Optional[LoopPlan]:
        m = loop.multiplier
        if not (m > 1.0) or not math.isfinite(m):
            return None
        s0 = max(1, int(math.ceil(1.0 / (m - 1.0) - 1e-9)))
        for s in range(s0, s0 + max(1, int(self.settings.max_clean_iters))):
            steps = self._simulate(loop.edges, s)
            if steps and steps[-1].get_qty > s:
                return self._make_plan(steps, "")
        return None

    def _available(self, start: str, inventory: dict) -> int:
        if self.settings.cap_mode == "capital":
            sv = self.snap.currencies.get(start)
            if sv is None or sv.value <= 0:
                return 0
            total = 0.0
            for cid, qty in inventory.items():
                c = self.snap.currencies.get(cid)
                if c is None:
                    continue
                try:
                    total += float(qty) * c.value
                except (TypeError, ValueError):
                    continue
            return int(math.floor(total / sv.value + 1e-9))
        try:
            return max(0, int(inventory.get(start, 0) or 0))
        except (TypeError, ValueError):
            return 0

    def _capped_plan(self, loop: ArbLoop, inventory: dict) -> None:
        clean = loop.clean
        if clean is None:
            loop.capped = None
            loop.capped_note = "rounding removes profit"
            return
        avail = self._available(loop.start, inventory)
        k_cap = avail // clean.start_qty
        share = max(0.0, float(self.settings.liquidity_share_pct)) / 100.0
        k_liq = None
        if share > 0:
            for s, e in zip(clean.steps, loop.edges):
                c = self.snap.currencies.get(s.give_id)
                if e.volume <= 0 or c is None or c.value <= 0:
                    continue
                lim = int(math.floor(share * e.volume / (s.give_qty * c.value) + 1e-9))
                k_liq = lim if k_liq is None else min(k_liq, lim)
        if k_liq is None or k_cap <= k_liq:
            k, limited_by = k_cap, "capital"
        else:
            k, limited_by = k_liq, "liquidity"
        if k < 1:
            loop.capped = None
            if k_cap < 1:
                loop.capped_note = f"need >= {clean.start_qty} {self.snap.name(loop.start)}"
            else:
                loop.capped_note = "pair liquidity too thin"
            return
        steps = [TradeStep(s.give_id, s.give_qty * k, s.get_id, s.get_qty * k) for s in clean.steps]
        loop.capped = self._make_plan(steps, limited_by)
        loop.capped_note = ""

    # -- public API -------------------------------------------------------------
    def find_loops(self, inventory: Optional[dict] = None) -> list:
        inventory = dict(inventory or {})
        st = self.settings
        candidates = []
        if st.include_2way:
            candidates += self._find_2way()
        if st.include_3way:
            candidates += self._find_3way()
        if st.include_nway:
            candidates += self._find_nway()

        loops = []
        seen: set = set()
        for lp in candidates:
            if lp.roi_pct < st.min_roi_pct:
                continue
            norm = _normalize_cycle([e.src for e in lp.edges])
            if norm in seen:
                continue
            seen.add(norm)
            self._rotate(lp, inventory)
            lp.clean = self._clean_plan(lp)
            self._capped_plan(lp, inventory)
            loops.append(lp)
        loops.sort(key=lambda l: l.roi_pct, reverse=True)
        return loops

    def custom_plan(self, loop: ArbLoop, qty: int) -> Optional[LoopPlan]:
        """Simulate `loop` starting with exactly `qty` units of its start currency."""
        try:
            qty = int(qty)
        except (TypeError, ValueError):
            return None
        if qty < 1 or not loop.edges:
            return None
        steps = self._simulate(loop.edges, qty)
        if not steps:
            return None
        return self._make_plan(steps, "custom")
