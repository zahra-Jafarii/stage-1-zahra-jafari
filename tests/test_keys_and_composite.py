"""Key lookup rule (cross-file check) and composite keys."""
import tempfile
import unittest
from pathlib import Path

import pandas as pd

from nyc311_factory.config import Config
from nyc311_factory.contract import (
    DUPLICATE_KEY, Column, Contract, check_contract,
)
from nyc311_factory.dataset import Dataset
from nyc311_factory.exceptions import ConfigError
from nyc311_factory.pipeline import run_pipeline
from nyc311_factory.rules import in_keys_rule
from nyc311_factory.transformer import DuplicateTracker

ORPHAN = "FK_order_id_orders"
HEADER = "order_id,item_id,price\n"
ROWS = [
    "o1,1,10",
    "o1,2,10",      # same order, other item: fine
    "o2,1,5",
    "o9,1,7",       # order o9 does not exist
    "o1,1,10",      # same pair again
]


def items_contract(valid_orders):
    contract = Contract(
        name="items",
        source_columns=(
            Column("order_id", "str", nullable=False),
            Column("item_id", "int", nullable=False),
            Column("price", "float", nullable=False, min_value=0),
        ),
        derived_columns=(),
        key_column="order_id",
        key_columns=("order_id", "item_id"),
        content_columns=("order_id", "item_id", "price"),
        required_columns=("order_id", "item_id"),
        row_rules=(in_keys_rule("order_id", valid_orders, ORPHAN),),
    )
    check_contract(contract)
    return contract


class InKeysRuleTest(unittest.TestCase):
    def test_unknown_value_gets_the_code(self):
        rule = in_keys_rule("order_id", {"a", "b"}, "ORPHAN")
        self.assertEqual(rule({"order_id": "c"}), ["ORPHAN"])

    def test_known_value_passes(self):
        self.assertEqual(in_keys_rule("order_id", {"a"}, "ORPHAN")({"order_id": " a "}), [])

    def test_empty_value_is_left_to_the_column_check(self):
        rule = in_keys_rule("order_id", {"a"}, "ORPHAN")
        self.assertEqual(rule({"order_id": ""}), [])
        self.assertEqual(rule({}), [])


class CompositeKeyTest(unittest.TestCase):
    def test_tracker_uses_the_whole_key(self):
        tracker = DuplicateTracker(items_contract({"o1"}))
        frame = pd.DataFrame({"order_id": ["o1", "o1", "o1"], "item_id": ["1", "2", "1"],
                              "price": ["10", "10", "10"]})
        kept, duplicates = tracker.split(frame)
        self.assertEqual(list(kept["item_id"]), ["1", "2"])
        self.assertEqual(list(duplicates["reason_codes"]), [DUPLICATE_KEY])

    def test_unknown_key_column_is_a_config_error(self):
        broken = Contract(
            name="x", source_columns=(Column("a", "str"),), derived_columns=(),
            key_column="a", key_columns=("a", "missing"), content_columns=("a",),
            required_columns=("a",))
        with self.assertRaises(ConfigError):
            check_contract(broken)

    def test_single_key_contract_is_unchanged(self):
        contract = Contract(
            name="x", source_columns=(Column("a", "str"),), derived_columns=(),
            key_column="a", content_columns=("a",), required_columns=("a",))
        self.assertEqual(contract.key_names, ("a",))


class PipelineWithKeyRuleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.input = self.root / "items.csv"
        self.input.write_text(HEADER + "\n".join(ROWS) + "\n", encoding="utf-8")

    def run_items(self):
        config = Config(quarantine_threshold=0.9, curated_dir=str(self.root / "out"),
                        source_type="csv", input_path=str(self.input),
                        destinations=("csv",), page_size=2)
        dataset = Dataset(name="items",
                          build_contract=lambda cfg: items_contract({"o1", "o2"}))
        return run_pipeline(config, dataset=dataset)

    def test_orphan_and_repeated_pair_go_to_quarantine(self):
        manifest = self.run_items()
        records = manifest["records"]
        self.assertEqual(records["raw"], 5)
        self.assertEqual(records["passed"], 3)
        self.assertEqual(records["quarantine_by_reason"], {ORPHAN: 1, DUPLICATE_KEY: 1})

    def test_quarantine_file_keeps_the_reason(self):
        self.run_items()
        quarantine = pd.read_csv(self.root / "out" / "quarantine.csv", dtype=str)
        self.assertEqual(sorted(quarantine["reason_codes"]), [DUPLICATE_KEY, ORPHAN])


if __name__ == "__main__":
    unittest.main()
