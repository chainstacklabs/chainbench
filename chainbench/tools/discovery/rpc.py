import csv
import io
import os
import random
import stat
import tempfile
import time
import typing as t
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator
from urllib.parse import urlsplit

import gevent
import orjson as json

from chainbench.util.http import HttpClient, HttpErrorLevel, HttpStatusError

__location__ = os.path.realpath(os.path.join(os.getcwd(), os.path.dirname(__file__)))


class TooManyRequestsError(Exception):
    pass


class RateLimiter:
    """Shared back-off for the discovery requests, which run concurrently.

    After an HTTP 429 every request waits out a cool-down (the Retry-After header if the endpoint sends one, else an
    exponential delay with jitter) and fewer requests run at once, so a rate-limited endpoint is probed at a pace it
    accepts rather than by all requests retrying together. Once the endpoint has answered nothing but 429 for
    GIVE_UP_AFTER seconds, requests stop being sent and fail straight away, so a run always ends.
    """

    GIVE_UP_AFTER = 60.0
    MAX_DELAY = 10.0
    MAX_RETRY_AFTER = 30.0
    # successes in a row before one more request may run at once again
    RECOVER_AFTER = 5

    def __init__(self, concurrency: int):
        self.max_concurrency = concurrency
        self.concurrency = concurrency
        self.active = 0
        self.cooldown_until = 0.0
        self.consecutive_limited = 0
        self.successes = 0
        self.limited_since: float | None = None

    @property
    def given_up(self) -> bool:
        return self.limited_since is not None and time.monotonic() - self.limited_since > self.GIVE_UP_AFTER

    @contextmanager
    def slot(self) -> Iterator[None]:
        while True:
            if self.given_up:
                raise TooManyRequestsError(
                    f"rate limited (HTTP 429), gave up after {self.GIVE_UP_AFTER:.0f}s of rate limiting"
                )
            if self.active < self.concurrency and time.monotonic() >= self.cooldown_until:
                break
            gevent.sleep(min(0.1, max(0.01, self.cooldown_until - time.monotonic())))
        self.active += 1
        try:
            yield
        finally:
            self.active -= 1

    def answered(self) -> None:
        """The endpoint answered with something other than 429."""
        self.limited_since = None
        self.consecutive_limited = 0
        self.successes += 1
        if self.concurrency < self.max_concurrency and self.successes >= self.RECOVER_AFTER:
            self.concurrency += 1
            self.successes = 0

    def rate_limited(self, retry_after: float | None) -> None:
        now = time.monotonic()
        if self.limited_since is None:
            self.limited_since = now
        self.successes = 0
        self.consecutive_limited += 1
        self.concurrency = max(1, self.concurrency // 2)
        if retry_after is not None:
            delay = min(retry_after, self.MAX_RETRY_AFTER)
        else:
            delay = random.uniform(0, min(self.MAX_DELAY, 0.5 * 2**self.consecutive_limited))
        self.cooldown_until = max(self.cooldown_until, now + delay)


@dataclass
class RpcMethod:
    name: str
    supported_clients: list[str]


@dataclass
class RpcClient:
    name: str
    version: str
    endpoints: list[str]

    def get_cli_argument_names(self) -> Iterator[str]:
        if len(self.endpoints) > 0:
            for endpoint in self.endpoints:
                yield f"{self.name}{endpoint}"
        else:
            yield self.name

    def get_name_and_version(self) -> Iterator[str]:
        for name in self.get_cli_argument_names():
            yield f"{name}: {self.version}"


@dataclass
class DiscoveryResult:
    method: str
    supported: bool | None = None
    error_message: str | None = None
    # the request got no usable answer: a connection error, timeout, rate limit or HTTP error
    request_failed: bool = False

    def to_string(self) -> str:
        if self.supported is True:
            return f"{self.method}, ✔"
        elif self.supported is False:
            return f"{self.method}, ✖"
        else:
            return f"{self.method}, {self.error_message}"


@dataclass
class ArchiveCheckResult:
    is_archive: bool | None
    detail: str

    def to_string(self) -> str:
        if self.is_archive is True:
            return "Archive node ✔"
        elif self.is_archive is False:
            return f"Archive node ✖ ({self.detail})"
        else:
            return f"Archive node: unable to determine ({self.detail})"


class RpcDiscovery:
    # The archive check asks for state this many blocks below the chain head. Full nodes keep state only for a
    # window of recent blocks; by default 128 (geth hash scheme, Nethermind), 512 (Besu Bonsai), 10,064 (reth),
    # 90,000 (geth path scheme) and 262,144 (Erigon 3). 500,000 is past all of these, so a node that serves state
    # this far back is an archive node, and one that refuses it is not.
    ARCHIVE_CHECK_DEPTH = 500_000
    ARCHIVE_CHECK_EARLY_BLOCK = 1
    ARCHIVE_CHECK_ADDRESS = "0x0000000000000000000000000000000000000000"
    # Lowercase fragments of the errors clients return for state they have pruned. Any other error leaves the
    # result undetermined, so rate limits or unsupported methods are not reported as "not an archive node".
    PRUNED_STATE_ERRORS = (
        "missing trie node",  # geth hash scheme, bsc
        "no state available",  # nethermind
        "state not available",
        "state is not available",
        "state unavailable",  # besu: world state unavailable
        "historical state",  # geth path scheme: historical state ... is not available
        "state histories",
        "pruned",  # reth: state at block #N is pruned
        "pruning",  # erigon: old data not available due to pruning
        "not an archive",
        "requires an archive",
        "archive node",
    )
    # geth path scheme archive nodes that are still indexing state history (checked before the fragments above,
    # as the message mentions "state histories")
    STATE_INDEXING_ERRORS = ("fully indexed", "being indexed", "still indexing")
    # op-geth: pre-Bedrock state is only served when a legacy (historical) RPC is configured
    LEGACY_HISTORY_ERROR_CODES = (-32801,)
    LEGACY_HISTORY_ERRORS = ("no historical rpc",)
    USER_AGENT = "Mozilla/5.0 (iPad; CPU OS 12_2 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148"
    # requests in flight at once; discover runs this many greenlets and each needs its own connection
    CONCURRENCY = 20
    # how long one request keeps retrying while rate limited
    RATE_LIMIT_MAX_WAIT = 120.0

    METHODS_FILE = Path(os.path.join(__location__, "methods.json"))
    CLIENTS_FILE = Path(os.path.join(__location__, "clients.json"))

    def __init__(self, endpoint: str, clients: list[str]):
        self.endpoint = endpoint
        self.clients = clients

        self.methods = self.get_methods_list(clients)
        self.http = HttpClient(
            self.endpoint, timeout=5, error_level=HttpErrorLevel.ServerError, concurrency=self.CONCURRENCY
        )
        self.rate_limiter = RateLimiter(self.CONCURRENCY)

    @staticmethod
    def _parse_methods() -> list[RpcMethod]:
        methods = []
        methods_json = json.loads(RpcDiscovery.METHODS_FILE.read_text())
        for method in methods_json.keys():
            methods.append(RpcMethod(name=method, supported_clients=methods_json[method]["clients"]))
        return methods

    @staticmethod
    def _parse_clients() -> list[RpcClient]:
        clients: list[RpcClient] = []
        clients_json = json.loads(RpcDiscovery.CLIENTS_FILE.read_text())
        for client in clients_json.keys():
            if "endpoints" in clients_json[client]:
                endpoints = clients_json[client]["endpoints"]
            else:
                endpoints = []
            clients.append(RpcClient(name=client, version=clients_json[client]["version"], endpoints=endpoints))
        return clients

    @classmethod
    def get_methods_list(cls, clients: list[str]) -> list[str]:
        methods = []
        for method in cls._parse_methods():
            for client in clients:
                if client in method.supported_clients:
                    if method.name not in methods:
                        methods.append(method.name)
        return methods

    @classmethod
    def get_client_names(cls) -> list[str]:
        return [client.name for client in cls._parse_clients()]

    @classmethod
    def get_clients(cls) -> list[RpcClient]:
        return cls._parse_clients()

    def _post(self, method: str, params: list) -> t.Any:
        """Send a JSON-RPC request, retrying while the endpoint answers HTTP 429.

        Raises TooManyRequestsError once the request has been rate limited for RATE_LIMIT_MAX_WAIT seconds, or the
        endpoint for RateLimiter.GIVE_UP_AFTER seconds.
        """
        data = {"id": 1, "jsonrpc": "2.0", "method": method, "params": params}
        start = time.monotonic()
        while True:
            with self.rate_limiter.slot():
                response = self.http.post(data=data, headers={"User-Agent": self.USER_AGENT})
            if response.status_code != 429:
                self.rate_limiter.answered()
                return response
            retry_after = _retry_after(response)
            _drain(response)
            self.rate_limiter.rate_limited(retry_after)
            if time.monotonic() - start > self.RATE_LIMIT_MAX_WAIT:
                raise TooManyRequestsError("rate limited (HTTP 429)")

    def _rpc(self, method: str, params: list) -> dict:
        """Make a JSON-RPC call and return the decoded response, including any error object."""
        response = self._post(method, params)
        if response.status_code != 200:
            _drain(response)
            raise ValueError(f"HTTP error {response.status_code}")
        body = response.json
        if not isinstance(body, dict):
            raise ValueError(f"unexpected response to {method}: {body}")
        return body

    @classmethod
    def _classify_state_response(cls, response: dict) -> str:
        """Classify an eth_getBalance response: "ok", "pruned", "indexing", "legacy" or "other"."""
        error = response.get("error")
        if error is not None:
            message = str(error.get("message", "") if isinstance(error, dict) else error).lower()
            code = error.get("code") if isinstance(error, dict) else None
            if any(fragment in message for fragment in cls.STATE_INDEXING_ERRORS):
                return "indexing"
            if code in cls.LEGACY_HISTORY_ERROR_CODES or any(f in message for f in cls.LEGACY_HISTORY_ERRORS):
                return "legacy"
            if any(fragment in message for fragment in cls.PRUNED_STATE_ERRORS):
                return "pruned"
            return "other"
        result = response.get("result", ...)
        if isinstance(result, str) and result.startswith("0x"):
            return "ok"
        if result is None:
            # Besu answers with a null balance, not an error, when it no longer has the state
            return "pruned"
        return "other"

    def _probe_state(self, block: int) -> tuple[str, str]:
        """Ask for a balance at the given block. Returns the classification and a description of the answer."""
        try:
            response = self._rpc("eth_getBalance", [self.ARCHIVE_CHECK_ADDRESS, hex(block)])
        except Exception as e:
            return "other", exception_message(e)
        kind = self._classify_state_response(response)
        if kind == "ok":
            return kind, "available"
        if response.get("error") is not None:
            return kind, _error_message(response)
        if response.get("result", ...) is None:
            return kind, "null balance returned"
        return kind, f"unexpected response: {response}"

    def check_archive(self) -> ArchiveCheckResult:
        """Check whether the endpoint serves historical state, i.e. is an archive node.

        Asks for an account balance ARCHIVE_CHECK_DEPTH blocks below the head, past every default pruning window:
        archive nodes return it, full nodes return an error such as "missing trie node" (or, Besu, a null balance).
        When that state is served, block 1 is asked for too, as some chains serve their early history from a
        separate legacy node (OP Mainnet before Bedrock, Arbitrum One before Nitro). Chains shorter than
        ARCHIVE_CHECK_DEPTH are checked at block 1 only.
        """
        try:
            latest_response = self._rpc("eth_blockNumber", [])
        except Exception as e:  # never let the archive check stop method discovery
            return ArchiveCheckResult(None, f"eth_blockNumber failed: {exception_message(e)}")
        if latest_response.get("error") is not None:
            return ArchiveCheckResult(None, f"eth_blockNumber failed: {_error_message(latest_response)}")
        try:
            latest = int(latest_response["result"], 16)
        except (KeyError, TypeError, ValueError):
            return ArchiveCheckResult(None, f"unexpected eth_blockNumber response: {latest_response}")

        early = self.ARCHIVE_CHECK_EARLY_BLOCK
        if latest < early:
            return ArchiveCheckResult(None, f"the chain has no blocks after genesis yet, latest block is {latest}")
        if latest <= self.ARCHIVE_CHECK_DEPTH:
            kind, detail = self._probe_state(early)
            if kind == "pruned":
                return ArchiveCheckResult(False, f"state at block {early} unavailable: {detail}")
            if kind == "ok":
                return ArchiveCheckResult(
                    None,
                    f"state at block {early} available, but the chain has only {latest} blocks, "
                    f"so a full node may still hold all of its state",
                )
            return ArchiveCheckResult(None, self._undetermined_detail(kind, early, detail))

        deep = latest - self.ARCHIVE_CHECK_DEPTH
        kind, detail = self._probe_state(deep)
        if kind == "pruned":
            return ArchiveCheckResult(False, f"state at block {deep} unavailable: {detail}")
        if kind != "ok":
            return ArchiveCheckResult(None, self._undetermined_detail(kind, deep, detail))

        early_kind, early_detail = self._probe_state(early)
        if early_kind == "ok":
            return ArchiveCheckResult(True, f"state at blocks {early} and {deep} available")
        if early_kind == "legacy":
            return ArchiveCheckResult(
                True,
                f"state at block {deep} available; state at block {early} needs a legacy history node "
                f"that is not configured ({early_detail})",
            )
        return ArchiveCheckResult(
            None,
            f"state at block {deep} available, but not at block {early} ({early_detail}): either an archive node "
            f"whose early chain history is served elsewhere, or a full node with a very long pruning window",
        )

    @staticmethod
    def _undetermined_detail(kind: str, block: int, detail: str) -> str:
        if kind == "indexing":
            return f"state history is still being indexed ({detail})"
        if kind == "legacy":
            return f"state at block {block} needs a legacy history node ({detail})"
        return f"eth_getBalance at block {block} failed: {detail}"

    def discover_method(self, method: str) -> DiscoveryResult:
        def check_response() -> DiscoveryResult:
            keywords = ["not supported", "unsupported"]

            # Some providers return 400 for missing params, so we want to ignore that error
            if response.status_code not in [200, 400]:
                return DiscoveryResult(method, None, f"HTTP error {response.status_code}", request_failed=True)
            try:
                if "error" in response.json:
                    error_code = response.json["error"]["code"]
                    # Some providers return -32600 or -32604 for unsupported methods
                    if error_code in [-32600, -32604]:
                        for keyword in keywords:
                            if keyword in response.json["error"]["message"].lower():
                                return DiscoveryResult(method, False)
                    if error_code == -32601:
                        return DiscoveryResult(method, False)
                    if error_code == -32602:
                        return DiscoveryResult(method, True)
                    return DiscoveryResult(
                        method,
                        None,
                        f"Unable to determine. Unknown error {response.json['error']['code']}: "
                        f"{response.json['error']['message']}",
                    )
                return DiscoveryResult(method, True)
            except ValueError:
                return DiscoveryResult(method, None, f"Value error {response.json}")

        try:
            response = self._post(method, [])
            try:
                return check_response()
            finally:
                _drain(response)
        except TimeoutError as e:
            return DiscoveryResult(method, None, f"HTTP Timeout Exception: {e}", request_failed=True)
        except HttpStatusError as e:
            return DiscoveryResult(method, None, f"HTTP error {e.code}", request_failed=True)


def _drain(response: t.Any) -> None:
    """Read the rest of a response so its connection goes back to the pool even if nothing else reads it."""
    try:
        response.content
    except Exception:
        response.release()


def _retry_after(response: t.Any) -> float | None:
    """The delay a 429 response asks for, if it gives one in seconds."""
    try:
        value = response.get("Retry-After")
        return max(0.0, float(value)) if value is not None else None
    except (AttributeError, TypeError, ValueError):  # missing, or an HTTP date, which is rare for 429
        return None


def exception_message(e: BaseException) -> str:
    return f"{type(e).__name__}: {e}" if str(e) else type(e).__name__


def endpoint_host(endpoint: str) -> str:
    """The endpoint's scheme, host and port: many provider URLs carry an access key in the path or query."""
    url = urlsplit(endpoint)
    netloc = url.netloc.rsplit("@", 1)[-1]  # drop any user:password@
    return f"{url.scheme}://{netloc}" if netloc else "unknown"


def _csv_cell(value: t.Any) -> t.Any:
    """Stop spreadsheet apps from running node-supplied text as a formula."""
    if isinstance(value, str) and value.startswith(("=", "+", "-", "@", "\t", "\r")):
        return "'" + value
    return value


def _error_message(response: dict) -> str:
    error = response.get("error")
    if isinstance(error, dict):
        return f"{error.get('code')}: {error.get('message')}"
    return str(error)


def _umask() -> int:
    mask = os.umask(0)
    os.umask(mask)
    return mask


def write_discovery_results(
    path: Path, endpoint: str, archive: ArchiveCheckResult | None, results: list[DiscoveryResult]
) -> None:
    """Write discovery results to a .json or .csv file, sorted by method name.

    Only the endpoint's scheme and host are written: many provider URLs carry an access key in the path.
    The file is written next to its destination first and then moved into place, so an interrupted run
    does not leave a partial file behind.
    """
    host = endpoint_host(endpoint)
    rows = sorted(results, key=lambda r: r.method)
    # write through a symlink to its target rather than replacing the link
    path = Path(os.path.realpath(path))
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        # mkstemp creates the file readable by the owner only: keep an existing file's mode, else the usual one
        os.chmod(tmp_name, stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o666 & ~_umask())
        with os.fdopen(fd, "wb") as f:
            if path.suffix.lower() == ".json":
                data = {
                    "endpoint_host": host,
                    "archive": (
                        None if archive is None else {"is_archive": archive.is_archive, "detail": archive.detail}
                    ),
                    "methods": [{"method": r.method, "supported": r.supported, "error": r.error_message} for r in rows],
                }
                f.write(json.dumps(data, option=json.OPT_INDENT_2))
            else:
                text = io.StringIO(newline="")
                writer = csv.writer(text)
                writer.writerow(["method", "supported", "error"])
                if archive is not None:
                    writer.writerow(["(archive node)", archive.is_archive, _csv_cell(archive.detail)])
                for r in rows:
                    writer.writerow([_csv_cell(r.method), r.supported, _csv_cell(r.error_message or "")])
                f.write(text.getvalue().encode("utf-8"))
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise
