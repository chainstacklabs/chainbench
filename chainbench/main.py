import os
import stat
import subprocess
import sys
import tempfile
from multiprocessing import Process
from pathlib import Path

import click
import gevent.pool
from click import Context, Parameter
from locust.argument_parser import parse_locustfile_paths
from locust.util.load_locustfile import load_locustfile

from chainbench.grpc import grpc as grpc_group
from chainbench.user import EvmUser, SolanaUser, get_subclass_tasks
from chainbench.user.common import all_method_classes, all_methods
from chainbench.util.cli import (
    ContextData,
    LocustOptions,
    ensure_results_dir,
    get_base_path,
    get_profile_path,
    get_profiles,
)
from chainbench.util.config import (
    ConfigCommand,
    OptionalChoice,
    OptionalFloat,
    OptionalInt,
    OptionalPath,
    OptionalStr,
    config_option,
    drop_config_values_overridden_by_cli,
    from_command_line,
    from_config_file,
)
from chainbench.util.event import TEST_DATA_EXIT_CODE
from chainbench.util.monitor import monitors
from chainbench.util.notify import NoopNotifier, Notifier
from chainbench.util.rng import DEFAULT_SEED
from chainbench.util.summary import SUMMARY_FILE_NAME
from chainbench.util.thresholds import THRESHOLDS_EXIT_CODE, Duration, Ratio, Thresholds

# Default values for arguments
MASTER_HOST = "127.0.0.1"
MASTER_PORT = "5557"
WORKER_COUNT = 8
TEST_TIME = "5m"
USERS = 100
SPAWN_RATE = 10
LOG_LEVEL = "INFO"
DEFAULT_PROFILE = "ethereum.general"
NOTIFY_URL_TEMPLATE = "https://ntfy.sh/{topic}"


@click.group(
    help="Tool for flexible blockchain infrastructure benchmarking.",
)
@click.version_option(message="%(prog)s-%(version)s")
@click.pass_context
def cli(ctx: Context):
    ctx.obj = ContextData()


cli.add_command(grpc_group)


def validate_method(ctx: Context, param: Parameter, value: str) -> str:
    if value is not None:
        if value not in all_methods.keys():
            raise click.BadParameter(
                f"Method {value} is not supported. " f"Use 'chainbench list methods' to list all available methods."
            )
    return value


def profile_exists(profile: str, profile_dir: Path) -> None:
    profile_list = get_profiles(profile_dir)
    if profile not in profile_list:
        raise click.BadParameter(
            f"Profile {profile} could not be found in {profile_dir}. "
            f"Use 'chainbench list profiles -d {profile_dir}' to list available profiles."
        )


def validate_profile_dir(ctx: Context, param: Parameter, value: Path) -> Path | None:
    if value is not None:
        return Path(value)
    else:
        return None


def validate_profile_path(ctx: Context, param: Parameter, value: str) -> str:
    if value is not None:
        """Validate profile path."""
        abs_profile_path = Path(value).resolve()
        if not abs_profile_path.exists():
            raise FileNotFoundError(f"Profile path not found: {abs_profile_path}")
        profile_exists(abs_profile_path.name.removesuffix(".py"), abs_profile_path.parent)
    return value


def _join_option_names(names: list[str]) -> str:
    options = [f"--{name.replace('_', '-')}" for name in names]
    if len(options) == 1:
        return f"{options[0]} is"
    return f"{', '.join(options[:-1])} and {options[-1]} are"


def resolve_profile_selection(
    ctx: Context,
    method: str | None,
    profile_path: Path | None,
    profile: str | None,
    profile_dir: Path | None,
) -> str | None:
    """Check the options that choose what to run, once all of them are known.

    A method beats --profile-path, which beats --profile (looked up in --profile-dir). An option that loses is
    reported when it was given on the command line, or set in the same place as the winner. A config file value
    that loses to the command line is not, as that is the documented precedence. Returns the profile to run, or
    None when a method or profile path is run instead.
    """
    if method is None and profile_path is None:
        if profile is not None and profile_dir is not None:
            try:
                profile_exists(profile, profile_dir)
            except click.BadParameter as e:
                raise click.BadParameter(e.message, ctx=ctx, param_hint="'-p' / '--profile'")
        return profile

    if method is not None:
        winner, used = "method", "a method argument is used"
    else:
        winner, used = "profile_path", "--profile-path is used"
    losers = {"profile_path": profile_path, "profile": profile, "profile_dir": profile_dir}
    losers.pop(winner, None)
    ignored = [
        name
        for name, value in losers.items()
        if value is not None
        and (from_command_line(ctx, name) or from_config_file(ctx, name) == from_config_file(ctx, winner))
    ]
    if ignored:
        click.echo(f"WARNING: {_join_option_names(ignored)} ignored when {used}.")
    return None


@cli.command(
    cls=ConfigCommand,
    help="Start a load test on the specified method. "
    "Alternatively, you can specify a profile to run using the --profile option instead. "
    "By default, the results are saved in the "
    "./results/{profile_or_method_name}/{YYYY-mm-dd_HH-MM-SS} directory.",
)
@click.argument("method", default=None, callback=validate_method, required=False)
@config_option
@click.option(
    "-d",
    "--profile-dir",
    default=None,
    callback=validate_profile_dir,
    type=OptionalPath(exists=True, dir_okay=True, file_okay=False, path_type=Path),
    help="Profile directory",
)
@click.option(
    "-p",
    "--profile",
    default=None,
    type=OptionalStr(),
    help="Profile to run",
    show_default=True,
)
@click.option(
    "--profile-path",
    default=None,
    callback=validate_profile_path,
    type=OptionalPath(exists=True, dir_okay=False, file_okay=True, path_type=Path),
    help="Path to profile locustfile to be run. Overrides --profile and --profile-dir options.",
    show_default=True,
)
@click.option(
    "-s",
    "--shape",
    default=None,
    type=OptionalStr(),
    help="Shape of load pattern",
)
@click.option("-H", "--host", default=MASTER_HOST, help="Host to run on", show_default=True)
@click.option("-P", "--port", default=MASTER_PORT, help="Port to run on", show_default=True)
@click.option(
    "-w",
    "--workers",
    default=WORKER_COUNT,
    help="Number of workers to run",
    show_default=True,
)
@click.option("-t", "--test-time", default=TEST_TIME, help="Test time", show_default=True)
@click.option("-u", "--users", default=USERS, help="Target number of users", show_default=True)
@click.option(
    "-r",
    "--spawn-rate",
    default=SPAWN_RATE,
    help="Number of users spawned per second",
    show_default=True,
)
@click.option("--log-level", default=LOG_LEVEL, help="Log level", show_default=True)
@click.option(
    "--results-dir",
    default=Path("results"),
    help="Results directory",
    type=click.Path(dir_okay=True, file_okay=False, writable=True, path_type=Path),
    show_default=True,
)
@click.option("--headless/--no-headless", is_flag=True, help="Run in headless mode")
@click.option("--autoquit/--no-autoquit", is_flag=True, help="Auto quit after test")
@click.option("--target", default=None, type=OptionalStr(), help="Endpoint to test")
@click.option("--run-id", default=None, type=OptionalStr(), help="ID of the test")
@click.option("--notify", default=None, type=OptionalStr(), help="Notify when test is finished")
@click.option(
    "-m",
    "--monitor",
    default=[],
    help="Add a monitor to collect additional data or metrics. "
    "You may specify this option multiple times for different monitors",
    type=OptionalChoice(["sync-lag-monitor"], case_sensitive=False),
    multiple=True,
    callback=lambda ctx, param, value: [m for m in value if m],
)
@click.option(
    "--batch/--no-batch",
    is_flag=True,
    help="Run tests in batch mode. This will make requests in batches for json-rpc methods. The number of requests in "
    "a batch can be specified using the `--batch-size` flag",
)
@click.option(
    "--batch-size",
    default=10,
    help="The number of requests in " "a batch for json-rpc methods. This flag is only used when `--batch` flag is set",
)
@click.option(
    "--debug-trace-methods/--no-debug-trace-methods",
    is_flag=True,
    help="Enable tasks tagged with debug or trace to be executed",
)
@click.option(
    "-E",
    "--exclude-tags",
    default=[],
    help="Exclude tasks tagged with custom tags from the test. "
    "You may specify this option multiple times or give a comma-separated list",
    multiple=True,
)
@click.option("--timescale/--no-timescale", is_flag=True, help="Export data to PG with timescale extension")
@click.option("--pg-host", default=None, type=OptionalStr(), help="Hostname of PG instance with timescale extension")
@click.option(
    "--pg-port",
    default=5432,
    help="Port of PG instance with timescale extension",
    show_default=True,
)
@click.option("--pg-username", default="postgres", help="PG username", show_default=True)
@click.option("--pg-password", default=None, type=OptionalStr(), help="PG password")
@click.option("--use-latest-blocks/--no-use-latest-blocks", is_flag=True, help="Uses latest blocks for test data")
@click.option("--size", default=None, type=OptionalStr(), help="Set the size of the test data. e.g. --size S")
@click.option(
    "--ref-url",
    default=None,
    type=OptionalStr(),
    help="Reference Node URL for retrieving test data before test starts. If not specified, target url is used.",
)
@click.option("--start-block", default=None, help="Start block for test data", type=OptionalInt())
@click.option("--end-block", default=None, help="End block for test data", type=OptionalInt())
@click.option(
    "--seed",
    default=DEFAULT_SEED,
    show_default=True,
    type=int,
    help="Seed for randomly selecting test data and request parameters. Runs with the same seed, user count and "
    "worker count pick the same test data and send the same parameters; use a different seed to vary them.",
)
@click.option(
    "--test-data-file",
    default=None,
    type=OptionalPath(exists=True, dir_okay=False, file_okay=True, path_type=Path),
    help="Load test data from a file saved with --save-test-data instead of fetching it from the node.",
)
@click.option(
    "--save-test-data",
    default=None,
    type=OptionalPath(dir_okay=False, file_okay=True, writable=True, path_type=Path),
    help="Save the test data used by this run to a file, to reuse in later runs with --test-data-file.",
)
@click.option(
    "--max-fail-ratio",
    default=None,
    type=Ratio(),
    help="Threshold: exit with code 4 if the share of failed requests is above this, e.g. 0.01 or 1%.",
)
@click.option(
    "--max-p95",
    default=None,
    type=Duration(),
    help="Threshold: exit with code 4 if the 95th percentile response time of all requests is above this, "
    "e.g. 500ms or 2s. A plain number is milliseconds.",
)
@click.option(
    "--max-p99",
    default=None,
    type=Duration(),
    help="Threshold: exit with code 4 if the 99th percentile response time of all requests is above this, "
    "e.g. 500ms or 2s. A plain number is milliseconds.",
)
@click.option(
    "--min-rps",
    default=None,
    type=OptionalFloat(min=0),
    help="Threshold: exit with code 4 if the average requests per second over the run is below this.",
)
@click.pass_context
def start(
    ctx: Context,
    profile: str | None,
    profile_dir: Path | None,
    profile_path: Path | None,
    shape: str | None,
    host: str,
    port: int,
    workers: int,
    test_time: str,
    users: int,
    spawn_rate: int,
    log_level: str,
    results_dir: Path,
    headless: bool,
    autoquit: bool,
    target: str | None,
    run_id: str | None,
    notify: str | None,
    monitor: list[str],
    batch: bool,
    batch_size: int,
    debug_trace_methods: bool,
    exclude_tags: list[str],
    timescale: bool,
    pg_host: str | None,
    pg_port: int,
    pg_username: str,
    pg_password: str | None,
    use_latest_blocks: bool,
    size: str | None,
    method: str | None = None,
    ref_url: str | None = None,
    start_block: int | None = None,
    end_block: int | None = None,
    seed: int = DEFAULT_SEED,
    test_data_file: Path | None = None,
    save_test_data: Path | None = None,
    max_fail_ratio: float | None = None,
    max_p95: float | None = None,
    max_p99: float | None = None,
    min_rps: float | None = None,
) -> None:
    # method, --profile-path and --profile are alternatives; one typed on the command line beats the config file
    selectors = drop_config_values_overridden_by_cli(ctx, ["method", "profile_path", "profile"])
    method, profile_path, profile = selectors["method"], selectors["profile_path"], selectors["profile"]
    if from_command_line(ctx, "profile_dir"):
        # -d on the command line asks for a profile from that directory (the file's profile, if any) or the whole
        # directory, so it also beats a method or profile path from the config file
        if method is not None and from_config_file(ctx, "method"):
            click.echo("Ignoring 'method' from the config file: overridden by --profile-dir on the command line")
            method = None
        if profile_path is not None and from_config_file(ctx, "profile_path"):
            click.echo("Ignoring 'profile-path' from the config file: overridden by --profile-dir on the command line")
            profile_path = None
    profile = resolve_profile_selection(ctx, method, profile_path, profile, profile_dir)

    if start_block is not None or end_block is not None:
        if start_block is None or end_block is None:
            raise ValueError("Both start-block and end-block are required for specifying custom block range.")
        else:
            if end_block < start_block:
                raise ValueError("end-block must be greater than start-block.")
        if use_latest_blocks:
            click.echo("WARNING: --start-block and --end-block are ignored when --use-latest-blocks is set.")

    if test_data_file is not None:
        if use_latest_blocks:
            raise click.BadParameter(
                "--use-latest-blocks keeps test data at the chain head, so it cannot be used with a saved file.",
                param_hint="--test-data-file",
            )
        # A quick look at the start of the file for a fast error; the master reads and checks the whole file
        try:
            with test_data_file.open("rb") as f:
                head = f.read(64).lstrip()
        except OSError as e:
            raise click.BadParameter(f"Cannot read {test_data_file}: {e}", param_hint="--test-data-file")
        if not head.startswith(b"{"):
            raise click.BadParameter(
                f"{test_data_file} is not a test data file saved with --save-test-data", param_hint="--test-data-file"
            )
        ignored = [
            name
            for name, value in (
                ("--size", size),
                ("--start-block", start_block),
                ("--end-block", end_block),
                ("--ref-url", ref_url),
            )
            if value is not None
        ]
        if ignored:
            click.echo(f"WARNING: {', '.join(ignored)} ignored when --test-data-file is used.")

    if save_test_data is not None:
        # Check now rather than after fetching all the test data. Missing directories are created when saving, so
        # check the closest one that exists.
        save_dir = save_test_data.resolve().parent
        while not save_dir.exists() and save_dir != save_dir.parent:
            save_dir = save_dir.parent
        if not save_dir.is_dir():
            raise click.BadParameter(f"{save_dir} is not a directory", param_hint="--save-test-data")
        if not os.access(save_dir, os.W_OK | os.X_OK):
            raise click.BadParameter(f"{save_test_data} is not writable", param_hint="--save-test-data")
        if save_test_data.exists():
            click.echo(f"WARNING: {save_test_data} exists and will be overwritten.")

    if notify:
        click.echo(f"Notify when test is finished using topic: {notify}")
        notifier = Notifier(topic=notify)
    else:
        notifier = NoopNotifier()

    ctx.obj.notifier = notifier

    if target is None:
        click.echo(
            "Target is required. If running in Web UI mode you may change it later "
            "but it is needed to initialize test data."
        )
        sys.exit(1)

    enable_class_picker = False
    test_by_directory = profile is None and method is None

    if profile_dir is None:
        profile_dir = get_base_path(__file__) / "profile"

    if method:
        final_profile_path = Path(all_methods[method])
    elif profile_path:
        final_profile_path = profile_path
    elif profile:
        final_profile_path = get_profile_path(profile_dir, profile)
    else:
        final_profile_path = profile_dir

    if not final_profile_path.exists():
        click.echo(f"Profile path {final_profile_path} does not exist.")
        sys.exit(1)

    user_classes = {}
    for locustfile in parse_locustfile_paths([final_profile_path.__str__()]):
        _user_classes, _ = load_locustfile(locustfile)
        for key, value in _user_classes.items():
            user_classes[key] = value
    test_data_types = set()
    for user_class in user_classes.values():
        test_data_types.add(type(getattr(user_class, "test_data")).__name__)

    if test_by_directory:
        if len(test_data_types) > 1:
            click.echo(
                "Error occurred: Multiple test data types detected. "
                "Specifying a directory that contains load profiles with same test data type "
                "is required if --profile option or method argument is not utilized."
            )
            click.echo("Test data types detected:")
            for test_data_type in test_data_types:
                click.echo(test_data_type)
            sys.exit(1)
        profile = final_profile_path.name
        if not headless:
            enable_class_picker = True

    click.echo(f"Testing target endpoint: {target}")

    if method:
        if headless:
            profile = method
        else:
            profile = "test_method"
        click.echo(f"Testing method: {method}")
        test_plan: str | None = method
    else:
        click.echo(f"Testing profile: {profile}")
        test_plan = profile
    assert profile is not None  # set above for a method, a profile, a profile path and a directory

    if shape is not None:
        shapes_dir = get_base_path(__file__) / "shapes"
        shape_path = get_profile_path(shapes_dir, shape)
        click.echo(f"Using load shape: {shape}")
    else:
        shape_path = None

    results_dir = Path(results_dir).resolve()
    results_path = ensure_results_dir(profile=profile, parent_dir=results_dir, run_id=run_id)

    click.echo(f"Results will be saved to {results_path}")

    if timescale and any(pg_arg is None for pg_arg in (pg_host, pg_port, pg_username, pg_password)):
        click.echo(
            "PG connection parameters are required "
            "when --timescale flag is used: pg_host, pg_port, pg_username, pg_password"
        )
        sys.exit(1)

    click.echo(f"Seed: {seed}")

    # -E a,b is the same as -E a -E b, and -E "" adds nothing, so it can clear tags set in the config file
    custom_exclude_tags = [part.strip() for tag in exclude_tags for part in tag.split(",") if part.strip()]

    if not debug_trace_methods:
        custom_exclude_tags.extend(["trace", "debug"])

    custom_tags: list[str] = []

    if batch:
        custom_tags = ["batch_single" if method else "batch"]
    else:
        if method:
            custom_tags.append("single")
        else:
            custom_exclude_tags.append("single")
        custom_exclude_tags.extend(["batch", "batch_single"])

    locust_options = LocustOptions(
        profile_path=final_profile_path,
        host=host,
        port=port,
        test_time=test_time,
        users=users,
        spawn_rate=spawn_rate,
        log_level=log_level,
        results_path=results_path,
        workers=workers,
        headless=headless,
        target=target,
        custom_tags=custom_tags,
        exclude_tags=custom_exclude_tags,
        shape_path=shape_path,
        timescale=timescale,
        pg_host=pg_host,
        pg_port=pg_port,
        pg_username=pg_username,
        pg_password=pg_password,
        override_plan_name=test_plan,
        use_latest_blocks=use_latest_blocks,
        size=size,
        method=method,
        enable_class_picker=enable_class_picker,
        batch_size=batch_size,
        ref_url=ref_url,
        start_block=start_block,
        end_block=end_block,
        seed=seed,
        test_data_file=test_data_file.resolve() if test_data_file else None,
        save_test_data=save_test_data.resolve() if save_test_data else None,
        thresholds=Thresholds(max_fail_ratio=max_fail_ratio, max_p95=max_p95, max_p99=max_p99, min_rps=min_rps),
        summary_file=results_path / SUMMARY_FILE_NAME,
        summary_profile=None if method else profile,
        summary_shape=shape,
    )
    # Start the Locust master
    master_args = locust_options.get_master_command()

    if headless:
        click.echo("Starting master in headless mode")
    else:
        click.echo("Starting master")

    master_process = subprocess.Popen(master_args)
    ctx.obj.master = master_process

    # Start the Locust workers
    for worker_id in range(workers):
        worker_args = locust_options.get_worker_command(worker_id=worker_id)
        worker_process = subprocess.Popen(worker_args)
        ctx.obj.workers.append(worker_process)
        click.echo(f"Starting worker {worker_id + 1}")
    if headless:
        click.echo("\nRunning test in headless mode\n")
        ctx.obj.notifier.notify(
            title="Test started",
            message=f"Running test in headless mode for {profile}",
            tags=["loudspeaker"],
        )

    if list(test_data_types)[0] == "SolanaTestData":
        user: type[SolanaUser] | type[EvmUser] = SolanaUser
    else:
        user = EvmUser

    unique_monitors: set[str] = set(monitor)
    for m in unique_monitors:
        p = Process(target=monitors[m], args=(user, target, results_path, test_time))
        click.echo(f"Starting monitor {m}")
        p.start()
        ctx.obj.monitors.append(p)

    for process in ctx.obj.workers:
        process.wait()

    # When the master cannot prepare the test data it stops the workers and exits; report that as a failure
    # Workers exit once the master quits, so it is about to exit; give it time to write its reports
    try:
        master_exit_code = ctx.obj.master.wait(timeout=120)
    except subprocess.TimeoutExpired:
        master_exit_code = None
    if master_exit_code == TEST_DATA_EXIT_CODE:
        for p in ctx.obj.monitors:
            p.terminate()
        ctx.obj.notifier.notify(title="Test failed", message=f"Test data could not be prepared for {profile}")
        click.echo("Test data could not be prepared, see the output above.", err=True)
        sys.exit(TEST_DATA_EXIT_CODE)

    for process in ctx.obj.monitors:
        process.join()

    if autoquit:
        master_exit_code = ctx.obj.master.wait()
        click.echo("Quitting...")
        ctx.obj.master.terminate()

    if master_exit_code == THRESHOLDS_EXIT_CODE:
        ctx.obj.notifier.notify(title="Test failed", message=f"Thresholds missed for {profile}")
        click.echo("The run missed one or more thresholds, see CHECK FAILED above.", err=True)
        sys.exit(THRESHOLDS_EXIT_CODE)

    ctx.obj.notifier.notify(title="Test finished", message=f"Test finished for {profile}", tags=["tada"])


def validate_clients(ctx: Context, param: Parameter, value: str) -> list[str]:
    from chainbench.tools.discovery.rpc import RpcDiscovery

    if value:
        input_client_list = [client.strip() for client in value.split(",") if client.strip()]
        client_list: list[str] = []
        for client in RpcDiscovery.get_clients():
            client_list.extend(client.get_cli_argument_names())
        for client_name in input_client_list:
            if client_name not in client_list:
                raise click.BadParameter(
                    f"Client {client_name} is not supported. "
                    f"Use 'chainbench list clients' to list all available clients."
                )
    else:
        click.echo("Defaulting to ethereum execution api methods.")
        input_client_list = ["eth"]
    return input_client_list


@cli.command(
    cls=ConfigCommand,
    help="Discover methods available on target endpoint.\n"
    "Example usage:\n"
    "chainbench discover https://eth-rpc-endpoint --clients geth,erigon",
)
@click.argument("endpoint", default=None)
@config_option
@click.option(
    "--clients",
    callback=validate_clients,
    default=None,
    help="List of methods used to test the endpoint will "
    "be based on the clients specified here, default to eth. e.g. --clients eth,bsc.\n",
)
@click.option(
    "-o",
    "--output",
    default=None,
    type=click.Path(dir_okay=False, file_okay=True, writable=True, path_type=Path),
    help="Also write the results to this file. The format follows the extension: .json or .csv.",
)
def discover(endpoint: str | None, clients: list[str], output: Path | None) -> None:
    if not endpoint:
        click.echo("Target endpoint is required.")
        sys.exit(1)

    if output is not None:
        if output.suffix.lower() not in (".json", ".csv"):
            raise click.BadParameter("Output file must end in .json or .csv", param_hint="--output")
        # fail before sending any requests if the file cannot be written; the results are written to a
        # temporary file next to the file (or the symlink's target) and moved into place, so check that directory
        target = Path(os.path.realpath(output))
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryFile(dir=target.parent):
                pass
        except OSError as e:
            raise click.BadParameter(f"Cannot write to {output}: {e}", param_hint="--output")
        if target.exists() and not os.access(target, os.W_OK):
            raise click.BadParameter(f"Cannot write to {output}: permission denied", param_hint="--output")
        if target.exists() and hasattr(os, "getuid"):
            # in a sticky directory such as /tmp only the file's or the directory's owner may replace the file
            dir_stat, file_stat = target.parent.stat(), target.stat()
            if dir_stat.st_mode & stat.S_ISVTX and os.getuid() not in (0, file_stat.st_uid, dir_stat.st_uid):
                raise click.BadParameter(
                    f"Cannot replace {output}: it belongs to another user in a sticky directory", param_hint="--output"
                )

    from chainbench.tools.discovery.rpc import (
        ArchiveCheckResult,
        DiscoveryResult,
        RpcDiscovery,
        endpoint_host,
        exception_message,
        write_discovery_results,
    )

    rpc_discovery = RpcDiscovery(endpoint, clients)
    click.echo(f"Please wait, discovering methods available on {endpoint_host(endpoint)}...")

    archive: ArchiveCheckResult | None = None
    if "eth_getBalance" in rpc_discovery.methods:
        archive = rpc_discovery.check_archive()
        click.echo(archive.to_string())
    click.echo("----- Methods -----")

    methods = list(rpc_discovery.methods)
    results: list[DiscoveryResult] = []
    # Requests run concurrently and finish in any order; print each result once those of the methods listed before it
    # are in, so the output keeps the order of the method list
    finished: dict[int, DiscoveryResult] = {}

    def get_discovery_result(index: int, method: str) -> None:
        try:
            result = rpc_discovery.discover_method(method)
        except Exception as e:  # e.g. still rate limited after retrying: report it rather than drop the method
            result = DiscoveryResult(method, None, f"Request failed: {exception_message(e)}", request_failed=True)
        finished[index] = result
        while len(results) in finished:
            ready = finished.pop(len(results))
            results.append(ready)
            click.echo(ready.to_string())

    pool = gevent.pool.Pool(RpcDiscovery.CONCURRENCY)
    for index, method in enumerate(methods):
        pool.spawn(get_discovery_result, index, method)

    pool.join()
    rpc_discovery.http.close()

    if output is not None:
        write_discovery_results(output, endpoint, archive, results)
        click.echo(f"Results saved to {output}")

    if results and all(r.request_failed for r in results):
        click.echo("No method could be checked: every request failed.", err=True)
        sys.exit(1)


@cli.group(name="list", help="Lists values of the given type.")
def _list() -> None:
    pass


@_list.command(
    help="Lists all available client options for method discovery.",
)
def clients() -> None:
    from chainbench.tools.discovery.rpc import RpcDiscovery

    for client in RpcDiscovery.get_clients():
        for unique_client in client.get_name_and_version():
            click.echo(unique_client)


@_list.command(
    help="Lists all available load profiles.",
)
@click.option(
    "-d",
    "--profile-dir",
    default=get_base_path(__file__) / "profile",
    callback=validate_profile_dir,
    type=click.Path(exists=True, dir_okay=True, file_okay=False, path_type=Path),
    help="Profile directory",
)
def profiles(profile_dir: Path) -> None:
    for profile in get_profiles(profile_dir):
        click.echo(profile)


@_list.command(
    help="Lists all available load shapes.",
)
def shapes() -> None:
    for shape in get_profiles(get_base_path(__file__) / "shapes"):
        click.echo(shape)


@_list.command(
    help="Lists all available methods.",
)
def methods() -> None:
    for method_class in all_method_classes:
        click.echo(f"\nMethods for {method_class.__name__}: ")
        task_list = get_subclass_tasks(method_class)
        for task in task_list:
            click.echo(f"- {method_class.task_to_method(task.name)}")


if __name__ == "__main__":
    cli()
