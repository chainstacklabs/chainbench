import logging
import time
import traceback
import typing as t
from pathlib import Path

import gevent
from locust import User, events
from locust.argument_parser import LocustArgumentParser
from locust.env import Environment
from locust.rpc import Message
from locust.runners import STATE_CLEANUP, MasterRunner, WorkerRunner

from chainbench.test_data import Block, EvmTestData, TestData
from chainbench.test_data.blockchain import BlockNotFoundError, InvalidBlockError
from chainbench.test_data.evm import ChainId
from chainbench.test_data.file import TestDataFile, TestDataFileError
from chainbench.user.common import all_methods
from chainbench.util.timer import Timer

logger = logging.getLogger(__name__)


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


def send_msg_to_workers(master_runner: MasterRunner, msg_type: str, data: dict[str, t.Any]):
    for i, worker in enumerate(master_runner.clients):
        master_runner.send_message(msg_type, {"data": (data, i)}, worker)
        logger.debug(f"{msg_type} sent to worker {i}")


def setup_test_data(environment: Environment, msg: Message, **kwargs):
    # Fired when the worker receives a message of type 'test_data'
    test_data: dict[str, t.Any] = msg.data["data"][0]
    worker_index: int = msg.data["data"][1]

    if isinstance(environment.runner, WorkerRunner):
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
            "acknowledge_data", {"data": f"Initial test data received by worker {worker_index}"}
        )
        logger.info("Initial test data received from master")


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
    # Send the data the way fetch_test_data does, block by block: one message with every block could exceed the
    # size limit of a Locust message for the largest data sizes
    blocks = user_test_data.data.blocks
    user_test_data.data.blocks, user_test_data.data.block_numbers = [], []
    test_data[test_data_class_name] = user_test_data.data.to_json()
    user_test_data.data.blocks, user_test_data.data.block_numbers = blocks, [b.block_number for b in blocks]
    send_msg_to_workers(master_runner, "test_data", test_data)
    for block in blocks:
        send_msg_to_workers(master_runner, "block_data", {test_data_class_name: block.to_json()})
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
            block_data = {test_data_class_name: block.to_json()}
            send_msg_to_workers(master_runner, "block_data", block_data)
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
            block_data = {test_data_class_name: block.to_json()}
            send_msg_to_workers(master_runner, "block_data", block_data)
            print(user_test_data.data.stats(), end="\r")
        else:
            print(user_test_data.data.stats(), end="\r")
            print("\n")  # new line after progress display upon exiting loop


# Listener for the init event
def on_init(environment: Environment, **_kwargs):
    # It will be called for any runner (master, worker, local)
    logger.debug("init.add_listener: Init is started")
    logger.debug("init.add_listener: Environment: %s", environment.runner)
    logger.debug("init.add_listener: Host: %s", environment.host)

    host_under_test: str = environment.host or "Default host"

    if isinstance(environment.runner, WorkerRunner):
        # Print worker details to the log
        logger.info("I'm a worker. Running tests for %s", host_under_test)
        environment.runner.register_message("test_data", setup_test_data)
        environment.runner.register_message("block_data", on_receive_block)
        environment.runner.register_message("release_lock", on_release)

    if isinstance(environment.runner, MasterRunner):
        # Print master details to the log
        logger.info("I'm a master. Running tests for %s", host_under_test)
        environment.runner.register_message("acknowledge_data", on_acknowledge)

        print("Waiting for workers to be ready...")
        start_time = time.time()
        while len(environment.runner.clients.ready) < getattr(environment.parsed_options, "expect_workers"):
            if time.time() - start_time > 60:
                print("Timeout: Workers are not ready after 60 seconds. Exiting...")
                logger.error("Timeout: Workers are not ready after 60 seconds. Exiting...")
                environment.runner.quit()
                raise exit(1)
            time.sleep(1)
        try:
            parsed_options = environment.parsed_options
            data_file_path: str | None = getattr(parsed_options, "test_data_file", None)
            save_path: str | None = getattr(parsed_options, "save_test_data", None)
            data_file = TestDataFile.load(Path(data_file_path)) if data_file_path else None
            data_to_save = TestDataFile()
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
            raise exit(1)
        else:
            if save_path:
                # The test can run without the file, so a failed save is not fatal
                try:
                    data_to_save.save(Path(save_path))
                    logger.info(f"Test data saved to {save_path}")
                    print(f"Test data saved to {save_path}")
                except OSError as e:
                    logger.warning(f"Could not save test data to {save_path}: {e}")
                    print(f"WARNING: Could not save test data to {save_path}: {e}")
            if environment.web_ui:
                print(f"Web UI started at: " f"http://{environment.runner.master_bind_host}:8089")
                logger.info(f"Web UI started at: " f"http://{environment.runner.master_bind_host}:8089")
            if getattr(environment.parsed_options, "use_latest_blocks", False):
                gevent.spawn(get_block_worker, environment.runner)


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


def setup_event_listeners():
    events.init_command_line_parser.add_listener(cli_custom_arguments)
    events.test_start.add_listener(on_test_start)
    events.test_stop.add_listener(on_test_stop)
    events.init.add_listener(on_init)
