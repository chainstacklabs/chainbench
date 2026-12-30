"""summary.json: what a run was, and how it went, in one machine-readable file.

The master writes it when it quits. Error counts by HTTP status and JSON-RPC code are counted where the requests are
made, on the workers, and travel to the master with Locust's own stats reports, so they cover the same requests.
"""

import hashlib
import logging
import os
import tempfile
import typing as t
from collections import Counter
from datetime import datetime, timezone
from importlib import metadata
from pathlib import Path
from urllib.parse import urlsplit

import orjson as json
from locust.env import Environment
from locust.stats import StatsEntry

from chainbench.util.thresholds import CheckResult

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1
SUMMARY_FILE_NAME = "summary.json"
PERCENTILES = (0.5, 0.9, 0.95, 0.99)
# Bodies of failed responses larger than this are not searched for JSON-RPC error codes
MAX_ERROR_BODY = 1024 * 1024
NO_RESPONSE = "no response"
REPORT_KEY = "chainbench_errors"


def url_host(url: str | None) -> str | None:
    """The host and port of a URL, without credentials, path or query, which may hold an API key."""
    if not url:
        return None
    try:
        parts = urlsplit(url)
        host = parts.hostname
        if host is None:
            return None
        if ":" in host:
            host = f"[{host}]"
        return f"{host}:{parts.port}" if parts.port else host
    except ValueError:
        return None


def json_rpc_error_codes(body: bytes | str | None) -> list[int | str]:
    """The error codes in a JSON-RPC response or batch response, if the body is one."""
    if not body or len(body) > MAX_ERROR_BODY:
        return []
    start = body.lstrip()[:1]
    if start not in ("{", "[", b"{", b"["):
        return []
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError:
        return []
    items = parsed if isinstance(parsed, list) else [parsed]
    codes: list[int | str] = []
    for item in items:
        if isinstance(item, dict) and isinstance(item.get("error"), dict):
            code = item["error"].get("code")
            codes.append(code if isinstance(code, (int, str)) else "unspecified")
    return codes


def _response_body(response: t.Any) -> bytes | str | None:
    # WebSocket users report the message itself; HTTP users report a response whose content is a bytearray
    if response is None or isinstance(response, (bytes, str)):
        return response
    try:
        content = getattr(response, "content", None)
    except Exception:
        return None
    if isinstance(content, bytearray):
        return bytes(content)
    return content if isinstance(content, (bytes, str)) else None


class ErrorCounts:
    """Failed requests, counted by HTTP status and by JSON-RPC error code."""

    def __init__(self) -> None:
        self.failed = 0
        self.by_status: Counter[str] = Counter()
        self.by_rpc_code: Counter[str] = Counter()

    def record(self, response: t.Any) -> None:
        self.failed += 1
        status = getattr(response, "status_code", None)
        # FastHttpUser reports 0 when there was no response, e.g. a connection error or timeout
        self.by_status[str(status) if isinstance(status, int) and status > 0 else NO_RESPONSE] += 1
        for code in json_rpc_error_codes(_response_body(response)):
            self.by_rpc_code[str(code)] += 1

    def drain(self) -> dict[str, t.Any]:
        """The counts since the last call, for a report to the master."""
        data = {"failed": self.failed, "by_status": dict(self.by_status), "by_rpc_code": dict(self.by_rpc_code)}
        self.__init__()  # type: ignore[misc]
        return data

    def merge(self, data: dict[str, t.Any] | None) -> None:
        if not data:
            return
        self.failed += data.get("failed", 0)
        self.by_status.update(data.get("by_status", {}))
        self.by_rpc_code.update(data.get("by_rpc_code", {}))

    def to_json(self) -> dict[str, t.Any]:
        return {
            "failed_requests": self.failed,
            "rate_limited": self.by_status.get("429", 0),
            "by_http_status": dict(sorted(self.by_status.items())),
            "by_json_rpc_code": dict(sorted(self.by_rpc_code.items())),
        }


error_counts = ErrorCounts()


class RunContext:
    """What the master learns about the run before and during it, for the summary."""

    def __init__(self) -> None:
        self.started_at: datetime | None = None
        self.stopped_at: datetime | None = None
        self.chain_ids: dict[str, int] = {}
        self.client_version: str | None = None
        self.client_version_greenlet: t.Any = None
        self.uses_test_data = False
        self.data_size: str | None = None
        self.block_range: tuple[int, int] | None = None

    def record_test_data(self, user_classes: t.Iterable[t.Any]) -> None:
        """Note the size and block range of the test data the master prepared."""
        for user in user_classes:
            test_data = getattr(user, "test_data", None)
            if test_data is None:
                continue
            self.uses_test_data = True
            try:
                data = test_data.data
                self.data_size = data.size.label
                self.block_range = (data.block_range.start, data.block_range.end)
            except Exception:
                logger.debug("No test data details for the summary", exc_info=True)
            return


run_context = RunContext()


def on_request(response: t.Any = None, exception: t.Any = None, **_kwargs: t.Any) -> None:
    if exception is not None:
        error_counts.record(response)


def on_report_to_master(client_id: str, data: dict[str, t.Any], **_kwargs: t.Any) -> None:
    data[REPORT_KEY] = error_counts.drain()


def on_worker_report(client_id: str, data: dict[str, t.Any], **_kwargs: t.Any) -> None:
    error_counts.merge(data.get(REPORT_KEY))


def on_test_start(**_kwargs: t.Any) -> None:
    run_context.started_at = datetime.now(timezone.utc)
    run_context.stopped_at = None


def on_test_stop(**_kwargs: t.Any) -> None:
    run_context.stopped_at = datetime.now(timezone.utc)


def _iso(moment: datetime | None) -> str | None:
    return moment.isoformat(timespec="seconds") if moment else None


def _round(value: float | None, digits: int = 2) -> float | None:
    return None if value is None else round(value, digits)


def entry_stats(entry: StatsEntry) -> dict[str, t.Any]:
    stats: dict[str, t.Any] = {
        "requests": entry.num_requests,
        "failures": entry.num_failures,
        "fail_ratio": _round(entry.fail_ratio, 4),
        "rps": _round(entry.total_rps),
        "avg_ms": _round(entry.avg_response_time),
        "min_ms": _round(entry.min_response_time),
        "max_ms": _round(entry.max_response_time),
    }
    for percentile in PERCENTILES:
        value = entry.get_response_time_percentile(percentile) if entry.num_requests else None
        stats[f"p{round(percentile * 100)}_ms"] = _round(value)
    return stats


def _test_data_section(options: t.Any) -> dict[str, t.Any]:
    if not run_context.uses_test_data:
        return {"source": "none"}
    data_file = getattr(options, "test_data_file", None)
    if data_file:
        source = "file"
    elif getattr(options, "use_latest_blocks", False):
        source = "latest_blocks"
    else:
        source = "fetched"
    block_range = run_context.block_range
    section: dict[str, t.Any] = {
        "source": source,
        "size": run_context.data_size,
        # With latest blocks the range moves during the run; this is where it was when the run started
        "block_range": {"start": block_range[0], "end": block_range[1]} if block_range else None,
    }
    if data_file:
        path = Path(data_file)
        section["file"] = {"name": path.name, "sha256": _sha256(path)}
    else:
        section["reference_host"] = url_host(getattr(options, "ref_url", None))
    return section


def _sha256(path: Path) -> str | None:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()


def _chainbench_version() -> str | None:
    try:
        return metadata.version("chainbench")
    except metadata.PackageNotFoundError:
        return None


def build_summary(environment: Environment, checks: list[CheckResult] | None = None) -> dict[str, t.Any]:
    options = environment.parsed_options
    stats = environment.stats
    tags = list(getattr(options, "tags", None) or [])
    started, stopped = run_context.started_at, run_context.stopped_at or datetime.now(timezone.utc)
    chain_ids = set(run_context.chain_ids.values())

    return {
        "schema": SCHEMA_VERSION,
        "chainbench_version": _chainbench_version(),
        "run": {
            "profile": getattr(options, "summary_profile", None),
            "method": getattr(options, "method", None) if "single" in tags or "batch_single" in tags else None,
            "shape": getattr(options, "summary_shape", None),
            "users": getattr(options, "num_users", None),
            "spawn_rate": getattr(options, "spawn_rate", None),
            "workers": getattr(options, "expect_workers", None),
            "test_time_s": getattr(options, "run_time", None),
            "seed": getattr(options, "seed", None),
            "batch": "batch" in tags or "batch_single" in tags,
            "batch_size": getattr(options, "batch_size", None),
            "started_at": _iso(started),
            "stopped_at": _iso(stopped),
            "duration_s": _round((stopped - started).total_seconds(), 1) if started else None,
        },
        "target": {
            "host": url_host(environment.host),
            "client_version": run_context.client_version,
            "chain_id": chain_ids.pop() if len(chain_ids) == 1 else None,
        },
        "test_data": _test_data_section(options),
        "stats": {
            "total": entry_stats(stats.total),
            "requests": [
                {"type": entry.method, "name": entry.name, **entry_stats(entry)}
                for entry in sorted(stats.entries.values(), key=lambda e: (e.name, e.method or ""))
                if entry.num_requests
            ],
        },
        "errors": error_counts.to_json(),
        "checks": (
            None
            if checks is None
            else {"passed": all(c.passed for c in checks), "results": [c.to_json() for c in checks]}
        ),
    }


def write_summary(environment: Environment, path: Path, checks: list[CheckResult] | None = None) -> None:
    """Write the summary atomically, so a reader never sees half a file."""
    content = json.dumps(build_summary(environment, checks), option=json.OPT_INDENT_2)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(content + b"\n")
        # mkstemp makes the file private; give it the permissions of the other reports
        umask = os.umask(0)
        os.umask(umask)
        os.chmod(temp_path, 0o666 & ~umask)
        os.replace(temp_path, path)
    except BaseException:
        os.unlink(temp_path)
        raise
