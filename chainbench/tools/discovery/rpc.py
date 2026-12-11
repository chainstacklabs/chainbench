import csv
import os
import typing as t
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator
from urllib.parse import urlsplit

import orjson as json
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from chainbench.util.http import HttpClient, HttpErrorLevel, HttpStatusError

__location__ = os.path.realpath(os.path.join(os.getcwd(), os.path.dirname(__file__)))


class TooManyRequestsError(Exception):
    pass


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
    # Full (non-archive) nodes keep state for roughly the latest 128 blocks (geth) up to ~90k blocks
    # (erigon, reth default pruning), so state this far back is only served by archive nodes. A chain must be
    # at least this many blocks long for the check to tell the two apart.
    ARCHIVE_CHECK_MIN_BLOCKS = 100_000
    ARCHIVE_CHECK_BLOCK = 1
    ARCHIVE_CHECK_ADDRESS = "0x0000000000000000000000000000000000000000"
    # Lowercase fragments of the errors clients return for state they have pruned. Any other error leaves the
    # result undetermined, so rate limits or unsupported methods are not reported as "not an archive node".
    PRUNED_STATE_ERRORS = (
        "missing trie node",  # geth, nethermind, bsc
        "state not available",
        "state is not available",
        "state unavailable",  # besu: world state unavailable
        "historical state",  # geth: historical state ... is not available
        "state histories",
        "pruned",  # reth, erigon
        "not an archive",
        "requires an archive",
        "archive node",
        "header not found",  # some clients for state outside the pruning window
    )
    USER_AGENT = "Mozilla/5.0 (iPad; CPU OS 12_2 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148"

    METHODS_FILE = Path(os.path.join(__location__, "methods.json"))
    CLIENTS_FILE = Path(os.path.join(__location__, "clients.json"))

    def __init__(self, endpoint: str, clients: list[str]):
        self.endpoint = endpoint
        self.clients = clients

        self.methods = self.get_methods_list(clients)
        self.http = HttpClient(self.endpoint, timeout=5, error_level=HttpErrorLevel.ServerError)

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

    @retry(
        retry=retry_if_exception_type(TooManyRequestsError),
        wait=wait_exponential(multiplier=1, min=2, max=10),
        stop=stop_after_attempt(5),
        reraise=True,
    )
    def _rpc(self, method: str, params: list) -> dict:
        """Make a JSON-RPC call and return the decoded response, including any error object."""
        response = self.http.post(
            data={"id": 1, "jsonrpc": "2.0", "method": method, "params": params},
            headers={"User-Agent": self.USER_AGENT},
        )
        if response.status_code == 429:
            raise TooManyRequestsError("rate limited (HTTP 429)")
        if response.status_code != 200:
            raise ValueError(f"HTTP error {response.status_code}")
        body = response.json
        if not isinstance(body, dict):
            raise ValueError(f"unexpected response to {method}: {body}")
        return body

    @classmethod
    def _is_pruned_state_error(cls, error: t.Any) -> bool:
        message = str(error.get("message", "") if isinstance(error, dict) else error).lower()
        return any(fragment in message for fragment in cls.PRUNED_STATE_ERRORS)

    def _get_balance_at(self, block: int) -> dict:
        return self._rpc("eth_getBalance", [self.ARCHIVE_CHECK_ADDRESS, hex(block)])

    def check_archive(self) -> ArchiveCheckResult:
        """Check whether the endpoint serves historical state, i.e. is an archive node.

        Asks for an account balance at block 1. Nodes that prune historical state answer with an error
        such as "missing trie node" or "state not available"; archive nodes return the balance. If block 1 is
        refused, a block just outside any default pruning window is tried too: some archive nodes keep the early
        history of their chain elsewhere (e.g. OP Mainnet before Bedrock, Arbitrum One before Nitro).
        """
        try:
            latest_response = self._rpc("eth_blockNumber", [])
            if "error" in latest_response:
                return ArchiveCheckResult(None, f"eth_blockNumber failed: {_error_message(latest_response)}")
            if not isinstance(latest_response.get("result"), str):
                return ArchiveCheckResult(None, f"unexpected eth_blockNumber response: {latest_response}")
            latest = int(latest_response["result"], 16)
            if latest < self.ARCHIVE_CHECK_MIN_BLOCKS:
                return ArchiveCheckResult(
                    None, f"chain has only {latest} blocks, full nodes may still hold all historical state"
                )
            response = self._get_balance_at(self.ARCHIVE_CHECK_BLOCK)
            if "result" in response:
                return ArchiveCheckResult(True, f"state at block {self.ARCHIVE_CHECK_BLOCK} available")
            if "error" not in response:
                return ArchiveCheckResult(None, f"unexpected response: {response}")
            if not self._is_pruned_state_error(response["error"]):
                return ArchiveCheckResult(None, f"eth_getBalance failed: {_error_message(response)}")
            first_error = _error_message(response)

            recent_block = latest - self.ARCHIVE_CHECK_MIN_BLOCKS
            recent = self._get_balance_at(recent_block)
            if "result" in recent:
                return ArchiveCheckResult(
                    None,
                    f"state at block {self.ARCHIVE_CHECK_BLOCK} unavailable ({first_error}) but available at block "
                    f"{recent_block}: either an archive node whose early chain history is served elsewhere, "
                    f"or a node with a long pruning window",
                )
            if "error" in recent and self._is_pruned_state_error(recent["error"]):
                return ArchiveCheckResult(
                    False, f"state at blocks {self.ARCHIVE_CHECK_BLOCK} and {recent_block} unavailable: {first_error}"
                )
            return ArchiveCheckResult(
                None,
                f"state at block {self.ARCHIVE_CHECK_BLOCK} unavailable ({first_error}), "
                f"check at block {recent_block} failed: {_error_message(recent)}",
            )
        except Exception as e:  # never let the archive check stop method discovery
            return ArchiveCheckResult(None, f"{type(e).__name__}: {e}" if str(e) else type(e).__name__)

    @retry(
        retry=retry_if_exception_type(TooManyRequestsError),
        wait=wait_exponential(multiplier=1, min=2, max=10),
        stop=stop_after_attempt(5),
        reraise=True,
    )
    def discover_method(self, method: str) -> DiscoveryResult:
        def check_response() -> DiscoveryResult:
            keywords = ["not supported", "unsupported"]

            if response.status_code == 429:
                raise TooManyRequestsError("rate limited (HTTP 429)")

            # Some providers return 400 for missing params, so we want to ignore that error
            if response.status_code not in [200, 400]:
                return DiscoveryResult(method, None, f"HTTP error {response.status_code}")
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

        data = {
            "id": 1,
            "jsonrpc": "2.0",
            "method": method,
            "params": [],
        }
        try:
            response = self.http.post(data=data, headers={"User-Agent": self.USER_AGENT})
            result = check_response()
            return result
        except TimeoutError as e:
            return DiscoveryResult(method, None, f"HTTP Timeout Exception: {e}")
        except HttpStatusError as e:
            return DiscoveryResult(method, None, f"HTTP error {e.code}")


def _error_message(response: dict) -> str:
    error = response.get("error")
    if isinstance(error, dict):
        return f"{error.get('code')}: {error.get('message')}"
    return str(error)


def write_discovery_results(
    path: Path, endpoint: str, archive: ArchiveCheckResult | None, results: list[DiscoveryResult]
) -> None:
    """Write discovery results to a .json or .csv file, sorted by method name.

    Only the endpoint's scheme and host are written: many provider URLs carry an access key in the path.
    """
    url = urlsplit(endpoint)
    netloc = url.netloc.rsplit("@", 1)[-1]  # drop any user:password@
    host = f"{url.scheme}://{netloc}" if netloc else "unknown"
    rows = sorted(results, key=lambda r: r.method)
    if path.suffix.lower() == ".json":
        data = {
            "endpoint_host": host,
            "archive": None if archive is None else {"is_archive": archive.is_archive, "detail": archive.detail},
            "methods": [{"method": r.method, "supported": r.supported, "error": r.error_message} for r in rows],
        }
        path.write_bytes(json.dumps(data, option=json.OPT_INDENT_2))
    else:
        with path.open("w", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["method", "supported", "error"])
            if archive is not None:
                writer.writerow(["(archive node)", archive.is_archive, archive.detail])
            for r in rows:
                writer.writerow([r.method, r.supported, r.error_message or ""])
