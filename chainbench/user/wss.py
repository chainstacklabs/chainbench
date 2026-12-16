import copy
import logging
import time

import gevent
import orjson as json
from gevent import Greenlet, Timeout
from locust import User, task
from locust.env import Environment
from orjson import JSONDecodeError
from websocket import (
    WebSocket,
    WebSocketConnectionClosedException,
    WebSocketException,
    create_connection,
)

from chainbench.util.jsonrpc import RpcCall
from chainbench.util.rng import UserRandom, UserRngAttribute, warn_if_rng_overridden

# Errors that mean the connection is gone: websocket-client raises WebSocketException subclasses, and the socket
# itself raises OSError (connection reset, broken pipe, TLS errors, failed name lookups).
CONNECTION_ERRORS = (WebSocketException, OSError)


class WSConnectionLost(Exception):
    """The connection closed before the answer to a request arrived."""


class WSSubscription:
    def __init__(self, subscribe_method: str, subscribe_params: dict | list, unsubscribe_method: str):
        self.subscribe_rpc_call: RpcCall = RpcCall(subscribe_method, subscribe_params)
        self.unsubscribe_method: str = unsubscribe_method
        self.subscribed: bool = False
        self._subscription_id: int | str | None = None

    @property
    def subscription_id(self):
        return self._subscription_id

    @subscription_id.setter
    def subscription_id(self, value: int | str):
        self._subscription_id = value
        self.subscribed = True

    @subscription_id.deleter
    def subscription_id(self):
        self._subscription_id = None
        self.subscribed = False


class WSRequest:
    def __init__(self, rpc_call: RpcCall, start_time: int, subscription_index: int | None = None):
        self.rpc_call = rpc_call
        self.start_time = start_time
        self.subscription_index = subscription_index


class WssJrpcUser(User):
    abstract = True
    logger = logging.getLogger(__name__)

    # This user's random number generator, set in __init__ (see chainbench/util/rng.py)
    rng = UserRngAttribute()
    # To be populated by subclass. Each user gets its own copy in __init__, because subscription ids belong to
    # one connection.
    subscriptions: list[WSSubscription] = []
    # Maps this user's subscription ids to their index in self.subscriptions, set in __init__
    subscription_ids_to_index: dict[str | int, int]

    # Reconnecting after the server closes the connection. The wait before each attempt starts at
    # reconnect_initial_delay seconds and doubles after each failed attempt, up to reconnect_max_delay.
    # With reconnect_max_attempts set, the user gives up after that many failed attempts in a row.
    reconnect_initial_delay: float = 1.0
    reconnect_max_delay: float = 30.0
    reconnect_max_attempts: int | None = None

    def __init__(self, environment: Environment):
        super().__init__(environment)
        self.subscriptions = copy.deepcopy(type(self).subscriptions)
        self.subscription_ids_to_index = {}
        self._ws: WebSocket | None = None
        self._ws_greenlet: Greenlet | None = None
        self._requests: dict[int, WSRequest] = {}
        self._running: bool = False
        self._stopping: bool = False
        self._host: str | None = None
        warn_if_rng_overridden(type(self))
        self.rng = UserRandom.for_new_user(self)

    def get_subscription(self, subscription_id: str | int):
        return self.subscriptions[self.subscription_ids_to_index[subscription_id]]

    @task
    def dummy_task(self):
        gevent.sleep(3600)

    def on_start(self) -> None:
        self._running = True
        self._stopping = False
        host: str = self.environment.parsed_options.host
        if host.startswith("ws") or host.startswith("wss"):
            self.connect(host)
        else:
            raise ValueError("Invalid host provided. Expected ws or wss protocol")
        self.subscribe_all()

    def on_stop(self) -> None:
        self._stopping = True
        self.unsubscribe_all()
        timeout = Timeout(30)
        timeout.start()
        try:
            while self._requests:
                gevent.sleep(0.1)
        except Timeout:
            self.logger.error("Timeout 30s - Failed to unsubscribe from all subscriptions")
        finally:
            timeout.close()
        self._running = False
        self.disconnect()
        self.logger.debug("Unsubscribed from all subscriptions")

    def connect(self, host: str):
        self._host = host
        self._ws = create_connection(host, skip_utf8_validation=True)
        if self._ws_greenlet is None or self._ws_greenlet.dead:
            self._ws_greenlet = gevent.spawn(self.receive_loop)

    def disconnect(self):
        """Stop the receive loop and close the connection."""
        if self._ws_greenlet is not None and self._ws_greenlet is not gevent.getcurrent():
            self._ws_greenlet.kill()
        self._ws_greenlet = None
        if self._ws is not None:
            try:
                self._ws.close(timeout=1)
            except CONNECTION_ERRORS:
                pass
            self._ws = None

    def subscribe_all(self):
        for i in range(len(self.subscriptions)):
            self.subscribe(self.subscriptions[i], i)

    def subscribe(self, subscription: WSSubscription, index: int):
        self.send(rpc_call=subscription.subscribe_rpc_call, subscription_index=index)

    def unsubscribe_all(self):
        for i, subscription in enumerate(self.subscriptions):
            # Only subscriptions the server confirmed have an id to cancel
            if subscription.subscribed:
                self.unsubscribe(subscription, i)

    def unsubscribe(self, subscription: WSSubscription, index: int):
        params = [subscription.subscription_id]
        self.send(method=subscription.unsubscribe_method, params=params, subscription_index=index)

    def get_notification_name(self, parsed_response: dict):
        # Override this method to return the name of the notification if this is not correct
        return parsed_response["method"]

    def on_message(self, message: str | bytes):
        try:
            parsed_json: dict = json.loads(message)
            if "error" in parsed_json:
                # Forget the request, so on_stop doesn't wait for an answer that already came
                if "id" in parsed_json:
                    self._requests.pop(parsed_json["id"], None)
                self.environment.events.request.fire(
                    request_type="WSJrpcErr",
                    name=f"JsonRPC Error {parsed_json['error'].get('code')}",
                    response_time=None,
                    response_length=len(message),
                    exception=None,
                    response=message,
                )
                return
            if "id" not in parsed_json:
                self.environment.events.request.fire(
                    request_type="WSNotif",
                    name=self.get_notification_name(parsed_json),
                    response_time=None,
                    response_length=len(message),
                    exception=None,
                )
                return
            if request := self.get_request(parsed_json):
                if request.subscription_index is not None:
                    self.on_subscription_response(request, parsed_json.get("result"))
                self.environment.events.request.fire(
                    request_type="WSJrpc",
                    name=request.rpc_call.method,
                    response_time=((time.time_ns() - request.start_time) / 1_000_000).__round__(),
                    response_length=len(message),
                    exception=None,
                )
        except JSONDecodeError:
            self.environment.events.request.fire(
                request_type="WSErr",
                name="JSONDecodeError",
                response_time=None,
                response_length=len(message),
                exception=JSONDecodeError,
                response=message,
            )

    def on_subscription_response(self, request: WSRequest, result):
        assert request.subscription_index is not None
        subscription = self.subscriptions[request.subscription_index]
        if request.rpc_call.method == subscription.unsubscribe_method:
            self.subscription_ids_to_index.pop(subscription.subscription_id, None)
            del subscription.subscription_id
        else:
            subscription.subscription_id = result
            self.subscription_ids_to_index[result] = request.subscription_index

    def get_request(self, json_response: dict):
        if json_response["id"] not in self._requests:
            self.logger.error("Received message with unknown id")
            self.logger.error(json_response)
            return None
        return self._requests.pop(json_response["id"])

    def receive_loop(self):
        while self._running:
            ws = self._ws
            try:
                if ws is None:
                    raise WebSocketConnectionClosedException("No connection")
                message = ws.recv()
            except CONNECTION_ERRORS as e:
                if not self._running:
                    break
                self.on_connection_lost(e)
                if self._stopping or not self.reconnect():
                    break
                continue
            if not message:
                # Control frames, such as the server's close frame, come back as an empty message
                continue
            self.logger.debug(f"WSResp: {message.strip()}")
            try:
                self.on_message(message)
            except Exception:
                self.logger.exception("Failed to handle WebSocket message")

    def on_connection_lost(self, error: Exception):
        self.environment.events.request.fire(
            request_type="WSerr",
            name="WebSocket Connection",
            response_time=None,
            response_length=0,
            exception=error,
        )
        self.logger.error(f"WebSocket connection lost: {error!r}")
        if self._ws is not None:
            try:
                self._ws.shutdown()
            except CONNECTION_ERRORS:
                pass
        self._ws = None
        self.fail_pending_requests()
        self.reset_subscriptions()

    def fail_pending_requests(self):
        """Record requests that were waiting for an answer on the lost connection as failed, and forget them."""
        requests, self._requests = self._requests, {}
        now = time.time_ns()
        for request in requests.values():
            self.environment.events.request.fire(
                request_type="WSJrpc",
                name=request.rpc_call.method,
                response_time=round((now - request.start_time) / 1_000_000),
                response_length=0,
                exception=WSConnectionLost("Connection lost before the response arrived"),
            )

    def reset_subscriptions(self):
        """Forget subscription ids: they belonged to the lost connection."""
        for subscription in self.subscriptions:
            del subscription.subscription_id
        self.subscription_ids_to_index.clear()

    def reconnect(self) -> bool:
        """Reconnect with exponential backoff, then subscribe again. Returns False if the user gave up or stopped."""
        if self._host is None:
            return False
        delay = self.reconnect_initial_delay
        attempt = 0
        while self._running and not self._stopping:
            attempt += 1
            gevent.sleep(delay)
            if not self._running or self._stopping:
                break
            start = time.perf_counter()
            try:
                ws = create_connection(self._host, skip_utf8_validation=True)
            except CONNECTION_ERRORS as e:
                self.environment.events.request.fire(
                    request_type="WSConn",
                    name="Reconnect",
                    response_time=round((time.perf_counter() - start) * 1000),
                    response_length=0,
                    exception=e,
                )
                if self.reconnect_max_attempts is not None and attempt >= self.reconnect_max_attempts:
                    self.logger.error(
                        f"Giving up reconnecting after {attempt} failed attempts; "
                        "this user sends no more requests in this run"
                    )
                    return False
                delay = min(delay * 2, self.reconnect_max_delay)
                self.logger.warning(f"Reconnect attempt {attempt} failed: {e!r}; next attempt in {delay:g}s")
                continue
            self.environment.events.request.fire(
                request_type="WSConn",
                name="Reconnect",
                response_time=round((time.perf_counter() - start) * 1000),
                response_length=0,
                exception=None,
            )
            self._ws = ws
            self.logger.info(f"Reconnected after {attempt} attempt(s)")
            self.subscribe_all()
            return True
        return False

    def send(
        self,
        rpc_call: RpcCall | None = None,
        method: str | None = None,
        params: dict | list | None = None,
        subscription_index: int | None = None,
    ):
        if rpc_call is None:
            if method is None:
                raise ValueError("Either rpc_call or method must be provided")
            rpc_call = RpcCall(method, params)
        self.logger.debug(f"Sending: {rpc_call.method}")

        self._requests.update(
            {rpc_call.request_id: WSRequest(rpc_call, start_time=time.time_ns(), subscription_index=subscription_index)}
        )
        json_body = json.dumps(rpc_call.request_body())
        self.logger.debug(f"WSReq: {json_body.decode('utf-8')}")
        if self._ws is not None:
            try:
                self._ws.send(json_body)
            except CONNECTION_ERRORS as e:
                # The receive loop sees the closed connection too: it records this request as failed and reconnects
                self.logger.warning(f"Failed to send {rpc_call.method}: {e!r}")
