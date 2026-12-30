import hashlib
import os
import stat
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import orjson as json
from locust.env import Environment

from chainbench.util import summary
from chainbench.util.cli import LocustOptions
from chainbench.util.summary import (
    ErrorCounts,
    RunContext,
    build_summary,
    json_rpc_error_codes,
    url_host,
    write_summary,
)
from chainbench.util.thresholds import Thresholds, check_thresholds

TARGET = "https://user:secret@node.example.com:8443/abcd1234efgh5678ijkl9012?apikey=zzz111yyy222"


class FakeResponse:
    def __init__(self, status_code: int, content: bytes | bytearray | None = None):
        self.status_code = status_code
        self.content = content


def options(**overrides) -> SimpleNamespace:
    values: dict[str, object] = {
        "summary_profile": "evm.light",
        "summary_shape": None,
        "method": "eth_blockNumber",
        "tags": [],
        "num_users": 5,
        "spawn_rate": 2.0,
        "expect_workers": 1,
        "run_time": 30,
        "seed": 42,
        "batch_size": 10,
        "test_data_file": None,
        "use_latest_blocks": False,
        "ref_url": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class SummaryTestCase(unittest.TestCase):
    def setUp(self) -> None:
        # The counters and run details are module state, one set per process
        summary.error_counts = ErrorCounts()
        summary.run_context = RunContext()


class UrlHostTests(unittest.TestCase):
    def test_only_host_and_port_are_kept(self) -> None:
        self.assertEqual(url_host(TARGET), "node.example.com:8443")
        self.assertEqual(url_host("wss://node.example.com/ws/abcd1234efgh5678"), "node.example.com")
        self.assertEqual(url_host("http://[::1]:8545/key"), "[::1]:8545")

    def test_missing_or_invalid_urls(self) -> None:
        for url in (None, "", "not a url", "http://[::1"):
            with self.subTest(url=url):
                self.assertIsNone(url_host(url))


class JsonRpcErrorCodeTests(unittest.TestCase):
    def test_single_response(self) -> None:
        self.assertEqual(
            json_rpc_error_codes(b'{"jsonrpc":"2.0","id":1,"error":{"code":-32000,"message":"x"}}'), [-32000]
        )

    def test_batch_response(self) -> None:
        body = '[{"id":0,"result":1},{"id":1,"error":{"code":-32602}},{"id":2,"error":{"message":"no code"}}]'
        self.assertEqual(json_rpc_error_codes(body), [-32602, "unspecified"])

    def test_bodies_without_codes(self) -> None:
        for body in (None, b"", b"too many requests", b"<html>", b'{"result": 1}', b"[1, 2]", b"{broken"):
            with self.subTest(body=body):
                self.assertEqual(json_rpc_error_codes(body), [])

    def test_large_bodies_are_not_searched(self) -> None:
        body = b'{"error":{"code":-32000},"pad":"' + b"x" * summary.MAX_ERROR_BODY + b'"}'
        self.assertEqual(json_rpc_error_codes(body), [])


class ErrorCountsTests(SummaryTestCase):
    def test_failures_are_counted_by_status_and_code(self) -> None:
        summary.on_request(response=FakeResponse(429, bytearray(b"too many requests")), exception=Exception())
        summary.on_request(response=FakeResponse(200, bytearray(b'{"error":{"code":-32005}}')), exception=Exception())
        summary.on_request(response=FakeResponse(0), exception=Exception())
        summary.on_request(response=b'{"error":{"code":-32000}}', exception=Exception())  # a WebSocket message
        summary.on_request(response=FakeResponse(200, bytearray(b'{"result":1}')), exception=None)  # a success

        self.assertEqual(
            summary.error_counts.to_json(),
            {
                "failed_requests": 4,
                "rate_limited": 1,
                "by_http_status": {"200": 1, "429": 1, "no response": 2},
                "by_json_rpc_code": {"-32000": 1, "-32005": 1},
            },
        )

    def test_worker_counts_reach_the_master_once(self) -> None:
        worker, master = ErrorCounts(), ErrorCounts()
        worker.record(FakeResponse(429))
        worker.record(FakeResponse(429))

        master.merge(worker.drain())
        master.merge(worker.drain())  # nothing new since the last report
        worker.record(FakeResponse(500))
        master.merge(worker.drain())

        self.assertEqual(master.to_json()["by_http_status"], {"429": 2, "500": 1})
        self.assertEqual(master.failed, 3)

    def test_report_hooks_carry_the_counts(self) -> None:
        summary.error_counts.record(FakeResponse(503))
        data: dict = {}

        summary.on_report_to_master(client_id="worker", data=data)
        summary.on_worker_report(client_id="worker", data=data)

        self.assertEqual(summary.error_counts.by_status, {"503": 1})


class BuildSummaryTests(SummaryTestCase):
    def environment(self, **option_overrides) -> Environment:
        environment = Environment(host=TARGET)
        environment.parsed_options = options(**option_overrides)  # type: ignore[assignment]
        for response_time in (100, 100, 100, 200):
            environment.stats.log_request("POST", "eth_call", response_time, 100)
        environment.stats.log_request("POST", "eth_getLogs", 900, 2000)
        environment.stats.log_error("POST", "eth_getLogs", "Response for eth_getLogs has a JSON-RPC error -32005")
        return environment

    def test_sections(self) -> None:
        started = datetime(2026, 12, 30, 10, 0, tzinfo=timezone.utc)
        summary.run_context.started_at = started
        summary.run_context.stopped_at = started + timedelta(seconds=30)
        summary.run_context.chain_ids = {"EvmTestData": 1}
        summary.run_context.client_version = "Geth/v1.14.0"
        summary.run_context.record_test_data([SimpleNamespace(test_data=FakeTestData("S", 100, 199))])
        summary.error_counts.record(FakeResponse(200, bytearray(b'{"error":{"code":-32005}}')))

        result = build_summary(self.environment())

        self.assertEqual(result["schema"], 1)
        self.assertEqual(result["run"]["profile"], "evm.light")
        self.assertIsNone(result["run"]["method"])  # a profile run; options.method is only Locust's default
        self.assertEqual(result["run"]["duration_s"], 30.0)
        self.assertEqual(result["run"]["started_at"], "2026-12-30T10:00:00+00:00")
        self.assertEqual(
            result["target"], {"host": "node.example.com:8443", "client_version": "Geth/v1.14.0", "chain_id": 1}
        )
        self.assertEqual(
            result["test_data"],
            {"source": "fetched", "size": "S", "block_range": {"start": 100, "end": 199}, "reference_host": None},
        )
        self.assertEqual(result["stats"]["total"]["requests"], 5)
        self.assertEqual(result["stats"]["total"]["failures"], 1)
        logs = result["stats"]["requests"][1]
        self.assertEqual(
            (logs["type"], logs["name"], logs["fail_ratio"], logs["max_ms"]), ("POST", "eth_getLogs", 1.0, 900)
        )
        self.assertEqual(
            (result["stats"]["requests"][0]["p50_ms"], result["stats"]["requests"][0]["p99_ms"]), (100, 200)
        )
        self.assertEqual(result["errors"]["by_json_rpc_code"], {"-32005": 1})
        self.assertIsNone(result["checks"])

    def test_the_target_url_is_never_written(self) -> None:
        summary.run_context.record_test_data([SimpleNamespace(test_data=FakeTestData("S", 1, 2))])
        environment = self.environment(ref_url="https://ref.example.com/ref0123456789abcdef")

        text = json.dumps(build_summary(environment)).decode()

        for secret in ("secret", "abcd1234efgh5678ijkl9012", "zzz111yyy222", "ref0123456789abcdef", "https://"):
            self.assertNotIn(secret, text)
        self.assertIn('"reference_host":"ref.example.com"', text)

    def test_single_method_run(self) -> None:
        result = build_summary(self.environment(summary_profile=None, tags=["single"]))

        self.assertEqual((result["run"]["profile"], result["run"]["method"]), (None, "eth_blockNumber"))
        self.assertFalse(result["run"]["batch"])

    def test_checks_are_included(self) -> None:
        environment = self.environment()
        checks = check_thresholds(Thresholds(max_fail_ratio=0.1, max_p95=1000), environment.stats.total)

        result = build_summary(environment, checks)

        self.assertEqual(result["checks"]["passed"], False)
        self.assertEqual(
            result["checks"]["results"][0],
            {"name": "max_fail_ratio", "passed": False, "value": 0.2, "threshold": 0.1, "comparison": "<="},
        )
        self.assertTrue(result["checks"]["results"][1]["passed"])

    def test_profile_without_test_data(self) -> None:
        summary.run_context.record_test_data([SimpleNamespace()])

        self.assertEqual(build_summary(self.environment())["test_data"], {"source": "none"})

    def test_test_data_file_is_hashed(self) -> None:
        summary.run_context.record_test_data([SimpleNamespace(test_data=FakeTestData("M", 5, 10))])
        with tempfile.TemporaryDirectory() as directory:
            data_file = Path(directory) / "ethereum-m.json"
            data_file.write_bytes(b'{"test_data": {}}')

            section = build_summary(self.environment(test_data_file=str(data_file)))["test_data"]

        self.assertEqual(section["source"], "file")
        self.assertEqual(
            section["file"], {"name": "ethereum-m.json", "sha256": hashlib.sha256(b'{"test_data": {}}').hexdigest()}
        )
        self.assertNotIn("reference_host", section)

    def test_written_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "results" / "summary.json"

            write_summary(self.environment(), path)

            self.assertEqual(json.loads(path.read_bytes())["schema"], 1)
            self.assertEqual([p.name for p in path.parent.iterdir()], ["summary.json"])  # no temporary file left
            umask = os.umask(0)
            os.umask(umask)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o666 & ~umask)


class FakeTestData:
    def __init__(self, size: str, start: int, end: int):
        self.data = SimpleNamespace(size=SimpleNamespace(label=size), block_range=SimpleNamespace(start=start, end=end))


class MasterCommandTests(unittest.TestCase):
    def test_summary_options_go_to_the_master_only(self) -> None:
        options = LocustOptions(
            profile_path=Path("profile.py"),
            host="127.0.0.1",
            port=5557,
            users=1,
            workers=1,
            spawn_rate=1,
            test_time="10s",
            log_level="INFO",
            results_path=Path("results"),
            custom_tags=[],
            exclude_tags=[],
            target="https://node",
            summary_file=Path("results/summary.json"),
            summary_profile="evm.light",
        )

        master = options.get_master_command()
        self.assertEqual(master[master.index("--summary-file") + 1], str(Path("results/summary.json")))
        self.assertEqual(master[master.index("--summary-profile") + 1], "evm.light")
        self.assertNotIn("--summary-shape", master)
        self.assertNotIn("--summary-file", options.get_worker_command())


if __name__ == "__main__":
    unittest.main()
