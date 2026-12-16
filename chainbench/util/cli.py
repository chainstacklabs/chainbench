import os
import subprocess
import typing as t
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from geventhttpclient import URL

from chainbench.util.http import (
    HttpClient,
    HttpErrorLevel,
    HttpStatusError,
    JsonRpcError,
)
from chainbench.util.notify import NoopNotifier, Notifier

# Environment variables Locust reads for --host, chainbench's Locust plugin for --ref-url, and locust-plugins for
# --pgpassword
LOCUST_HOST_ENV_VAR = "LOCUST_HOST"
REF_URL_ENV_VAR = "CHAINBENCH_REF_URL"
PG_PASSWORD_ENV_VAR = "PGPASSWORD"


def get_base_path(src_path: str | Path) -> Path:
    """Get base path."""
    curr_path = Path(src_path).resolve()
    base_path = curr_path.parent
    return base_path


def get_profile_path(base_path: Path, profile: str) -> Path:
    """Get profile path."""
    profile_parts = profile.split(".")
    profile_path = base_path / f"{'/'.join(profile_parts)}.py"
    return profile_path


def get_profiles(profile_dir: Path) -> list[str]:
    """Get list of profiles in given directory."""
    from locust.argument_parser import parse_locustfile_paths

    result = []
    for locustfile in parse_locustfile_paths([profile_dir.__str__()]):
        locustfile_path = Path(locustfile).relative_to(profile_dir)
        if locustfile_path.parent.__str__() != ".":
            result.append(".".join(locustfile_path.parts[:-1]) + "." + locustfile_path.parts[-1][:-3])
        else:
            result.append(locustfile_path.parts[0][:-3])
    return result


def validate_profile_path(profile_path: Path) -> None:
    """Validate profile path."""
    abs_profile_path = profile_path.resolve()
    if not profile_path.resolve().exists():
        raise FileNotFoundError(f"Profile file not found: {profile_path}")
    profiles = get_profiles(abs_profile_path.parent)
    if profile_path.stem.removesuffix(".py") not in profiles:
        raise ValueError(f"Profile file not found: {profile_path}")


def generate_unique_dir_name() -> str:
    return datetime.now().strftime("%Y-%m-%d_%H-%M-%S")


def ensure_results_dir(profile: str, parent_dir: Path, run_id: str | None = None) -> Path:
    if run_id is not None:
        results_dir = (parent_dir / run_id).resolve()
    else:
        results_dir = (parent_dir / profile / generate_unique_dir_name()).resolve()
    if not results_dir.exists():
        results_dir.mkdir(parents=True, exist_ok=True)

    return results_dir


def get_timescale_args(
    pg_host: str | None,
    pg_port: int | None,
    pg_username: str | None,
) -> list[str]:
    # The password is passed in the PGPASSWORD environment variable, see LocustOptions.get_env
    return [
        "--timescale",
        f"--pghost={pg_host}",
        f"--pgport={pg_port}",
        f"--pguser={pg_username}",
    ]


def get_url_domain(target_url: str) -> str:
    """Get domain from URL."""
    return URL(target_url).host


def get_target_client_version(target_url: str) -> str:
    """Get client version from target URL."""
    http = HttpClient(target_url, error_level=HttpErrorLevel.ClientError)

    def _get_version_rpc(_method: str, _path: str) -> str:
        try:
            _response = http.make_rpc_call(method=_method, path=_path)
            return str(_response)
        except (JsonRpcError, HttpStatusError):
            return "unknown"

    rpc_methods = [
        "web3_clientVersion",
        "getVersion",
        ("pathfinder_version", "/rpc/pathfinder/v0.1"),
        "juno_version",
        "nodeVersion",
    ]

    for rpc_method in rpc_methods:
        if isinstance(rpc_method, tuple):
            method, path = rpc_method
        else:
            method = rpc_method
            path = ""
        version = _get_version_rpc(method, path)
        if version != "unknown":
            return version

    try:
        response = http.get("eth/v1/node/version")
        return response.json["data"]["version"]
    except (JsonRpcError, HttpStatusError):
        return "unknown"


@dataclass
class LocustOptions:
    profile_path: Path
    host: str
    port: int
    users: int
    workers: int
    spawn_rate: int
    test_time: str
    log_level: str
    results_path: Path
    custom_tags: list[str]
    exclude_tags: list[str]
    target: str
    shape_path: Path | None = None
    headless: bool = False
    timescale: bool = False
    pg_host: str | None = None
    pg_port: int | None = None
    pg_username: str | None = None
    pg_password: str | None = None
    override_plan_name: str | None = None
    use_latest_blocks: bool = False
    size: str | None = None
    method: str | None = None
    enable_class_picker: bool = False
    batch_size: int | None = None
    ref_url: str | None = None
    start_block: int | None = None
    end_block: int | None = None
    seed: int | None = None
    test_data_file: Path | None = None
    save_test_data: Path | None = None

    # The commands are argument lists passed to subprocess.Popen as they are, so paths with spaces, quotes or
    # backslashes reach Locust unchanged on every platform

    def get_profile_args(self) -> list[str]:
        profile_args = f"{self.profile_path},{self.shape_path}" if self.shape_path else str(self.profile_path)
        return ["-f", profile_args]

    def get_master_command(self) -> list[str]:
        """Generate master command."""
        command = [
            "locust",
            *self.get_profile_args(),
            "--master",
            "--master-bind-host", self.host,
            "--master-bind-port", str(self.port),
            "--web-host", self.host,
            "-u", str(self.users),
            "-r", str(self.spawn_rate),
            "--run-time", self.test_time,
            "--html", str(self.results_path / "report.html"),
            "--csv", str(self.results_path / "report.csv"),
            "--logfile", str(self.results_path / "report.log"),
            "--loglevel", self.log_level,
            "--expect-workers", str(self.workers),
            "--size", str(self.size),
        ]  # fmt: skip

        if self.enable_class_picker:
            command.append("--class-picker")

        # Only the master fetches or loads test data; workers receive it from the master
        if self.test_data_file is not None:
            command += ["--test-data-file", str(self.test_data_file)]
        if self.save_test_data is not None:
            command += ["--save-test-data", str(self.save_test_data)]

        return command + self.get_extra_options()

    def get_worker_command(self, worker_id: int = 0) -> list[str]:
        """Generate worker command."""
        command = [
            "locust",
            *self.get_profile_args(),
            "--worker",
            "--master-host", self.host,
            "--master-port", str(self.port),
            "--logfile", str(self.results_path / f"worker_{worker_id}.log"),
            "--loglevel", self.log_level,
            "--stop-timeout", "30",
        ]  # fmt: skip
        return command + self.get_extra_options()

    def get_extra_options(self) -> list[str]:
        command: list[str] = []
        if self.timescale:
            command += get_timescale_args(self.pg_host, self.pg_port, self.pg_username)
            if self.override_plan_name is not None:
                command += ["--override-plan-name", self.override_plan_name]
            from importlib import metadata

            command += ["--test-version", f"chainbench-{metadata.version('chainbench')}"]
            command += ["--description", f"{get_url_domain(self.target)} [{get_target_client_version(self.target)}]"]

        if self.headless:
            command.append("--headless")

        if len(self.exclude_tags) > 0:
            command += ["--exclude-tags", *self.exclude_tags]

        if len(self.custom_tags) > 0:
            command += ["--tags", *self.custom_tags]

        if self.use_latest_blocks:
            command += ["--use-latest-blocks", "True"]
        else:
            if self.start_block is not None:
                command += ["--start-block", str(self.start_block)]
            if self.end_block is not None:
                command += ["--end-block", str(self.end_block)]

        if self.method is not None:
            command += ["--method", self.method]

        if self.batch_size is not None:
            command += ["--batch-size", str(self.batch_size)]

        if self.seed is not None:
            command += ["--seed", str(self.seed)]
        return command

    def get_env(self, base: t.Mapping[str, str] | None = None) -> dict[str, str]:
        """Environment for the Locust master and workers: ``base`` (default: this process's environment) with the
        options that may hold a secret. Passed this way, the target URL, reference URL and PG password do not show
        in the process list, as command line arguments do."""
        env = dict(os.environ if base is None else base)
        # Unset when not given, so a value left in the environment is not used by mistake
        for name, value in ((LOCUST_HOST_ENV_VAR, self.target), (REF_URL_ENV_VAR, self.ref_url)):
            if value is None:
                env.pop(name, None)
            else:
                env[name] = value
        if self.timescale and self.pg_password is not None:
            env[PG_PASSWORD_ENV_VAR] = self.pg_password
        return env


@dataclass
class ContextData:
    workers: list[subprocess.Popen] = field(default_factory=list)
    master: subprocess.Popen | None = None
    monitors: list[subprocess.Popen] = field(default_factory=list)
    notifier: Notifier = field(default_factory=NoopNotifier)
