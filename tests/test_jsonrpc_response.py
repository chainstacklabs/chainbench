import contextlib
import json
import logging
import typing as t
import unittest
from unittest import mock

from chainbench.user.jsonrpc import JrpcHttpUser
from chainbench.util.jsonrpc import RpcCall

SKIPPED_SLOT = -32007


class FakeResponse:
    """The parts of Locust's ResponseContextManager that check_json_rpc_response uses."""

    def __init__(self, body: t.Any) -> None:
        self.text = json.dumps(body)
        self.failures: list[str] = []
        self.status_code = 200

    def json(self) -> t.Any:
        return json.loads(self.text)

    def failure(self, message: str) -> None:
        self.failures.append(message)


def check(body: t.Any, exclusions: list[int] | None = None) -> list[str]:
    """Run check_json_rpc_response on a response with the given body and return the failures it reported."""
    response = FakeResponse(body)
    make_user(exclusions).check_json_rpc_response(response, name="getBlock")  # type: ignore[arg-type]
    return response.failures


def make_user(exclusions: list[int] | None = None) -> JrpcHttpUser:
    """A user for calling the response checks, without the Locust environment a running user needs."""
    user = JrpcHttpUser.__new__(JrpcHttpUser)
    user.logger = logging.getLogger("test")
    user.rpc_error_code_exclusions = [SKIPPED_SLOT] if exclusions is None else exclusions
    return user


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

        self.assertEqual(check(body), ["Response for getBlock has JSON-RPC errors -32602"])


def check_batch(body: t.Any, calls: int = 3, raw: str | None = None) -> list[str]:
    """Run check_json_rpc_batch_response for a batch of ``calls`` calls and return the failures it reported."""
    response = FakeResponse(body)
    if raw is not None:
        response.text = raw
    make_user().check_json_rpc_batch_response(response, name="Batch", expected_ids=range(calls))  # type: ignore
    return response.failures


class CheckJsonRpcBatchResponseTests(unittest.TestCase):
    def test_batch_of_results_is_not_a_failure(self) -> None:
        self.assertEqual(check_batch([result(request_id=i) for i in range(3)]), [])

    def test_responses_in_any_order_are_accepted(self) -> None:
        self.assertEqual(check_batch([result(request_id=i) for i in (2, 0, 1)]), [])

    def test_one_error_is_reported_with_its_code(self) -> None:
        body = [result(request_id=0), error(-32000, request_id=1), result(request_id=2)]

        self.assertEqual(check_batch(body), ["Response for Batch has JSON-RPC errors -32000"])

    def test_every_distinct_error_code_is_reported(self) -> None:
        body = [error(-32602, request_id=0), error(-32000, request_id=1), error(-32000, request_id=2)]

        self.assertEqual(check_batch(body), ["Response for Batch has JSON-RPC errors -32000, -32602"])

    def test_message_does_not_depend_on_how_many_calls_failed(self) -> None:
        one = check_batch([error(-32000, request_id=0), result(request_id=1), result(request_id=2)])
        two = check_batch([error(-32000, request_id=0), error(-32000, request_id=1), result(request_id=2)])

        self.assertEqual(one, two)

    def test_error_after_the_first_kilobyte_is_found(self) -> None:
        body = [result("0x" + "ab" * 2048, request_id=0), result(request_id=1), error(-32000, request_id=2)]

        self.assertEqual(check_batch(body), ["Response for Batch has JSON-RPC errors -32000"])
        # check_json_rpc_response hands a batch to the batch check, so it finds the error too
        self.assertEqual(check(body), ["Response for getBlock has JSON-RPC errors -32000"])

    def test_missing_response_is_reported(self) -> None:
        self.assertEqual(
            check_batch([result(request_id=0), result(request_id=2)]), ["Response for Batch has missing responses"]
        )

    def test_duplicate_response_is_reported(self) -> None:
        body = [result(request_id=2), result(None, request_id=0), result(request_id=1), result(request_id=2)]

        self.assertEqual(check_batch(body), ["Response for Batch has duplicate responses"])

    def test_null_result_in_any_order_is_accepted(self) -> None:
        body = [result(request_id=2), result(None, request_id=0), result(request_id=1)]

        self.assertEqual(check_batch(body), [])

    def test_response_with_an_id_that_was_not_sent_is_reported(self) -> None:
        body = [result(request_id=i) for i in (0, 1, 2, 7)]

        self.assertEqual(check_batch(body), ["Response for Batch has responses with unexpected ids"])

    def test_duplicate_in_place_of_a_missing_response_reports_both(self) -> None:
        body = [result(request_id=0), result(request_id=1), result(request_id=1)]

        self.assertEqual(check_batch(body), ["Response for Batch has missing responses; duplicate responses"])

    def test_item_without_result_or_error_is_reported(self) -> None:
        body = [result(request_id=0), {"jsonrpc": "2.0", "id": 1}, result(request_id=2)]

        self.assertEqual(check_batch(body), ["Response for Batch has calls without a result"])

    def test_item_that_is_not_json_rpc_is_reported(self) -> None:
        body = [result(request_id=0), {"id": 1, "result": 1}, result(request_id=2)]

        self.assertEqual(check_batch(body), ["Response for Batch has items that are not JSON-RPC; missing responses"])

    def test_single_error_for_the_whole_batch_is_reported(self) -> None:
        body = {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "batch too large"}}

        self.assertEqual(
            check_batch(body),
            ["Response for Batch has a single response instead of a batch; JSON-RPC errors -32600; missing responses"],
        )

    def test_excluded_errors_are_not_failures(self) -> None:
        body = [error(SKIPPED_SLOT, request_id=0), result(request_id=1), error(SKIPPED_SLOT, request_id=2)]

        self.assertEqual(check_batch(body), [])

    def test_invalid_json_is_reported(self) -> None:
        self.assertEqual(check_batch(None, raw="[{"), ["Response for Batch is not valid JSON"])

    def test_json_that_is_not_a_batch_is_reported(self) -> None:
        self.assertEqual(check_batch(None, raw="42"), ["Response for Batch is not a JSON-RPC batch"])

    def test_empty_response_is_reported(self) -> None:
        self.assertEqual(check_batch(None, raw=""), ["Response for Batch is empty"])

    def test_batch_request_checks_for_a_response_to_every_call(self) -> None:
        user = make_user()
        response = FakeResponse([result(request_id=0), result(request_id=1)])
        user.client = mock.Mock()
        user.client.request.return_value = contextlib.nullcontext(response)

        user.make_batch_rpc_call([RpcCall("eth_blockNumber") for _ in range(3)])

        self.assertEqual(response.failures, ["Response for Batch RPC (3) has missing responses"])


if __name__ == "__main__":
    unittest.main()
