import json
import logging
import typing as t
import unittest
from types import SimpleNamespace

from chainbench.user.jsonrpc import JrpcHttpUser

SKIPPED_SLOT = -32007


class FakeResponse:
    """The parts of Locust's ResponseContextManager that check_json_rpc_response uses."""

    def __init__(self, body: t.Any) -> None:
        self.text = json.dumps(body)
        self.failures: list[str] = []

    def json(self) -> t.Any:
        return json.loads(self.text)

    def failure(self, message: str) -> None:
        self.failures.append(message)


def check(body: t.Any, exclusions: list[int] | None = None) -> list[str]:
    """Run check_json_rpc_response on a response with the given body and return the failures it reported."""
    user = SimpleNamespace(
        logger=logging.getLogger("test"),
        rpc_error_code_exclusions=[SKIPPED_SLOT] if exclusions is None else exclusions,
    )
    response = FakeResponse(body)
    JrpcHttpUser.check_json_rpc_response(user, response, name="getBlock")  # type: ignore[arg-type]
    return response.failures


def error(code: int, message: str = "error", request_id: int = 1) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def result(value: t.Any = 1, request_id: int = 1) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "result": value}


class CheckJsonRpcResponseTests(unittest.TestCase):
    def test_result_is_not_a_failure(self) -> None:
        self.assertEqual(check(result()), [])

    def test_excluded_error_code_is_not_a_failure(self) -> None:
        self.assertEqual(check(error(SKIPPED_SLOT, "Slot 1 was skipped")), [])

    def test_other_error_code_is_a_failure_with_its_code_and_message(self) -> None:
        self.assertEqual(
            check(error(-32000, "header not found")),
            ["Response for getBlock has a JSON-RPC error -32000 - header not found"],
        )

    def test_error_code_is_a_failure_when_nothing_is_excluded(self) -> None:
        self.assertEqual(len(check(error(SKIPPED_SLOT), exclusions=[])), 1)

    def test_error_without_a_code_is_unspecified(self) -> None:
        body = {"jsonrpc": "2.0", "id": 1, "error": {"message": "no code"}}

        self.assertEqual(check(body), ["Unspecified JSON-RPC error"])

    def test_response_without_result_or_error_is_a_failure(self) -> None:
        self.assertEqual(check({"jsonrpc": "2.0", "id": 1}), ["Response for getBlock call has no result"])

    def test_batch_with_results_and_an_excluded_error_is_not_a_failure(self) -> None:
        body = [result(request_id=0), error(SKIPPED_SLOT, request_id=1), result(request_id=2)]

        self.assertEqual(check(body), [])

    def test_batch_of_excluded_errors_only_is_not_a_failure(self) -> None:
        self.assertEqual(check([error(SKIPPED_SLOT, request_id=0), error(SKIPPED_SLOT, request_id=1)]), [])

    def test_batch_with_an_excluded_and_another_error_reports_the_other(self) -> None:
        body = [error(SKIPPED_SLOT, request_id=0), error(-32602, "invalid params", request_id=1)]

        self.assertEqual(check(body), ["Response for getBlock has a JSON-RPC error -32602 - invalid params"])


if __name__ == "__main__":
    unittest.main()
