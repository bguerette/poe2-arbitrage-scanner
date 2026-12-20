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

import time

CORE_IDS = ("divine", "exalted", "chaos")
_SOURCE_RANK = {"official": 3, "pair": 2, "mock": 2, "index": 1}
# How much each data source is trusted when scoring confidence (0..1).
_SOURCE_TRUST = {"official": 1.0, "pair": 0.75, "mock": 0.5, "index": 0.3}
SOURCE_LABELS = {
    "official": "Official GGG exchange (hourly, worst observed price)",
    "pair": "Community: poe.ninja direct pair (recent average)",
    "index": "Estimated: poe.ninja index-implied rate",
    "mock": "DEMO data (not real prices)",
}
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
    # -- data quality ---------------------------------------------------------
    source_mode: str = "best"         # "best" (official preferred) | "official" | "community"
    max_age_min: float = 240.0        # reject quotes older than this (0 = off)
    max_roi_pct: float = 60.0         # loops above this are treated as bad data (0 = off)
    friction_pct: float = 0.0         # extra cost per trade on every hop (slippage)
    min_net_profit_ex: float = 0.0    # hide loops whose best plan nets less (Exalted)
    min_liquidity: float = 0.0        # hide loops whose thinnest hop trades less (Div value)
    currency_filter: tuple = ()       # only loops that touch one of these ids
    now: float = 0.0                  # clock override for tests (0 = time.time())


@dataclass
class Edge:
    src: str
    dst: str
    raw_rate: float
    rate: float          # net rate after spread haircut and friction
    volume: float
    source: str
    best_rate: float = 0.0     # best rate seen (official band)
    depth: float = 0.0         # stock of dst on the book (0 = unknown)
    observed_at: float = 0.0   # when the rate was observed
    gross_rate: float = 0.0    # quoted rate before spread haircut and friction

    @property
    def spread_pct(self) -> float:
        if self.best_rate > 0 and self.raw_rate > 0:
            return max(0.0, (1.0 - self.raw_rate / self.best_rate) * 100.0)
        return 0.0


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
    gross_end_qty: int = 0        # end quantity at gross (pre-friction) rates
    gross_profit_ex: float = 0.0
    cost_ex: float = 0.0          # friction + gold, valued in Exalted
    start_ex: float = 0.0         # value of the starting investment (Exalted)

    @property
    def roi_pct(self) -> float:
        return (self.net_ex / self.start_ex * 100.0) if self.start_ex > 0 else 0.0


@dataclass
class ArbLoop:
    kind: str                     # "2-Way" | "3-Way" | "N-Way"
    edges: list                   # list[Edge]
    multiplier: float
    clean: Optional[LoopPlan] = None
    capped: Optional[LoopPlan] = None
    capped_note: str = ""
    gross_multiplier: float = 0.0
    confidence: float = 0.0
    status: str = ""              # "affordable" | "needs currency" | "thin liquidity" | "unprofitable"
    need_qty: int = 0             # extra start currency needed for the minimum plan
    observed_at: float = 0.0      # oldest quote in the loop

    @property
    def confidence_label(self) -> str:
        if self.confidence >= 0.7:
            return "High"
        if self.confidence >= 0.4:
            return "Medium"
        return "Low"

    @property
    def sources(self) -> list:
        return sorted({e.source for e in self.edges})

    @property
    def min_depth(self) -> float:
        d = [e.depth for e in self.edges if e.depth > 0]
        return min(d) if d else 0.0

    def remaining_after(self, inventory: dict, plan: Optional["LoopPlan"] = None) -> dict:
        """Holdings after running `plan` (default: capped, else clean) once."""
        plan = plan or self.capped or self.clean
        inv = {k: int(v or 0) for k, v in (inventory or {}).items()}
        if plan is None:
            return inv
        for s in plan.steps:
            inv[s.give_id] = inv.get(s.give_id, 0) - s.give_qty
            inv[s.get_id] = inv.get(s.get_id, 0) + s.get_qty
        return inv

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
        self.friction = max(0.0, min(0.99, float(self.settings.friction_pct) / 100.0))
        self.now = float(self.settings.now or time.time())
        self.rejected: dict = defaultdict(int)   # reason -> count (shown in the UI)
        self.graph: dict = self._build_graph()
        self.nodes: list = self._pick_nodes()

    # -- graph ---------------------------------------------------------------
    def _allowed_source(self, source: str) -> bool:
        mode = self.settings.source_mode
        if mode == "official":
            return source == "official"
        if mode == "community":
            return source != "official"
        return True

    def _build_graph(self) -> dict:
        """One edge per direction; one data source per currency pair.

        Mixing sources inside one pair (e.g. official A->B with a poe.ninja
        average for B->A) would invent round-trip profits, so for every
        unordered pair only quotes from its most trusted source are kept.
        """
        cur = self.snap.currencies
        st = self.settings
        snap_time = float(getattr(self.snap, "fetched_at", 0) or 0)
        offers = []  # (src, dst, raw, volume, source, explicit, best, depth, observed)

        def offer(src, dst, raw, volume, source, explicit, best=0.0, depth=0.0, observed=0.0):
            if src == dst or src not in cur or dst not in cur or not _finite_pos(raw):
                self.rejected["incomplete quote"] += 1
                return
            if not self._allowed_source(source):
                return
            try:
                volume = float(volume or 0.0)
            except (TypeError, ValueError):
                volume = 0.0
            if not math.isfinite(volume):
                volume = 0.0
            offers.append((src, dst, raw, volume, source, explicit,
                           best if _finite_pos(best) else 0.0,
                           depth if _finite_pos(depth) else 0.0,
                           observed or snap_time))

        for p in self.snap.pairs:
            try:
                rate = float(p.rate)
            except (TypeError, ValueError):
                self.rejected["incomplete quote"] += 1
                continue
            if not _finite_pos(rate):
                self.rejected["incomplete quote"] += 1
                continue
            best_r = float(getattr(p, "best_rate", 0) or 0)
            depth = float(getattr(p, "depth", 0) or 0)
            obs = float(getattr(p, "observed_at", 0) or 0)
            offer(p.base, p.quote, rate, p.volume, p.source, bool(p.explicit), best_r, depth, obs)
            if p.source != "official":   # official data already lists both directions
                offer(p.quote, p.base, 1.0 / rate, p.volume, p.source, False, 0.0, 0.0, obs)

        # most trusted source per unordered pair
        pair_rank: dict = {}
        for o in offers:
            k = frozenset((o[0], o[1]))
            pair_rank[k] = max(pair_rank.get(k, 0), _SOURCE_RANK.get(o[4], 0))

        max_age = float(st.max_age_min or 0) * 60.0
        best: dict = {}  # (src, dst) -> (priority, Edge)
        for src, dst, raw, volume, source, explicit, best_r, depth, obs in offers:
            if _SOURCE_RANK.get(source, 0) != pair_rank[frozenset((src, dst))]:
                continue
            if max_age > 0 and obs > 0 and self.now - obs > max_age:
                self.rejected["stale price"] += 1
                continue
            prio = (1 if explicit else 0, -raw)   # explicit first, then the LOWER (conservative) rate
            old = best.get((src, dst))
            if old is None or prio > old[0]:
                haircut = 0.0 if source == "official" else self.spread  # official is already worst-case
                net = raw * (1.0 - haircut) * (1.0 - self.friction)
                edge = Edge(src, dst, raw, net, volume, source, best_r, depth, obs, raw)
                best[(src, dst)] = (prio, edge)

        graph: dict = defaultdict(dict)
        for (src, dst), (_, edge) in best.items():
            if edge.volume < st.min_volume:
                self.rejected["low volume"] += 1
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
        g = 1.0
        for e in edges:
            g *= e.gross_rate or e.rate
        lp = ArbLoop(kind, edges, m, gross_multiplier=g)
        lp.observed_at = min((e.observed_at for e in edges if e.observed_at), default=0.0)
        return lp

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

    def _make_plan(self, steps: list, limited_by: str = "", edges: Optional[list] = None) -> LoopPlan:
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
        # gross = same start quantity at pre-friction rates (whole units)
        gross_end = start_qty
        if edges:
            q = start_qty
            for e in edges:
                q = int(math.floor(q * (e.gross_rate or e.rate) + 1e-9))
            gross_end = max(q, end_qty)
        else:
            gross_end = end_qty
        gross_profit_ex = (gross_end - start_qty) * v_ex if v_ex is not None else 0.0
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
            gross_end_qty=gross_end,
            gross_profit_ex=gross_profit_ex,
            cost_ex=max(0.0, gross_profit_ex - profit_ex) + gold_ex,
            start_ex=start_qty * v_ex if v_ex is not None else 0.0,
        )

    def _clean_plan(self, loop: ArbLoop) -> Optional[LoopPlan]:
        m = loop.multiplier
        if not (m > 1.0) or not math.isfinite(m):
            return None
        s0 = max(1, int(math.ceil(1.0 / (m - 1.0) - 1e-9)))
        for s in range(s0, s0 + max(1, int(self.settings.max_clean_iters))):
            steps = self._simulate(loop.edges, s)
            if steps and steps[-1].get_qty > s:
                return self._make_plan(steps, "", loop.edges)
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
        for s, e in zip(clean.steps, loop.edges):
            if e.depth > 0 and s.get_qty > 0:  # can't receive more than the book holds
                lim = int(math.floor(e.depth / s.get_qty + 1e-9))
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
        loop.capped = self._make_plan(steps, limited_by, loop.edges)
        loop.capped_note = ""

    # -- public API -------------------------------------------------------------
    def _confidence(self, loop: ArbLoop) -> float:
        scores = []
        for e in loop.edges:
            trust = _SOURCE_TRUST.get(e.source, 0.3)
            age_h = max(0.0, (self.now - e.observed_at) / 3600.0) if e.observed_at else 1.0
            age_f = 1.0 if age_h <= 2 else max(0.3, 1.0 - (age_h - 2) * 0.1)
            vol_f = min(1.0, 0.4 + 0.6 * math.log10(1 + e.volume) / 3.0) if e.volume > 0 else 0.3
            spr_f = 1.0 if e.spread_pct <= 5 else max(0.4, 1.0 - (e.spread_pct - 5) / 50.0)
            scores.append(trust * age_f * vol_f * spr_f)
        if not scores:
            return 0.0
        conf = min(scores)
        if len({e.source for e in loop.edges}) > 1:
            conf *= 0.8   # different sources cover different time windows
        return conf

    def _classify(self, loop: ArbLoop, inventory: dict) -> None:
        if loop.clean is None or loop.clean.net_ex <= 0:
            loop.status = "unprofitable"
            return
        have = self._available(loop.start, inventory)
        if loop.capped is not None:
            loop.status = "affordable"
        elif loop.capped_note == "pair liquidity too thin":
            loop.status = "thin liquidity"
        else:
            loop.status = "needs currency"
            loop.need_qty = max(0, loop.clean.start_qty - have)
        if loop.status == "affordable" and self.settings.min_liquidity > 0 \
                and loop.min_volume < self.settings.min_liquidity:
            loop.status = "thin liquidity"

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

        wanted = set(st.currency_filter or ())
        loops = []
        seen: set = set()
        for lp in candidates:
            if lp.roi_pct < st.min_roi_pct:
                continue
            if st.max_roi_pct and lp.roi_pct > st.max_roi_pct:
                self.rejected["unrealistic ratio"] += 1
                continue
            norm = _normalize_cycle([e.src for e in lp.edges])
            if norm in seen:
                continue
            seen.add(norm)
            if wanted and not wanted.intersection(norm):
                continue
            self._rotate(lp, inventory)
            lp.clean = self._clean_plan(lp)
            if lp.clean is None:
                self.rejected["rounding removes profit"] += 1
                continue
            if lp.clean.net_ex <= 0:
                self.rejected["fees remove profit"] += 1
                continue
            self._capped_plan(lp, inventory)
            best_net = (lp.capped or lp.clean).net_ex
            if st.min_net_profit_ex > 0 and best_net < st.min_net_profit_ex:
                continue
            lp.confidence = self._confidence(lp)
            self._classify(lp, inventory)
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
        return self._make_plan(steps, "custom", loop.edges)
