import base64
import hashlib
import itertools
import struct
import time
import unittest
from types import SimpleNamespace

import gevent
import orjson as json
from gevent.server import StreamServer
from locust.env import Environment

from chainbench.user.protocol.ethereum import EthSubscribe
from chainbench.user.wss import WSConnectionLost, WssJrpcUser

WS_GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class StubWebSocketServer:
    """A small JSON-RPC WebSocket server.

    eth_subscribe answers with a new subscription id and then sends one notification for it. eth_unsubscribe answers
    true for an id it handed out on that connection, and an error otherwise. "drop_connection" closes the connection
    without answering.
    """

    def __init__(self):
        self.server = StreamServer(("127.0.0.1", 0), self.handle)
        self.server.start()
        self.url = f"ws://127.0.0.1:{self.server.server_port}"
        self.connections = 0
        self.subscribed: list[str] = []
        self.unsubscribed: list[str] = []
        self.unsubscribe_errors = 0
        self._ids = itertools.count(1)

    def stop(self):
        self.server.stop(timeout=1)

    def handle(self, sock, _address):
        self.connections += 1
        reader = sock.makefile("rb")
        try:
            if not self.handshake(sock, reader):
                return
            live: set[str] = set()
            while True:
                opcode, payload = self.read_frame(reader)
                if opcode is None or opcode == 0x8:
                    if opcode == 0x8:
                        self.send_frame(sock, 0x8, payload[:2])
                    return
                if opcode != 0x1:
                    continue
                request = json.loads(payload)
                method, request_id = request["method"], request["id"]
                if method == "drop_connection":
                    return
                if method == "eth_subscribe":
                    subscription_id = f"0x{next(self._ids):x}"
                    live.add(subscription_id)
                    self.subscribed.append(subscription_id)
                    self.send_json(sock, {"jsonrpc": "2.0", "id": request_id, "result": subscription_id})
                    notification = {
                        "jsonrpc": "2.0",
                        "method": "eth_subscription",
                        "params": {"subscription": subscription_id, "result": {}},
                    }
                    self.send_json(sock, notification)
                elif method == "eth_unsubscribe":
                    subscription_id = request["params"][0]
                    if subscription_id in live:
                        live.discard(subscription_id)
                        self.unsubscribed.append(subscription_id)
                        self.send_json(sock, {"jsonrpc": "2.0", "id": request_id, "result": True})
                    else:
                        self.unsubscribe_errors += 1
                        error = {"code": -32000, "message": "subscription not found"}
                        self.send_json(sock, {"jsonrpc": "2.0", "id": request_id, "error": error})
        except OSError:
            pass
        finally:
            reader.close()
            sock.close()

    @staticmethod
    def handshake(sock, reader) -> bool:
        key = None
        while True:
            line = reader.readline()
            if not line:
                return False
            if line in (b"\r\n", b"\n"):
                break
            name, _, value = line.decode().partition(":")
            if name.strip().lower() == "sec-websocket-key":
                key = value.strip().encode()
        if key is None:
            return False
        accept = base64.b64encode(hashlib.sha1(key + WS_GUID).digest()).decode()
        sock.sendall(
            (
                "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
            ).encode()
        )
        return True

    @staticmethod
    def read_frame(reader) -> tuple[int | None, bytes]:
        header = reader.read(2)
        if len(header) < 2:
            return None, b""
        opcode, length = header[0] & 0x0F, header[1] & 0x7F
        if length == 126:
            (length,) = struct.unpack(">H", reader.read(2))
        elif length == 127:
            (length,) = struct.unpack(">Q", reader.read(8))
        mask = reader.read(4) if header[1] & 0x80 else b"\x00" * 4
        data = reader.read(length)
        return opcode, bytes(byte ^ mask[i % 4] for i, byte in enumerate(data))

    @staticmethod
    def send_frame(sock, opcode: int, payload: bytes):
        length = len(payload)
        if length < 126:
            header = struct.pack(">BB", 0x80 | opcode, length)
        elif length < 65536:
            header = struct.pack(">BBH", 0x80 | opcode, 126, length)
        else:
            header = struct.pack(">BBQ", 0x80 | opcode, 127, length)
        sock.sendall(header + payload)

    def send_json(self, sock, message: dict):
        self.send_frame(sock, 0x1, json.dumps(message))


class SubscriptionUser(WssJrpcUser):
    subscriptions = [
        EthSubscribe(["newHeads"]),
        EthSubscribe(["newPendingTransactions"]),
    ]
    reconnect_initial_delay = 0.05
    reconnect_max_delay = 0.2

    def get_notification_name(self, parsed_response: dict):
        return self.get_subscription(parsed_response["params"]["subscription"]).subscribe_rpc_call.params[0]


def wait_for(condition, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        gevent.sleep(0.01)
    return condition()


class WssUserTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.server = StubWebSocketServer()
        self.addCleanup(self.server.stop)
        self.environment = Environment(user_classes=[SubscriptionUser])
        self.environment.parsed_options = SimpleNamespace(host=self.server.url)
        self.events: list[dict] = []
        self.environment.events.request.add_listener(lambda **kwargs: self.events.append(kwargs))

    def make_user(self, **attributes) -> SubscriptionUser:
        user = SubscriptionUser(self.environment)
        for name, value in attributes.items():
            setattr(user, name, value)
        self.addCleanup(self.cleanup_user, user)
        return user

    @staticmethod
    def cleanup_user(user: WssJrpcUser):
        user._running = False
        user.disconnect()

    def events_named(self, name: str, failed: bool | None = None) -> list[dict]:
        return [
            event
            for event in self.events
            if event["name"] == name and (failed is None or (event["exception"] is not None) == failed)
        ]

    @staticmethod
    def all_subscribed(user: WssJrpcUser) -> bool:
        return all(subscription.subscribed for subscription in user.subscriptions)


class SubscriptionStateTests(WssUserTestCase):
    def test_users_have_separate_subscription_state(self):
        first, second = self.make_user(), self.make_user()

        self.assertIsNot(first.subscriptions, second.subscriptions)
        self.assertIsNot(first.subscriptions[0], SubscriptionUser.subscriptions[0])
        self.assertIsNot(first.subscription_ids_to_index, second.subscription_ids_to_index)

        first.on_start()
        second.on_start()
        self.assertTrue(wait_for(lambda: self.all_subscribed(first) and self.all_subscribed(second)))

        first_ids = {s.subscription_id for s in first.subscriptions}
        second_ids = {s.subscription_id for s in second.subscriptions}
        self.assertEqual(len(first_ids), 2)
        self.assertEqual(len(second_ids), 2)
        self.assertFalse(first_ids & second_ids)
        self.assertEqual(set(first.subscription_ids_to_index), first_ids)
        self.assertEqual(set(second.subscription_ids_to_index), second_ids)
        # The definitions on the class are untouched
        self.assertTrue(all(s.subscription_id is None for s in SubscriptionUser.subscriptions))

    def test_every_user_unsubscribes_its_own_ids(self):
        users = [self.make_user() for _ in range(5)]
        for user in users:
            user.on_start()
        self.assertTrue(wait_for(lambda: all(self.all_subscribed(user) for user in users)))

        started = time.monotonic()
        for user in users:
            user.on_stop()

        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(sorted(self.server.unsubscribed), sorted(self.server.subscribed))
        self.assertEqual(self.server.unsubscribe_errors, 0)
        self.assertEqual([e for e in self.events if e["request_type"] == "WSJrpcErr"], [])
        self.assertEqual(len(self.events_named("eth_unsubscribe", failed=False)), 10)
        for user in users:
            self.assertFalse(user.subscription_ids_to_index)
            self.assertFalse(any(s.subscribed for s in user.subscriptions))

    def test_notifications_are_named_after_their_subscription(self):
        user = self.make_user()
        user.on_start()
        self.assertTrue(wait_for(lambda: len([e for e in self.events if e["request_type"] == "WSNotif"]) == 2))

        names = sorted(e["name"] for e in self.events if e["request_type"] == "WSNotif")
        self.assertEqual(names, ["newHeads", "newPendingTransactions"])

    def test_unsubscribe_all_skips_unconfirmed_subscriptions(self):
        user = self.make_user()
        sent = []
        user.send = lambda **kwargs: sent.append(kwargs)  # type: ignore[method-assign]
        user.subscriptions[1].subscription_id = "0xabc"

        user.unsubscribe_all()

        self.assertEqual(sent, [{"method": "eth_unsubscribe", "params": ["0xabc"], "subscription_index": 1}])

    def test_error_response_forgets_the_request(self):
        user = self.make_user()
        user.send(method="eth_unsubscribe", params=["0x1"])
        request_id = next(iter(user._requests))

        user.on_message(json.dumps({"jsonrpc": "2.0", "id": request_id, "error": {"code": -32000, "message": "x"}}))

        self.assertEqual(user._requests, {})
        self.assertEqual(self.events_named("JsonRPC Error -32000")[0]["request_type"], "WSJrpcErr")


class ReconnectTests(WssUserTestCase):
    def test_reconnects_and_resubscribes_after_the_server_drops_the_connection(self):
        user = self.make_user()
        user.on_start()
        self.assertTrue(wait_for(lambda: self.all_subscribed(user)))
        old_ids = {s.subscription_id for s in user.subscriptions}

        user.send(method="drop_connection")

        self.assertTrue(wait_for(lambda: self.server.connections == 2 and self.all_subscribed(user)))
        self.assertTrue(wait_for(lambda: len([e for e in self.events if e["request_type"] == "WSNotif"]) == 4))
        new_ids = {s.subscription_id for s in user.subscriptions}
        self.assertFalse(old_ids & new_ids)
        self.assertEqual(set(user.subscription_ids_to_index), new_ids)

        self.assertEqual(len(self.events_named("WebSocket Connection", failed=True)), 1)
        self.assertEqual(len(self.events_named("Reconnect", failed=False)), 1)
        lost = self.events_named("drop_connection", failed=True)
        self.assertEqual(len(lost), 1)
        self.assertIsInstance(lost[0]["exception"], WSConnectionLost)
        self.assertEqual(user._requests, {})

        started = time.monotonic()
        user.on_stop()
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(sorted(self.server.unsubscribed), sorted(new_ids))

    def test_unreachable_server_is_retried_with_backoff_then_given_up(self):
        user = self.make_user(reconnect_max_attempts=4)
        user.on_start()
        self.assertTrue(wait_for(lambda: self.all_subscribed(user)))
        self.server.stop()

        user.send(method="drop_connection")

        self.assertTrue(wait_for(lambda: user._ws_greenlet is not None and user._ws_greenlet.dead))
        attempts = self.events_named("Reconnect")
        self.assertEqual(len(attempts), 4)
        self.assertTrue(all(attempt["exception"] is not None for attempt in attempts))
        self.assertFalse(any(s.subscribed for s in user.subscriptions))
        self.assertEqual(user._requests, {})

        started = time.monotonic()
        user.on_stop()
        self.assertLess(time.monotonic() - started, 1)

    def test_backoff_doubles_up_to_the_maximum(self):
        user = self.make_user(reconnect_max_attempts=4)
        user._running = True
        user._host = self.server.url
        self.server.stop()
        sleeps = []
        original_sleep = gevent.sleep

        def record_sleep(seconds=0):
            sleeps.append(seconds)
            original_sleep(0)

        gevent.sleep = record_sleep
        try:
            self.assertFalse(user.reconnect())
        finally:
            gevent.sleep = original_sleep

        self.assertEqual(sleeps, [0.05, 0.1, 0.2, 0.2])

    def test_no_reconnect_while_stopping(self):
        user = self.make_user()
        user.on_start()
        self.assertTrue(wait_for(lambda: self.all_subscribed(user)))
        user._stopping = True

        user.send(method="drop_connection")

        self.assertTrue(wait_for(lambda: user._ws_greenlet is not None and user._ws_greenlet.dead))
        self.assertEqual(self.server.connections, 1)
        self.assertEqual(self.events_named("Reconnect"), [])
        self.assertEqual(user._requests, {})


if __name__ == "__main__":
    unittest.main()
