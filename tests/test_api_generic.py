"""Generic API source: adapters, paging, resume, and a full run through the pipeline."""
import os
import tempfile
import unittest
from datetime import date

from nyc311_factory.api_generic import (
    ApiAdapter, GenericApiSource, SimpleJsonAdapter, fetch_partition_generic,
    get_adapter, register_adapter,
)
from nyc311_factory.config import Config
from nyc311_factory.contract import Column, Contract
from nyc311_factory.dataset import Dataset
from nyc311_factory.exceptions import ConfigError, InvalidResponseError
from nyc311_factory.fetcher import Partition, partition_path
from nyc311_factory.pipeline import run_pipeline
from nyc311_factory.sources import build_source
from tests.helpers import FakeClient, make_config

PARTITION = Partition("2024-01", date(2024, 1, 1), date(2024, 2, 1))


class PagedAdapter(ApiAdapter):
    """Pages by offset; stops on a short page."""
    name = "paged_test"

    def build_request(self, config, partition, cursor):
        return config.api_url, {"offset": cursor or 0, "from": partition.start.isoformat()}

    def extract_records(self, payload, config):
        return payload["rows"]

    def next_cursor(self, payload, records, config):
        return payload["next"]


class StuckAdapter(PagedAdapter):
    name = "stuck_test"

    def next_cursor(self, payload, records, config):
        return 5  # never advances


class SimpleAdapterTest(unittest.TestCase):
    def test_params_get_the_window_dates(self):
        config = make_config(api_params={"from": "{start}", "to": "{end}", "unit": "day"})
        _, params = SimpleJsonAdapter().build_request(config, PARTITION, None)
        self.assertEqual(params, {"from": "2024-01-01", "to": "2024-02-01", "unit": "day"})

    def test_records_key_is_used(self):
        config = make_config(api_records_key="items")
        records = SimpleJsonAdapter().extract_records({"items": [{"a": 1}]}, config)
        self.assertEqual(records, [{"a": 1}])

    def test_missing_records_key_is_rejected(self):
        config = make_config(api_records_key="items")
        with self.assertRaises(InvalidResponseError):
            SimpleJsonAdapter().extract_records({"other": []}, config)

    def test_unknown_adapter_is_a_config_error(self):
        with self.assertRaises(ConfigError):
            get_adapter("no_such_adapter")


class FetchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.raw_dir = os.path.join(self.tmp.name, "raw")
        os.makedirs(self.raw_dir)
        self.config = make_config(raw_dir=self.raw_dir, api_adapter="paged_test")

    def test_cursor_pages_are_followed_and_written(self):
        client = FakeClient([{"rows": [{"id": "1"}, {"id": "2"}], "next": 2},
                             {"rows": [{"id": "3"}], "next": None}])
        rows, _ = fetch_partition_generic(client, PagedAdapter(), self.config, PARTITION)
        self.assertEqual(rows, 3)
        self.assertEqual(client.calls[1]["offset"], 2)
        with open(partition_path(self.raw_dir, PARTITION), encoding="utf-8") as handle:
            self.assertEqual(len(handle.readlines()), 3)

    def test_cursor_that_does_not_advance_is_rejected(self):
        client = FakeClient([{"rows": [{"id": "1"}], "next": 5}] * 3)
        with self.assertRaises(InvalidResponseError):
            fetch_partition_generic(client, StuckAdapter(), self.config, PARTITION)
        self.assertFalse(os.path.exists(partition_path(self.raw_dir, PARTITION)))

    def test_non_object_record_is_rejected(self):
        client = FakeClient([{"rows": ["text"], "next": None}])
        with self.assertRaises(InvalidResponseError):
            fetch_partition_generic(client, PagedAdapter(), self.config, PARTITION)

    def test_resume_reuses_finished_partitions(self):
        config = make_config(raw_dir=self.raw_dir, api_adapter="paged_test",
                             start_date="2024-01-01", end_date="2024-03-01")
        page = {"rows": [{"id": "1"}], "next": None}
        client = FakeClient([page, page, page])
        first = GenericApiSource(config, client, PagedAdapter(), ["id"]).fetch()
        second = GenericApiSource(config, client, PagedAdapter(), ["id"]).fetch()
        self.assertEqual(first, {"fetched": 2, "reused": 0})
        self.assertEqual(second, {"fetched": 0, "reused": 2})
        self.assertEqual(client.request_count, 2)

    def test_other_params_drop_the_cache(self):
        page = {"rows": [{"id": "1"}], "next": None}
        client = FakeClient([page, page])
        base = make_config(raw_dir=self.raw_dir, api_adapter="paged_test",
                           api_params={"city": "a"}, start_date="2024-01-01",
                           end_date="2024-02-01")
        GenericApiSource(base, client, PagedAdapter(), ["id"]).fetch()
        other = make_config(raw_dir=self.raw_dir, api_adapter="paged_test",
                            api_params={"city": "b"}, start_date="2024-01-01",
                            end_date="2024-02-01")
        summary = GenericApiSource(other, client, PagedAdapter(), ["id"]).fetch()
        self.assertEqual(summary["fetched"], 1)


class WholeRunTest(unittest.TestCase):
    """A JSON API with numbers goes through the same validation, quarantine and manifest."""

    def test_api_to_curated_files(self):
        with tempfile.TemporaryDirectory() as folder:
            contract = Contract(
                name="rates",
                source_columns=(
                    Column("day", "datetime", nullable=False),
                    Column("value", "float", nullable=False, min_value=0),
                ),
                derived_columns=(), key_column="day", content_columns=("day", "value"),
                required_columns=("day",), text_only_source=False)
            dataset = Dataset(name="rates", build_contract=lambda cfg: contract)
            config = Config(
                quarantine_threshold=0.6, curated_dir=os.path.join(folder, "out"),
                source_type="api", api_adapter="simple_json", api_url="https://example.invalid/r",
                api_params={"from": "{start}"}, api_records_key="data",
                start_date="2024-01-01", end_date="2024-02-01",
                raw_dir=os.path.join(folder, "raw"), destinations=("csv",), page_size=10)
            payload = {"data": [{"day": "2024-01-02", "value": 5.5},
                                {"day": "2024-01-03", "value": -1}]}
            source = build_source(config, contract.source_names, FakeClient([payload]))
            self.assertIsInstance(source, GenericApiSource)
            manifest = run_pipeline(config, dataset=dataset, source=source)
            self.assertEqual(manifest["records"]["raw"], 2)
            self.assertEqual(manifest["records"]["passed"], 1)
            self.assertEqual(manifest["source"]["adapter"], "simple_json")


register_adapter(PagedAdapter.name, PagedAdapter)
register_adapter(StuckAdapter.name, StuckAdapter)

if __name__ == "__main__":
    unittest.main()
