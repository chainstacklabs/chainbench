import logging
import typing as t
from collections import Counter

import orjson as json
from locust import tag, task
from locust.contrib.fasthttp import ResponseContextManager

from chainbench.user.http import HttpUser
from chainbench.util.jsonrpc import (
    RpcCall,
    expand_rpc_calls,
    generate_batch_request_body,
)


class JrpcHttpUser(HttpUser):
    """Extension of HttpUser to provide JsonRPC support."""

    abstract = True
    rpc_path = ""
    rpc_error_code_exclusions: list[int] = []
    rpc_calls: dict[t.Callable, int] = {}  # To be populated in the subclass load profile
    calls_per_batch = 10  # default requests to include in a batch request

    def __init__(self, environment: t.Any):
        self.calls_per_batch = environment.parsed_options.batch_size
        super().__init__(environment)

    @tag("single")
    @task
    def rpc_call_task(self) -> None:
        self.method_to_task_function(self.environment.parsed_options.method)(self)

    @tag("batch")
    @task
    def batch_rpc_call_task(self) -> None:
        rpc_calls = {getattr(self, method.__name__): weight for method, weight in self.rpc_calls.items()}
        self.make_random_batch_rpc_call(
            rpc_calls,
            calls_per_batch=self.calls_per_batch,
        )

    @tag("batch_single")
    @task
    def batch_single_rpc_call_task(self) -> None:
        rpc_call: RpcCall = self.method_to_rpc_call(self.environment.parsed_options.method)(self)
        rpc_calls = [rpc_call for _ in range(self.calls_per_batch)]
        self.make_batch_rpc_call(
            rpc_calls,
        )

    @classmethod
    def method_to_rpc_call(cls, method: str) -> t.Callable:
        method_name = cls.method_to_function_name(method)
        return getattr(cls, method_name)

    def _is_excluded_error(self, error: t.Any) -> bool:
        """Whether a JSON-RPC error is an expected answer, e.g. a skipped slot on Solana."""
        return isinstance(error, dict) and error.get("code") in self.rpc_error_code_exclusions

    def check_json_rpc_response(self, response: ResponseContextManager, name: str) -> None:
        """Mark the response as failed unless it is a JSON-RPC response with a result or an excluded error.

        Only the start of a single response is searched for "error" and "result", so that large responses are not
        parsed on every request. A batch response is checked item by item, see check_json_rpc_batch_response.
        """
        CHUNK_SIZE = 1024
        if response.text is None:
            self.logger.error(f"Response for {name} is empty")
            response.failure(f"Response for {name} is empty")
            return
        data = response.text[:CHUNK_SIZE]
        if data.lstrip().startswith("["):
            self.check_json_rpc_batch_response(response, name)
            return
        if "jsonrpc" not in data:
            self.logger.error(f"Response for {name} is not a JSON-RPC: {response.text}")
            response.failure(f"Response for {name} is not a JSON-RPC")
            return

        if "error" in data:
            try:
                body = json.loads(response.text)
            except json.JSONDecodeError:
                self.logger.error(f"Response for {name} is not valid JSON: {response.text}")
                response.failure(f"Response for {name} is not valid JSON")
                return
            if isinstance(body, dict) and "error" in body:
                error = body["error"]
                if self._is_excluded_error(error):
                    self.logger.debug(f"Response for {name} has an excluded JSON-RPC error: {error}")
                    return
                if isinstance(error, dict) and "code" in error:
                    self.logger.error(f"Response for {name} has a JSON-RPC error: {response.text}")
                    response.failure(
                        f"Response for {name} has a JSON-RPC error {error['code']} - {error.get('message')}"
                    )
                    return
                response.failure("Unspecified JSON-RPC error")
                self.logger.error(f"Unspecified JSON-RPC error: {response.text}")
                return

        if "result" not in data:
            response.failure(f"Response for {name} call has no result")
            self.logger.error(f"Response for {name} call has no result: {response.text}")

    def check_json_rpc_batch_response(
        self, response: ResponseContextManager, name: str, expected_ids: t.Collection[int] | None = None
    ) -> None:
        """Check every item of a batch response, and that there is exactly one for each id in ``expected_ids``.

        The failure message names the kinds of problems and the distinct error codes, and the log gives the counts:
        Locust groups failures by message, so counts in the message would add a row for every combination of them.
        """
        if not response.text:
            self.logger.error(f"Response for {name} is empty")
            response.failure(f"Response for {name} is empty")
            return
        try:
            body = json.loads(response.text)
        except json.JSONDecodeError:
            self.logger.error(f"Response for {name} is not valid JSON: {response.text}")
            response.failure(f"Response for {name} is not valid JSON")
            return

        problems: list[str] = []
        # A server may answer a whole batch with a single error, e.g. when the batch is too large
        if isinstance(body, dict):
            problems.append("a single response instead of a batch")
            items: list = [body]
        elif isinstance(body, list):
            items = body
        else:
            self.logger.error(f"Response for {name} is not a JSON-RPC batch: {response.text}")
            response.failure(f"Response for {name} is not a JSON-RPC batch")
            return

        error_codes: Counter[t.Any] = Counter()
        unspecified_errors = not_json_rpc = without_result = 0
        ids: Counter[int | str] = Counter()
        for item in items:
            if not isinstance(item, dict) or "jsonrpc" not in item:
                not_json_rpc += 1
                continue
            if isinstance(item.get("id"), (int, str)):
                ids[item["id"]] += 1
            if "error" in item:
                error = item["error"]
                if self._is_excluded_error(error):
                    self.logger.debug(f"Response for {name} has an excluded JSON-RPC error: {error}")
                elif isinstance(error, dict) and "code" in error:
                    error_codes[error["code"]] += 1
                else:
                    unspecified_errors += 1
            elif "result" not in item:
                without_result += 1
        missing = duplicates = unexpected = 0
        if expected_ids is not None:
            expected: Counter[int | str] = Counter(expected_ids)
            missing = sum((expected - ids).values())
            # Replies beyond one per call: a second reply to a call, or a reply with an id that was never sent
            for request_id, count in (ids - expected).items():
                if request_id in expected:
                    duplicates += count
                else:
                    unexpected += count

        counts: list[str] = []
        if error_codes:
            problems.append("JSON-RPC errors " + ", ".join(str(code) for code in sorted(error_codes, key=str)))
            counts += [f"error {code} x{count}" for code, count in sorted(error_codes.items(), key=lambda i: str(i[0]))]
        for count, problem in (
            (unspecified_errors, "unspecified JSON-RPC errors"),
            (not_json_rpc, "items that are not JSON-RPC"),
            (without_result, "calls without a result"),
            (missing, "missing responses"),
            (duplicates, "duplicate responses"),
            (unexpected, "responses with unexpected ids"),
        ):
            if count:
                problems.append(problem)
                counts.append(f"{problem} x{count}")
        if problems:
            total = f" of {len(expected_ids)} calls" if expected_ids is not None else ""
            self.logger.error(f"Response for {name}{total}: {'; '.join(counts or problems)}")
            self.logger.debug(f"Response for {name}: {response.text}")
            response.failure(f"Response for {name} has {'; '.join(problems)}")

    def make_rpc_call(
        self,
        rpc_call: RpcCall | None = None,
        method: str | None = None,
        params: list[t.Any] | dict | None = None,
        name: str | None = None,
        path: str = "",
    ) -> None:
        """Make a JSON-RPC call."""
        if rpc_call is None:
            if method is None:
                raise ValueError("Either rpc_call or method must be provided")
            else:
                rpc_call = RpcCall(method, params)
        if name is None:
            name = rpc_call.method

        with self.client.request(
            "POST", self.rpc_path + path, json=rpc_call.request_body(), name=name, catch_response=True
        ) as response:
            self.check_http_error(response)
            self.check_json_rpc_response(response, name=name)
            if logging.getLogger("locust").level == logging.DEBUG:
                self.logger.debug(f"jsonrpc: {rpc_call.method} - params: {rpc_call.params}, response: {response.text}")
            else:
                self.logger.info(f"jsonrpc: {rpc_call.method} - params: {rpc_call.params}")

    def make_batch_rpc_call(self, rpc_calls: list[RpcCall], name: str = "", path: str = "") -> None:
        """Make a Batch JSON-RPC call."""

        if name == "":
            name = f"Batch RPC ({len(rpc_calls)})"

        headers = {"Content-Type": "application/json", "accept": "application/json"}

        with self.client.request(
            "POST",
            self.rpc_path + path,
            data=generate_batch_request_body(rpc_calls),
            name=name,
            catch_response=True,
            headers=headers,
        ) as response:
            self.check_http_error(response)
            # Requests in a batch have the ids 0 to len(rpc_calls) - 1, see generate_batch_request_body
            self.check_json_rpc_batch_response(response, name=name, expected_ids=range(len(rpc_calls)))

    def make_random_batch_rpc_call(
        self,
        weighted_rpc_calls: dict[t.Callable[[], RpcCall], int],
        calls_per_batch: int,
        name: str = "",
        path: str = "",
    ) -> None:
        """Make a Batch JSON-RPC call."""
        rpc_calls: list[RpcCall] = expand_rpc_calls(weighted_rpc_calls)
        random_rpc_calls: list[RpcCall] = self.rng.choices(rpc_calls, k=calls_per_batch)

        self.make_batch_rpc_call(random_rpc_calls, name=name, path=path)
