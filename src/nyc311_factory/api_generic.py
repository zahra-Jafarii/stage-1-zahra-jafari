"""Generic API source: an adapter describes one API, the source does the rest.

The adapter knows how to ask (url, parameters, paging) and how to find the
records in a response. Retry, raw files, checkpoint and resume are shared.
"""
import hashlib
import json
from abc import ABC, abstractmethod
from typing import Iterator

from .config import Config, ensure_dir
from .exceptions import ConfigError, InvalidResponseError
from .fetcher import Checkpoint, Partition, partition_path, plan_partitions, raw_paths
from .files import sha256_file
from .http_client import HttpClient
from .sources import JsonlSource, RecordSource


class ApiAdapter(ABC):
    """How to talk to one API."""
    name = "adapter"

    def partitions(self, config: Config) -> list:
        """Pieces fetched and cached separately; the default is one per month."""
        return plan_partitions(config.start, config.end)

    @abstractmethod
    def build_request(self, config: Config, partition: Partition, cursor) -> tuple:
        """Return (url, params) for one request; cursor is None on the first page."""

    @abstractmethod
    def extract_records(self, payload, config: Config) -> list:
        """Return the list of record dicts inside a response."""

    def next_cursor(self, payload, records: list, config: Config):
        """Return what the next request needs, or None when this was the last page."""
        return None

    def signature(self, config: Config) -> list:
        """Anything that changes the meaning of cached files; a change drops the cache."""
        return [self.name, config.api_url, config.api_params, config.api_records_key]


class SimpleJsonAdapter(ApiAdapter):
    """One request per partition. `api_params` may use {start} and {end} (ISO dates)."""
    name = "simple_json"

    def build_request(self, config, partition, cursor) -> tuple:
        values = {"start": partition.start.isoformat(), "end": partition.end.isoformat()}
        params = {key: str(value).format(**values) for key, value in config.api_params.items()}
        return config.api_url, params

    def extract_records(self, payload, config) -> list:
        if config.api_records_key:  # the records sit under one key of a JSON object
            if not isinstance(payload, dict) or config.api_records_key not in payload:
                raise InvalidResponseError(f"key {config.api_records_key!r} not in response")
            return payload[config.api_records_key]
        return payload


ADAPTERS = {SimpleJsonAdapter.name: SimpleJsonAdapter}


def register_adapter(name: str, adapter_class) -> None:
    ADAPTERS[name] = adapter_class


def get_adapter(name: str) -> ApiAdapter:
    try:
        return ADAPTERS[name]()
    except KeyError:
        raise ConfigError(f"unknown api_adapter {name!r}; known: {sorted(ADAPTERS)}") from None


def adapter_signature(adapter: ApiAdapter, config: Config, columns: list) -> str:
    payload = [adapter.signature(config), list(columns)]
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


def check_records(records) -> list:
    if not isinstance(records, list):
        raise InvalidResponseError("records are not a JSON list")
    if any(not isinstance(record, dict) for record in records):
        raise InvalidResponseError("a record is not a JSON object")
    return records


def fetch_partition_generic(client: HttpClient, adapter: ApiAdapter, config: Config,
                            partition: Partition) -> tuple:
    final_path = partition_path(config.raw_dir, partition)
    tmp_path = final_path.with_name(final_path.name + ".tmp")
    cursor, rows = None, 0
    with open(tmp_path, "w", encoding="utf-8", newline="\n") as handle:
        while True:
            url, params = adapter.build_request(config, partition, cursor)
            payload = client.request_json(url, params)
            records = check_records(adapter.extract_records(payload, config))
            for record in records:
                handle.write(json.dumps(record, sort_keys=True) + "\n")
            rows += len(records)
            new_cursor = adapter.next_cursor(payload, records, config)
            if new_cursor is None:
                break
            if new_cursor == cursor:
                raise InvalidResponseError("cursor did not advance")
            cursor = new_cursor
    tmp_path.replace(final_path)  # atomic: half-written files are never final
    return rows, sha256_file(final_path)


def fetch_all_generic(client, adapter, config, partitions, checkpoint) -> dict:
    ensure_dir(config.raw_dir)
    summary = {"fetched": 0, "reused": 0}
    for partition in partitions:
        if checkpoint.is_complete(partition):
            summary["reused"] += 1
            continue
        rows, sha256 = fetch_partition_generic(client, adapter, config, partition)
        checkpoint.mark_done(partition, rows, sha256)
        summary["fetched"] += 1
    return summary


class GenericApiSource(RecordSource):
    """Any API through an adapter: raw files per partition, then read back as batches."""
    kind = "api"

    def __init__(self, config: Config, client: HttpClient, adapter: ApiAdapter, columns: list):
        self.config = config
        self.client = client
        self.adapter = adapter
        self.partitions = adapter.partitions(config)
        signature = adapter_signature(adapter, config, columns)
        self.checkpoint = Checkpoint(config, columns, signature=signature)
        self.summary = {"fetched": 0, "reused": 0}

    def fetch(self) -> dict:
        self.summary = fetch_all_generic(self.client, self.adapter, self.config,
                                         self.partitions, self.checkpoint)
        return self.summary

    def iter_batches(self) -> Iterator[list]:
        paths = raw_paths(self.config, self.partitions, self.checkpoint)
        yield from JsonlSource(paths, self.config.page_size).iter_batches()

    def describe(self) -> dict:
        return {
            "type": self.kind,
            "adapter": self.adapter.name,
            "url": self.config.api_url,
            "requests": self.client.request_count,
            "partitions_fetched": self.summary["fetched"],
            "partitions_reused": self.summary["reused"],
        }
