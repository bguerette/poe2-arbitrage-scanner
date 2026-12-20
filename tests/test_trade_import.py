import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from trade_import import ImportFormatError, parse_export  # noqa: E402

NAMES = {"chaos orb": "chaos", "divine orb": "divine", "exalted orb": "exalted"}


def export(items, **kw):
    d = {"format": "poe2-arb-stash/1", "account": "Exile#1234", "league": "Standard",
         "fetched_at": 1_800_000_000, "tabs": ["Currency"], "items": items}
    d.update(kw)
    return json.dumps(d)


class TradeImport(unittest.TestCase):
    def test_sums_stacks_and_reports_unknown(self):
        imp = parse_export(export([
            {"typeLine": "Chaos Orb", "stackSize": 40, "stash": "Currency"},
            {"typeLine": "Chaos Orb", "stackSize": 7, "stash": "Currency"},
            {"typeLine": "Divine Orb", "stackSize": 3, "stash": "Currency"},
            {"typeLine": "Strange Shard", "stackSize": 2},
        ]), NAMES)
        self.assertEqual(imp.holdings, {"chaos": 47, "divine": 3})
        self.assertEqual(imp.unknown, ["Strange Shard"])
        self.assertEqual(imp.meta["chaos"]["stacks"], 2)
        self.assertEqual(imp.league, "Standard")
        self.assertIn("Exile#1234", imp.tab_id)

    def test_rejects_other_text(self):
        for bad in ["", "hello", json.dumps({"format": "other"}), "[1,2]"]:
            with self.assertRaises(ImportFormatError):
                parse_export(bad, NAMES)

    def test_bad_stack_sizes(self):
        imp = parse_export(export([{"typeLine": "Chaos Orb", "stackSize": "x"},
                                   {"typeLine": "Divine Orb", "stackSize": 0}]), NAMES)
        self.assertEqual(imp.holdings, {"chaos": 1})


if __name__ == "__main__":
    unittest.main()
