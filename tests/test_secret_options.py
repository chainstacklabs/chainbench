import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import click

from chainbench.main import discover, start
from chainbench.util.cli import LocustOptions

TARGET = "https://node.example.com/0123456789abcdef0123456789abcdef"
REF_URL = "https://ref.example.com/fedcba9876543210fedcba9876543210"
PG_PASSWORD = "pg-secret"


def locust_options(**kwargs) -> LocustOptions:
    options = dict(
        profile_path=Path("profile.py"),
        host="127.0.0.1",
        port=5557,
        users=1,
        workers=1,
        spawn_rate=1,
        test_time="10s",
        log_level="INFO",
        results_path=Path("results"),
        custom_tags=[],
        exclude_tags=[],
        target=TARGET,
        ref_url=REF_URL,
    )
    options.update(kwargs)
    return LocustOptions(**options)  # type: ignore[arg-type]


class LocustProcessTests(unittest.TestCase):
    def test_secrets_are_not_in_the_locust_commands(self) -> None:
        options = locust_options()
        with mock.patch("chainbench.util.cli.get_target_client_version", return_value="geth"):
            timescale = locust_options(timescale=True, pg_host="db", pg_port=5432, pg_username="u", pg_password="pg")
            commands = [
                options.get_master_command(),
                options.get_worker_command(),
                timescale.get_master_command(),
                timescale.get_worker_command(),
            ]
        for command in commands:
            text = " ".join(command)
            self.assertNotIn(TARGET, text)
            self.assertNotIn(REF_URL, text)
            self.assertNotIn("--host", command)
            self.assertNotIn("--ref-url", command)
            self.assertFalse(any(arg.startswith("--pgpassword") for arg in command))

    def test_secrets_are_in_the_locust_environment(self) -> None:
        env = locust_options(timescale=True, pg_password=PG_PASSWORD).get_env({"PATH": "/bin"})

        self.assertEqual(
            env, {"PATH": "/bin", "LOCUST_HOST": TARGET, "CHAINBENCH_REF_URL": REF_URL, "PGPASSWORD": PG_PASSWORD}
        )

    def test_unset_reference_url_is_removed_from_the_environment(self) -> None:
        env = locust_options(ref_url=None).get_env({"CHAINBENCH_REF_URL": "stale"})

        self.assertNotIn("CHAINBENCH_REF_URL", env)

    def test_pg_password_is_only_set_for_timescale(self) -> None:
        self.assertEqual(locust_options(pg_password=PG_PASSWORD).get_env({}).get("PGPASSWORD"), None)
        self.assertEqual(locust_options(pg_password=PG_PASSWORD).get_env({"PGPASSWORD": "own"})["PGPASSWORD"], "own")


def parse(command: click.Command, args: list[str], env: dict[str, str]) -> dict:
    """The option values the command would run with, without running it."""
    with mock.patch.dict(os.environ, env, clear=False):
        for name in ("CHAINBENCH_TARGET", "CHAINBENCH_REF_URL", "CHAINBENCH_PG_PASSWORD"):
            if name not in env:
                os.environ.pop(name, None)
        with command.make_context(command.name, args) as ctx:
            return ctx.params


class SecretOptionSourceTests(unittest.TestCase):
    def test_options_are_read_from_the_environment(self) -> None:
        params = parse(
            start,
            [],
            {"CHAINBENCH_TARGET": TARGET, "CHAINBENCH_REF_URL": REF_URL, "CHAINBENCH_PG_PASSWORD": PG_PASSWORD},
        )

        self.assertEqual((params["target"], params["ref_url"], params["pg_password"]), (TARGET, REF_URL, PG_PASSWORD))

    def test_command_line_wins_over_the_environment(self) -> None:
        params = parse(start, ["--target", "https://cli.example.com"], {"CHAINBENCH_TARGET": TARGET})

        self.assertEqual(params["target"], "https://cli.example.com")

    def test_environment_wins_over_the_config_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "chainbench.toml"
            config.write_text('[start]\ntarget = "https://file.example.com"\n')

            from_env = parse(start, ["-c", str(config)], {"CHAINBENCH_TARGET": TARGET})
            from_file = parse(start, ["-c", str(config)], {})

        self.assertEqual(from_env["target"], TARGET)
        self.assertEqual(from_file["target"], "https://file.example.com")

    def test_empty_environment_variable_is_unset(self) -> None:
        self.assertIsNone(parse(start, [], {"CHAINBENCH_TARGET": ""})["target"])

    def test_discover_reads_the_endpoint_from_the_environment(self) -> None:
        self.assertEqual(parse(discover, [], {"CHAINBENCH_TARGET": TARGET})["endpoint"], TARGET)
        self.assertEqual(
            parse(discover, ["https://cli.example.com"], {"CHAINBENCH_TARGET": TARGET})["endpoint"],
            "https://cli.example.com",
        )


if __name__ == "__main__":
    unittest.main()
