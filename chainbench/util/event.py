import logging
import random
import time
import traceback
import typing as t
from pathlib import Path

import gevent
from locust import User, events
from locust.argument_parser import LocustArgumentParser
from locust.env import Environment
from locust.rpc import Message
from locust.runners import STATE_CLEANUP, STATE_MISSING, MasterRunner, WorkerRunner

from chainbench.test_data import Block, EvmTestData, TestData
from chainbench.test_data.blockchain import BlockNotFoundError, InvalidBlockError
from chainbench.test_data.evm import ChainId
from chainbench.test_data.file import TestDataFile, TestDataFileError
from chainbench.user.common import all_methods
from chainbench.util import summary
from chainbench.util.cli import get_target_client_version
from chainbench.util.rng import (
    DEFAULT_SEED,
    derive_seed,
    get_run_seed,
    get_worker_rank,
    install_task_picker,
    reset_for_new_test,
    set_run_seed,
    set_worker_rank,
)
from chainbench.util.thresholds import (
    THRESHOLDS_EXIT_CODE,
    CheckResult,
    Thresholds,
    check_thresholds,
)
from chainbench.util.timer import Timer

logger = logging.getLogger(__name__)

# The master exits with this code when test data cannot be prepared or delivered, so the chainbench CLI can tell it
# apart from Locust's own exit codes (1 means some requests failed)
TEST_DATA_EXIT_CODE = 3

# Blocks are sent to the workers in batches, and the master waits for every worker to confirm a batch before it gets
# too far ahead. Without that, a large data size queues thousands of messages per worker at once, and ZeroMQ drops
# messages for a worker once its queue is full.
BLOCK_BATCH_SIZE = 100
# Also end a batch once its blocks reach this many bytes, so batches of large blocks (Solana) stay small
BLOCK_BATCH_BYTES = 16 * 1024 * 1024
BLOCK_BATCHES_IN_FLIGHT = 4
BLOCK_DELIVERY_TIMEOUT = 60  # seconds to wait for a worker to confirm a batch
# For summary.json: timeout of each request asking the target for its client version, and how long the summary waits
# for the answer when the run ends
CLIENT_VERSION_TIMEOUT = 10
CLIENT_VERSION_WAIT = 5


class TestDataDeliveryError(Exception):
    pass


def cli_custom_arguments(parser: LocustArgumentParser):
    parser.add_argument(
        "--use-latest-blocks",
        type=bool,
        default=False,
        help="Use latest blocks as test data. Default is False.",
        include_in_web_ui=False,
    )
    parser.add_argument(
        "--size",
        type=str,
        default=None,
        help="Set the size of the test data. e.g. --size S.",
        include_in_web_ui=False,
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=10,
        help="Set the batch size for batch requests. Default is 10.",
        include_in_web_ui=True,
    )
    # TODO - limit choices to the methods that are available in the selected user class
    parser.add_argument(
        "--method",
        type=str,
        default="eth_blockNumber",
        choices=list(all_methods.keys()),
        help="Test a specific method.",
        include_in_web_ui=True,
    )
    parser.add_argument(
        "--ref-url",
        type=str,
        default=None,
        help="Reference node url used for fetching test data before test starts. If empty, defaults to target url.",
        include_in_web_ui=True,
    )
    parser.add_argument(
        "--start-block",
        type=int,
        default=None,
        help="Starting block number to be used for fetching test data.",
        include_in_web_ui=False,
    )
    parser.add_argument(
        "--end-block",
        type=int,
        default=None,
        help="Last block number to be used for fetching test data.",
        include_in_web_ui=False,
    )
    parser.add_argument(
        "--test-data-file",
        type=str,
        default=None,
        help="Load test data from a file saved with --save-test-data instead of fetching it.",
        include_in_web_ui=False,
    )
    parser.add_argument(
        "--save-test-data",
        type=str,
        default=None,
        help="Save the test data used by this run to a file, to reuse with --test-data-file.",
        include_in_web_ui=False,
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=DEFAULT_SEED,
        help="Seed for randomly selecting test data and request parameters. Runs with the same seed, "
        "user count and worker count pick the same test data and parameters.",
        include_in_web_ui=False,
    )
    # Thresholds, checked by the master when it quits. Response times are in milliseconds.
    for name, help_text in (
        ("--max-fail-ratio", "Exit with code 4 if the share of failed requests is above this ratio (0 to 1)."),
        ("--max-p95", "Exit with code 4 if the 95th percentile response time of all requests is above this, in ms."),
        ("--max-p99", "Exit with code 4 if the 99th percentile response time of all requests is above this, in ms."),
        ("--min-rps", "Exit with code 4 if the average requests per second of the run is below this."),
    ):
        parser.add_argument(name, type=float, default=None, help=help_text, include_in_web_ui=False)
    parser.add_argument(
        "--summary-file",
        type=str,
        default=None,
        help="Write the run's details and results to this JSON file when the master quits.",
        include_in_web_ui=False,
    )
    parser.add_argument(
        "--summary-profile", type=str, default=None, help="Profile name for --summary-file.", include_in_web_ui=False
    )
    parser.add_argument(
        "--summary-shape", type=str, default=None, help="Shape name for --summary-file.", include_in_web_ui=False
    )


def get_dispatch_ranks(client_ids: t.Iterable[str]) -> dict[str, int]:
    """Position of each worker in the order Locust's UsersDispatcher hands out users.

    Locust's own worker_index follows connection order, which changes between runs. The dispatcher sorts workers
    instead, so this rank is stable for the same set of worker ids. Worker ids contain a random uuid, so which
    worker process gets which rank still varies, but the users dispatched to each rank do not.
    """
    ids = list(client_ids)
    try:
        # Ask Locust's own sort (UsersDispatcher._sort_workers, private API), so a change to it cannot break replay
        from locust.dispatch import UsersDispatcher
        from locust.runners import WorkerNode

        dispatcher = UsersDispatcher.__new__(UsersDispatcher)
        dispatcher._worker_nodes = [WorkerNode(client_id) for client_id in ids]
        dispatcher._sort_workers()
        order = [worker.id for worker in dispatcher._worker_nodes]
    except Exception as e:
        logger.warning(f"Could not use Locust's worker order ({e!r}), using chainbench's copy of it")
        order = _sort_worker_ids(ids)
    return {client_id: rank for rank, client_id in enumerate(order)}


def _sort_worker_ids(client_ids: list[str]) -> list[str]:
    """Copy of UsersDispatcher._sort_workers from Locust 2.39: by id, then by index among workers on the same host."""
    by_id = sorted(client_ids)
    per_host: dict[str, int] = {}
    index_within_host: dict[str, int] = {}
    for client_id in by_id:
        host = client_id.split("_")[0]
        index_within_host[client_id] = per_host.get(host, 0)
        per_host[host] = index_within_host[client_id] + 1
    return sorted(by_id, key=lambda client_id: (index_within_host[client_id], client_id))


def send_msg_to_workers(master_runner: MasterRunner, msg_type: str, data: dict[str, t.Any]):
    # Each worker also receives its dispatch rank, which seeds its users (see chainbench/util/rng.py)
    ranks = get_dispatch_ranks(master_runner.clients.keys())
    for worker, rank in ranks.items():
        master_runner.send_message(msg_type, {"data": (data, rank)}, worker)
        logger.debug(f"{msg_type} sent to worker {worker} (dispatch rank {rank})")


def setup_test_data(environment: Environment, msg: Message, **kwargs):
    # Fired when the worker receives a message of type 'test_data'
    test_data: dict[str, t.Any] = msg.data["data"][0]
    worker_index: int = msg.data["data"][1]

    if isinstance(environment.runner, WorkerRunner):
        set_worker_rank(worker_index)
        for user in environment.runner.user_classes:
            if hasattr(user, "test_data"):
                test_data_class_name: str = type(user.test_data).__name__
                user.test_data.init_data_from_json(test_data[test_data_class_name])
                if isinstance(user.test_data, EvmTestData):
                    chain_id: ChainId = test_data["chain_id"][test_data_class_name]
                    user.test_data.init_network(chain_id)
            else:
                raise AttributeError(f"{user} class does not have 'test_data' attribute")
        environment.runner.send_message(
            "acknowledge_data",
            {"data": f"Initial test data received by {environment.runner.client_id} (dispatch rank {worker_index})"},
        )
        logger.info("Initial test data received from master")


def on_dispatch_rank(environment: Environment, msg: Message, **kwargs):
    # Fired when the worker receives a message of type 'dispatch_rank'. Sent to every worker, so profiles whose users
    # have no test data (and get no 'test_data' message) still seed their users from a stable rank.
    if isinstance(environment.runner, WorkerRunner):
        set_worker_rank(msg.data["data"][1])


def on_acknowledge(msg: Message, **kwargs):
    # Fired when the master receives a message of type 'acknowledge_data'
    print(msg.data["data"])


def on_release(environment: Environment, msg: Message, **kwargs):
    # Fired when the worker receives a message of type 'release_lock'
    if isinstance(environment.runner, WorkerRunner):
        for user in environment.runner.user_classes:
            if hasattr(user, "test_data"):
                user.test_data.release_lock()


def get_block_worker(master_runner: MasterRunner):
    logger.info("Getting blocks in real time.")
    active_users: list[t.Type[User]] = []
    for user in master_runner.user_classes:
        if hasattr(user, "test_data"):
            if user.test_data.initialized:
                active_users.append(user)
        continue

    while master_runner.state not in [STATE_CLEANUP]:
        blocks: dict[str, t.Any] = {}
        invalid_blocks: list[int] = []
        for user in active_users:
            if hasattr(user, "test_data"):
                test_data_class_name: str = type(user.test_data).__name__
                if test_data_class_name in blocks:
                    continue
                try:
                    latest_block_number = user.test_data.fetch_latest_block_number()
                except BlockNotFoundError:
                    continue
                if (
                    latest_block_number not in user.test_data.data.block_numbers
                    and latest_block_number not in invalid_blocks
                ):
                    try:
                        block = user.test_data.fetch_block(latest_block_number)
                    except (InvalidBlockError, BlockNotFoundError):
                        invalid_blocks.append(latest_block_number)
                        continue
                    user.test_data.data.push_block(block)
                    blocks[test_data_class_name] = block.to_json()
                    print(f"Block {block.block_number} fetched and updated in test data")
        if len(blocks) > 0:
            send_msg_to_workers(master_runner, "block_data", blocks)
        time.sleep(1)


def on_receive_block(environment: Environment, msg: Message, **kwargs):
    # Fired when the worker receives a message of type 'block_data'
    blocks: dict[str, t.Any] = msg.data["data"][0]

    if isinstance(environment.runner, WorkerRunner):
        for user in environment.runner.user_classes:
            if hasattr(user, "test_data"):
                test_data_class_name = type(user.test_data).__name__
                block: Block = user.test_data.get_block_from_data(blocks[test_data_class_name])
                if block.block_number not in user.test_data.data.block_numbers:
                    user.test_data.data.push_block(block)
                    logger.info(f"Block {block.block_number} received from master and updated in test data")


# Master side: the last batch each worker confirmed, and how many blocks of each test data class it holds
_confirmed_batches: dict[str, int] = {}
_worker_block_counts: dict[str, dict[str, int]] = {}
_last_batch_id = 0


def on_block_batch(environment: Environment, msg: Message, **kwargs):
    # Fired when the worker receives a message of type 'block_batch'
    if not isinstance(environment.runner, WorkerRunner):
        return
    test_data_class_name: str = msg.data["test_data_class"]
    counts: list[int] = []
    updated: set[int] = set()
    for user in environment.runner.user_classes:
        test_data = getattr(user, "test_data", None)
        if test_data is None or type(test_data).__name__ != test_data_class_name:
            continue
        # User classes can share a test data instance; add the blocks to each instance once
        if id(test_data) not in updated:
            updated.add(id(test_data))
            for block_data in msg.data["blocks"]:
                test_data.data.push_block(test_data.get_block_from_data(block_data))
        counts.append(len(test_data.data.blocks))
    environment.runner.send_message(
        "block_batch_received",
        {"batch_id": msg.data["batch_id"], "counts": {test_data_class_name: min(counts) if counts else 0}},
    )
    logger.debug(f"Batch {msg.data['batch_id']} of {test_data_class_name} blocks received from master")


def on_block_batch_received(msg: Message, **kwargs):
    # Fired when the master receives a message of type 'block_batch_received'
    _confirmed_batches[msg.node_id] = max(_confirmed_batches.get(msg.node_id, 0), msg.data["batch_id"])
    _worker_block_counts.setdefault(msg.node_id, {}).update(msg.data["counts"])


class BlockSender:
    """Send blocks to the workers in batches, waiting for the workers to keep up."""

    def __init__(self, master_runner: MasterRunner, test_data_class_name: str):
        self.master_runner = master_runner
        self.test_data_class_name = test_data_class_name
        self.workers: list[str] = list(master_runner.clients.keys())
        self.pending: list[t.Any] = []
        self.pending_bytes = 0
        self.batch_ids: list[int] = []

    def add(self, block: Block) -> None:
        block_json = block.to_json()
        self.pending.append(block_json)
        self.pending_bytes += len(block_json)
        if len(self.pending) >= BLOCK_BATCH_SIZE or self.pending_bytes >= BLOCK_BATCH_BYTES:
            self._send_pending()

    def _drop_lost_workers(self) -> None:
        """Stop waiting for workers that disconnected or that Locust marks as missing, as main used to carry on."""
        clients = self.master_runner.clients
        lost = [w for w in self.workers if w not in clients or clients[w].state == STATE_MISSING]
        if not lost:
            return
        self.workers = [w for w in self.workers if w not in lost]
        message = f"{len(lost)} worker(s) disconnected while test data was being sent: {', '.join(lost)}"
        if not self.workers:
            raise TestDataDeliveryError(f"{message}; no workers left")
        # Locust's headless start waits for --expect-workers ready workers; lower it so the test starts without them
        options = getattr(self.master_runner.environment, "parsed_options", None)
        if options is not None and getattr(options, "expect_workers", 0) > len(self.workers):
            options.expect_workers = len(self.workers)
        logger.warning(f"{message}; continuing with {len(self.workers)}")
        print(f"WARNING: {message}; continuing with {len(self.workers)}")

    def _send_pending(self) -> None:
        global _last_batch_id
        if not self.pending:
            return
        if len(self.batch_ids) >= BLOCK_BATCHES_IN_FLIGHT:
            self._wait_for(self.batch_ids[-BLOCK_BATCHES_IN_FLIGHT])
        self._drop_lost_workers()
        _last_batch_id += 1
        self.batch_ids.append(_last_batch_id)
        data = {"batch_id": _last_batch_id, "test_data_class": self.test_data_class_name, "blocks": self.pending}
        for worker in self.workers:
            self.master_runner.send_message("block_batch", data, worker)
        self.pending = []
        self.pending_bytes = 0

    def _wait_for(self, batch_id: int) -> None:
        deadline = time.monotonic() + BLOCK_DELIVERY_TIMEOUT
        while True:
            self._drop_lost_workers()
            behind = [w for w in self.workers if _confirmed_batches.get(w, 0) < batch_id]
            if not behind:
                return
            if time.monotonic() > deadline:
                raise TestDataDeliveryError(
                    f"{len(behind)} of {len(self.workers)} workers did not confirm receiving test data blocks "
                    f"within {BLOCK_DELIVERY_TIMEOUT} seconds"
                )
            gevent.sleep(0.05)

    def finish(self, expected_blocks: int) -> None:
        """Send the remaining blocks and check that every worker holds all of them."""
        self._send_pending()
        if self.batch_ids:
            self._wait_for(self.batch_ids[-1])
        self._drop_lost_workers()
        short = {
            w: n
            for w in self.workers
            if (n := _worker_block_counts.get(w, {}).get(self.test_data_class_name, 0)) != expected_blocks
        }
        if short and expected_blocks:
            raise TestDataDeliveryError(
                f"Workers hold a different number of {self.test_data_class_name} blocks than the master "
                f"({expected_blocks}): {sorted(short.values())}"
            )
        logger.info(f"{expected_blocks} {self.test_data_class_name} blocks delivered to {len(self.workers)} workers")


def load_test_data_from_file(
    master_runner: MasterRunner,
    user_test_data: TestData,
    test_data_class_name: str,
    data_file: TestDataFile,
    test_data: dict[str, t.Any],
) -> None:
    """Load test data saved by an earlier run and send it to the workers."""
    if isinstance(user_test_data, EvmTestData):
        if test_data_class_name not in data_file.chain_id:
            raise TestDataFileError(f"Test data file has no chain id for {test_data_class_name}")
        chain_id = data_file.chain_id[test_data_class_name]
        target_chain_id = user_test_data.fetch_chain_id()
        if target_chain_id != chain_id:
            raise TestDataFileError(
                f"Test data file was saved from chain id {chain_id}, but the target is on chain id {target_chain_id}"
            )
        user_test_data.init_network(chain_id)
        logger.info(f"Target endpoint network is {user_test_data.network.name}")
        print(f"Target endpoint network is {user_test_data.network.name}")
        test_data["chain_id"] = {test_data_class_name: chain_id}
    try:
        user_test_data.init_data_from_json(data_file.get(test_data_class_name))
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        raise TestDataFileError(
            f"Test data file has malformed data for {test_data_class_name}: {type(e).__name__}: {e}"
        ) from e
    if not user_test_data.data.blocks:
        raise TestDataFileError(f"Test data file has no blocks for {test_data_class_name}")
    # Send the blocks separately, in batches, as fetch_test_data does: one message with every block could exceed
    # the size limit of a Locust message for the largest data sizes
    blocks = user_test_data.data.blocks
    user_test_data.data.blocks, user_test_data.data.block_numbers = [], []
    test_data[test_data_class_name] = user_test_data.data.to_json()
    user_test_data.data.blocks, user_test_data.data.block_numbers = blocks, [b.block_number for b in blocks]
    send_msg_to_workers(master_runner, "test_data", test_data)
    sender = BlockSender(master_runner, test_data_class_name)
    for block in blocks:
        sender.add(block)
    sender.finish(len(blocks))
    created = f", saved {data_file.created_at}" if data_file.created_at else ""
    message = f"Loaded test data from {data_file.source}{created}: {user_test_data.data.stats()}"
    logger.info(message)
    print(message)


def fetch_test_data(
    master_runner: MasterRunner,
    parsed_options: t.Any,
    user_test_data: TestData,
    test_data_class_name: str,
    test_data: dict[str, t.Any],
) -> None:
    """Fetch test data from the reference node and send it to the workers block by block."""
    if isinstance(user_test_data, EvmTestData):
        chain_id: ChainId = user_test_data.fetch_chain_id()
        user_test_data.init_network(chain_id)
        logger.info(f"Target endpoint network is {user_test_data.network.name}")
        print(f"Target endpoint network is {user_test_data.network.name}")
        test_data["chain_id"] = {test_data_class_name: chain_id}
    user_test_data.init_data(parsed_options)
    test_data[test_data_class_name] = user_test_data.data.to_json()
    send_msg_to_workers(master_runner, "test_data", test_data)
    sender = BlockSender(master_runner, test_data_class_name)
    print("Fetching blocks...")
    if parsed_options.use_latest_blocks:
        print(f"Using latest {user_test_data.data.size.blocks_len} blocks as test data")
        logger.info(f"Using latest {user_test_data.data.size.blocks_len} blocks as test data")
        for block_number in range(user_test_data.data.block_range.start, user_test_data.data.block_range.end + 1):
            block = None
            try:
                block = user_test_data.fetch_block(block_number)
            except (BlockNotFoundError, InvalidBlockError):
                pass
            while block is None:
                try:
                    block = user_test_data.fetch_latest_block()
                except (BlockNotFoundError, InvalidBlockError):
                    pass
            user_test_data.data.push_block(block)
            sender.add(block)
            print(user_test_data.data.stats(), end="\r")
        else:
            print(user_test_data.data.stats(), end="\r")
            print("\n")  # new line after progress display upon exiting loop
    else:
        while user_test_data.data.size.blocks_len > len(user_test_data.data.blocks):
            try:
                block = user_test_data.fetch_random_block(user_test_data.data.block_numbers)
            except (BlockNotFoundError, InvalidBlockError):
                continue
            user_test_data.data.push_block(block)
            sender.add(block)
            print(user_test_data.data.stats(), end="\r")
        else:
            print(user_test_data.data.stats(), end="\r")
            print("\n")  # new line after progress display upon exiting loop
    sender.finish(len(user_test_data.data.blocks))


# Listener for the init event
def on_init(environment: Environment, **_kwargs):
    # It will be called for any runner (master, worker, local)
    logger.debug("init.add_listener: Init is started")
    logger.debug("init.add_listener: Environment: %s", environment.runner)
    logger.debug("init.add_listener: Host: %s", environment.host)

    host_under_test: str = environment.host or "Default host"

    seed = set_run_seed(getattr(environment.parsed_options, "seed", None))
    logger.info("Seed: %s", seed)

    if isinstance(environment.runner, WorkerRunner):
        # Print worker details to the log
        logger.info("I'm a worker. Running tests for %s", host_under_test)
        environment.runner.register_message("dispatch_rank", on_dispatch_rank)
        environment.runner.register_message("test_data", setup_test_data)
        environment.runner.register_message("block_data", on_receive_block)
        environment.runner.register_message("block_batch", on_block_batch)
        environment.runner.register_message("release_lock", on_release)

    if isinstance(environment.runner, MasterRunner):
        # Print master details to the log
        logger.info("I'm a master. Running tests for %s", host_under_test)
        environment.runner.register_message("acknowledge_data", on_acknowledge)
        environment.runner.register_message("block_batch_received", on_block_batch_received)

        print("Waiting for workers to be ready...")
        start_time = time.time()
        while len(environment.runner.clients.ready) < getattr(environment.parsed_options, "expect_workers"):
            if time.time() - start_time > 60:
                print("Timeout: Workers are not ready after 60 seconds. Exiting...")
                logger.error("Timeout: Workers are not ready after 60 seconds. Exiting...")
                environment.runner.quit()
                raise exit(1)
            time.sleep(1)
        send_msg_to_workers(environment.runner, "dispatch_rank", {})
        try:
            parsed_options = environment.parsed_options
            data_file_path: str | None = getattr(parsed_options, "test_data_file", None)
            save_path: str | None = getattr(parsed_options, "save_test_data", None)
            data_file = TestDataFile.load(Path(data_file_path)) if data_file_path else None
            # Saving a loaded file keeps the time its data was fetched
            data_to_save = TestDataFile(created_at=data_file.created_at if data_file else None)
            if data_file is not None:
                # Keep the classes of the loaded file this profile does not use, so saving it again loses nothing
                data_to_save.test_data.update(data_file.test_data)
                data_to_save.chain_id.update(data_file.chain_id)
            test_data: dict[str, t.Any] = {}
            for user in environment.runner.user_classes:
                if not hasattr(user, "test_data"):
                    logger.warning(f"{user} class does not have 'test_data' attribute")
                else:
                    user_test_data: TestData = getattr(user, "test_data")
                    test_data_class_name: str = type(user_test_data).__name__
                    if test_data_class_name in test_data:
                        continue
                    logger.info(f"Initializing test data for {test_data_class_name}")
                    print(f"Initializing test data for {test_data_class_name}")
                    if parsed_options:
                        # A loaded file is checked against the target; --ref-url only matters when fetching
                        if data_file is None and parsed_options.ref_url is not None:
                            ref_node_url = parsed_options.ref_url
                        else:
                            ref_node_url = environment.host
                        if ref_node_url is not None:
                            user_test_data.init_http_client(ref_node_url)
                        if data_file is not None:
                            load_test_data_from_file(
                                environment.runner, user_test_data, test_data_class_name, data_file, test_data
                            )
                        else:
                            fetch_test_data(
                                environment.runner, parsed_options, user_test_data, test_data_class_name, test_data
                            )
                        if save_path:
                            data_to_save.test_data[test_data_class_name] = user_test_data.data.to_json()
                            if "chain_id" in test_data and test_data_class_name in test_data["chain_id"]:
                                data_to_save.chain_id[test_data_class_name] = test_data["chain_id"][
                                    test_data_class_name
                                ]
                    logger.info("Test data is ready")
                    send_msg_to_workers(environment.runner, "release_lock", {})
                    user_test_data.release_lock()
        except Exception as e:
            logger.error(f"Failed to init test data: {e.__class__.__name__}: {e}. Exiting...")
            print(f"Failed to init test data:\n     {e.__class__.__name__}: {e}. Exiting...")
            logger.debug(traceback.format_exc())
            environment.runner.quit()
            raise exit(TEST_DATA_EXIT_CODE)
        else:
            if save_path:
                # The test can run without the file, so a failed save is not fatal
                if not data_to_save.test_data:
                    logger.warning(f"Not saving {save_path}: the users of this profile do not use test data")
                    print(f"WARNING: Not saving {save_path}: the users of this profile do not use test data")
                else:
                    try:
                        data_to_save.save(Path(save_path))
                        logger.info(f"Test data saved to {save_path}")
                        print(f"Test data saved to {save_path}")
                    except Exception as e:
                        logger.warning(f"Could not save test data to {save_path}: {e.__class__.__name__}: {e}")
                        logger.debug(traceback.format_exc())
                        print(f"WARNING: Could not save test data to {save_path}: {e.__class__.__name__}: {e}")
            if environment.web_ui:
                print(f"Web UI started at: " f"http://{environment.runner.master_bind_host}:8089")
                logger.info(f"Web UI started at: " f"http://{environment.runner.master_bind_host}:8089")
            if getattr(environment.parsed_options, "use_latest_blocks", False):
                gevent.spawn(get_block_worker, environment.runner)
            summary.run_context.chain_ids.update(test_data.get("chain_id", {}))
            summary.run_context.record_test_data(environment.runner.user_classes)
            if getattr(environment.parsed_options, "summary_file", None) and environment.host:
                # In the background, so a slow answer doesn't hold up the test
                summary.run_context.client_version_greenlet = gevent.spawn(fetch_client_version, environment.host)


def on_test_start(environment: Environment, **_kwargs):
    # Print master details to the log
    logger.info(
        f"Master: test_start.add_listener: The test is started, " f"Environment: {environment.runner}",
    )

    if isinstance(environment.runner, WorkerRunner):
        # Print worker details to the log
        logger.info(
            f"Worker[{environment.runner.worker_index:02d}]: "
            f"The test is started, Environment: {environment.runner}",
        )
        Timer.set_timer(environment.runner.worker_index)
        # The master's options, --seed included, reach workers with the spawn message that fires this event
        set_run_seed(getattr(environment.parsed_options, "seed", None))
        # Users are created after this event, so a new test in the same session numbers them from the start again
        reset_for_new_test()
        # Seed the process-wide generator too, which Locust still uses for wait times
        random.seed(derive_seed(get_run_seed(), "locust", get_worker_rank(environment)))


# Listener for the test stop event
def on_test_stop(environment: Environment, **_kwargs):
    # It will be called for any runner (master, worker, local)
    if isinstance(environment.runner, WorkerRunner):
        # Print worker details to the log
        logger.info(
            f"Worker[{environment.runner.worker_index:02d}]: Tests completed in "
            f"{Timer.get_time_diff(environment.runner.worker_index):>.3f} seconds"
        )
    else:
        # Print master details to the log
        logger.info("Master: The test is stopped")


def fetch_client_version(host: str) -> None:
    if not host.startswith(("http://", "https://")):
        return
    try:
        summary.run_context.client_version = get_target_client_version(host, timeout=CLIENT_VERSION_TIMEOUT)
    except Exception as e:
        logger.warning(f"Could not get the target's client version: {e.__class__.__name__}")
        summary.run_context.client_version = "unknown"


def on_quitting(environment: Environment, **_kwargs):
    """Check the run against the thresholds set on the command line, and write the summary file."""
    if isinstance(environment.runner, WorkerRunner) or environment.parsed_options is None:
        return
    results = check_run_thresholds(environment)
    summary_file = getattr(environment.parsed_options, "summary_file", None)
    if summary_file:
        greenlet = summary.run_context.client_version_greenlet
        if greenlet is not None and not greenlet.ready():
            greenlet.join(timeout=CLIENT_VERSION_WAIT)
            if not greenlet.ready():
                greenlet.kill(block=False)
                summary.run_context.client_version = "unknown"
        try:
            summary.write_summary(environment, Path(summary_file), results)
            logger.info(f"Summary saved to {summary_file}")
        except Exception as e:
            # The results are in the other reports too, so a failed summary does not fail the run
            logger.error(f"Could not write {summary_file}: {e.__class__.__name__}: {e}")
            logger.debug(traceback.format_exc())
            print(f"WARNING: Could not write {summary_file}: {e.__class__.__name__}: {e}", flush=True)


def check_run_thresholds(environment: Environment) -> list[CheckResult] | None:
    """Check the run against the thresholds set on the command line, and set the exit code if it missed any.

    Returns the results, or None if no thresholds were set or the run had already failed.
    """
    if environment.process_exit_code is not None:
        # The run already failed, e.g. the test data could not be prepared; keep that exit code
        return None
    thresholds = Thresholds.from_options(environment.parsed_options)
    if not thresholds.is_set():
        return None
    results = check_thresholds(thresholds, environment.stats.total)
    for result in results:
        # Printed so it shows in the console, which only gets the stats when the master logs to a file
        print(result, flush=True)
        logger.info(result)
    if not all(result.passed for result in results):
        environment.process_exit_code = THRESHOLDS_EXIT_CODE
    return results


def setup_event_listeners():
    install_task_picker()
    events.init_command_line_parser.add_listener(cli_custom_arguments)
    events.test_start.add_listener(on_test_start)
    events.test_stop.add_listener(on_test_stop)
    events.init.add_listener(on_init)
    events.quitting.add_listener(on_quitting)
    events.request.add_listener(summary.on_request)
    events.report_to_master.add_listener(summary.on_report_to_master)
    events.worker_report.add_listener(summary.on_worker_report)
    events.test_start.add_listener(summary.on_test_start)
    events.test_stop.add_listener(summary.on_test_stop)
