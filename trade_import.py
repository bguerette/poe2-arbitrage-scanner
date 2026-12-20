"""
trade_import.py - Import the Currency Stash Tab exported by the bundled
browser extension (browser-extension/).

Why an extension: GGG's official API has no PoE 2 stash endpoint and has said
none is planned for now.  The extension reads the user's PUBLIC stash tabs
from the official trade site inside their own logged-in browser (the same
approach PoeStash uses), so this app never sees a password or session cookie.
The result travels by clipboard (or a saved .json file) as:

    {"format": "poe2-arb-stash/1", "account": ..., "league": ...,
     "fetched_at": unix, "tabs": [...], "items": [{"typeLine", "stackSize",
     "maxStackSize", "icon", "stash", "x", "y", "price"}, ...]}
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field

FORMAT = "poe2-arb-stash/1"
MAX_TEXT = 5_000_000


class ImportFormatError(ValueError):
    pass


@dataclass
class TradeStashImport:
    account: str
    league: str
    fetched_at: float
    holdings: dict                      # currency_id -> quantity
    meta: dict                          # currency_id -> metadata
    names: dict                         # currency_id -> name
    unknown: list = field(default_factory=list)
    tabs: list = field(default_factory=list)
    truncated: bool = False
    raw: dict = field(default_factory=dict)

    @property
    def tab_id(self) -> str:
        return "trade:" + (self.account or "account") + ":" + ",".join(sorted(self.tabs))[:200]

    @property
    def tab_name(self) -> str:
        return ", ".join(self.tabs) if self.tabs else "Public stash tabs"


def parse_export(text: str, names_to_ids: dict) -> TradeStashImport:
    """Parse the extension's JSON; `names_to_ids` maps casefolded names to ids."""
    if not text or len(text) > MAX_TEXT:
        raise ImportFormatError("Clipboard is empty or too large.")
    try:
        data = json.loads(text.strip())
    except ValueError:
        raise ImportFormatError("Clipboard doesn't hold the extension's data. Click the extension's button first.")
    if not isinstance(data, dict) or data.get("format") != FORMAT:
        raise ImportFormatError("This isn't data from the PoE2 Arbitrage Stash Sync extension.")
    holdings: dict = {}
    meta: dict = {}
    names: dict = {}
    unknown = []
    for it in data.get("items") or []:
        if not isinstance(it, dict):
            continue
        name = str(it.get("typeLine") or it.get("baseType") or "").strip()
        cid = names_to_ids.get(name.casefold())
        if cid is None and it.get("baseType"):
            cid = names_to_ids.get(str(it["baseType"]).casefold())
        try:
            raw_qty = it.get("stackSize")
            qty = 1 if raw_qty is None else int(raw_qty)
        except (TypeError, ValueError):
            qty = 1
        if not cid:
            if name and name not in unknown:
                unknown.append(name)
            continue
        if qty <= 0:
            continue
        holdings[cid] = holdings.get(cid, 0) + qty
        names[cid] = name
        m = meta.setdefault(cid, {"name": name, "stacks": 0, "stack_size": 0,
                                  "max_stack_size": it.get("maxStackSize"), "icon": it.get("icon"),
                                  "tabs": []})
        m["stacks"] += 1
        m["stack_size"] = max(m["stack_size"] or 0, qty)
        if it.get("stash") and it["stash"] not in m["tabs"]:
            m["tabs"].append(it["stash"])
    return TradeStashImport(
        account=str(data.get("account") or ""),
        league=str(data.get("league") or ""),
        fetched_at=float(data.get("fetched_at") or 0),
        holdings=holdings, meta=meta, names=names, unknown=unknown,
        tabs=[str(t) for t in (data.get("tabs") or [])],
        truncated=bool(data.get("truncated")), raw=data,
    )
