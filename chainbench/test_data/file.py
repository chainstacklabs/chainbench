"""Saving and loading test data files.

Fetching test data can take a long time for large sizes, and repeated runs against the same node pick
different blocks each time. A test data file stores the blocks fetched by one run so later runs can reuse
them with ``--test-data-file`` instead of fetching them again.
"""

import typing as t
from dataclasses import dataclass, field
from datetime import datetime, timezone
from importlib import metadata
from pathlib import Path

import orjson as json

FORMAT_VERSION = 1


class TestDataFileError(Exception):
    pass


@dataclass
class TestDataFile:
    # Serialized BlockchainData (as produced by BlockchainData.to_json) keyed by test data class name
    test_data: dict[str, str] = field(default_factory=dict)
    # Chain id per test data class, for EVM test data only
    chain_id: dict[str, int] = field(default_factory=dict)
    # Where the data was loaded from, and when it was saved, for messages
    source: str | None = None
    created_at: str | None = None

    def save(self, path: Path) -> None:
        content = {
            "format_version": FORMAT_VERSION,
            "chainbench_version": metadata.version("chainbench"),
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "chain_id": self.chain_id,
            "test_data": {name: json.loads(data) for name, data in self.test_data.items()},
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(json.dumps(content))

    @classmethod
    def load(cls, path: Path) -> "TestDataFile":
        try:
            content: dict[str, t.Any] = json.loads(path.read_bytes())
        except (OSError, json.JSONDecodeError) as e:
            raise TestDataFileError(f"Could not read test data file {path}: {e}") from e
        if not isinstance(content, dict):
            raise TestDataFileError(f"Test data file {path} is malformed: expected a JSON object")
        version = content.get("format_version")
        if version != FORMAT_VERSION:
            raise TestDataFileError(
                f"Test data file {path} has format version {version}, this version of chainbench reads "
                f"version {FORMAT_VERSION}"
            )
        try:
            test_data = content["test_data"]
            if not isinstance(test_data, dict) or not all(isinstance(d, dict) for d in test_data.values()):
                raise TypeError("'test_data' must map test data class names to objects")
            return cls(
                test_data={name: json.dumps(data).decode("utf-8") for name, data in test_data.items()},
                chain_id={name: int(chain_id) for name, chain_id in content.get("chain_id", {}).items()},
                source=str(path),
                created_at=content.get("created_at"),
            )
        except (KeyError, AttributeError, TypeError, ValueError) as e:
            raise TestDataFileError(f"Test data file {path} is malformed: {e}") from e

    def get(self, test_data_class_name: str) -> str:
        if test_data_class_name not in self.test_data:
            available = ", ".join(self.test_data) or "none"
            raise TestDataFileError(
                f"Test data file has no data for {test_data_class_name} (contains: {available}). "
                "Use a file saved with a profile of the same chain type"
            )
        return self.test_data[test_data_class_name]
