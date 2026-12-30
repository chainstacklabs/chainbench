import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import click

from chainbench.main import start
from chainbench.util.cli import LocustOptions
from chainbench.util.event import TEST_DATA_EXIT_CODE, on_quitting
from chainbench.util.thresholds import (
    THRESHOLDS_EXIT_CODE,
    Thresholds,
    check_thresholds,
    parse_duration_ms,
    parse_ratio,
)


class FakeStats:
    def __init__(self, num_requests=1000, fail_ratio=0.0, p95=100.0, p99=200.0, total_rps=50.0):
        self.num_requests = num_requests
        self.fail_ratio = fail_ratio
        self.total_rps = total_rps
        self._percentiles = {0.95: p95, 0.99: p99}

    def get_response_time_percentile(self, percent: float) -> float:
        return self._percentiles[percent]


class ParseTests(unittest.TestCase):
    def test_durations(self) -> None:
        for text, expected in (("500ms", 500), ("2s", 2000), ("1.5s", 1500), ("250", 250), (" 3 S ", 3000)):
            with self.subTest(text=text):
                self.assertEqual(parse_duration_ms(text), expected)

    def test_invalid_durations(self) -> None:
        for text in ("", "fast", "5m", "-1s", "0ms", "1,5s"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                parse_duration_ms(text)

    def test_ratios(self) -> None:
        for text, expected in (("0.01", 0.01), ("1%", 0.01), ("0", 0.0), ("100%", 1.0), ("0.5 %", 0.005)):
            with self.subTest(text=text):
                self.assertAlmostEqual(parse_ratio(text), expected)

    def test_invalid_ratios(self) -> None:
        for text in ("", "a lot", "2", "150%", "-0.1"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                parse_ratio(text)


class StartOptionTests(unittest.TestCase):
    def params(self, *args: str) -> dict:
        with start.make_context("start", list(args)) as ctx:
            return ctx.params

    def test_no_thresholds_by_default(self) -> None:
        params = self.params()
        for name in ("max_fail_ratio", "max_p95", "max_p99", "min_rps"):
            self.assertIsNone(params[name])

    def test_command_line_values_are_converted(self) -> None:
        params = self.params("--max-fail-ratio", "1%", "--max-p95", "500ms", "--max-p99", "2s", "--min-rps", "100")

        self.assertAlmostEqual(params["max_fail_ratio"], 0.01)
        self.assertEqual(params["max_p95"], 500)
        self.assertEqual(params["max_p99"], 2000)
        self.assertEqual(params["min_rps"], 100)

    def test_invalid_values_are_rejected(self) -> None:
        for args in (["--max-p95", "fast"], ["--max-fail-ratio", "2"], ["--min-rps", "-1"]):
            with self.subTest(args=args), self.assertRaises(click.BadParameter):
                self.params(*args)

    def test_config_file_values(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "chainbench.toml"
            config.write_text('[start]\nmax-fail-ratio = 0.05\nmax-p95 = 300\nmax-p99 = "1.5s"\nmin-rps = 20\n')
            params = self.params("--config", str(config), "--max-p95", "")

        self.assertAlmostEqual(params["max_fail_ratio"], 0.05)
        self.assertIsNone(params["max_p95"])  # an empty string on the command line clears the file's value
        self.assertEqual(params["max_p99"], 1500)
        self.assertEqual(params["min_rps"], 20)


class CheckThresholdsTests(unittest.TestCase):
    def test_no_thresholds_no_checks(self) -> None:
        self.assertEqual(check_thresholds(Thresholds(), FakeStats()), [])

    def test_every_threshold_met(self) -> None:
        thresholds = Thresholds(max_fail_ratio=0.01, max_p95=100, max_p99=500, min_rps=50)

        results = check_thresholds(thresholds, FakeStats(fail_ratio=0.01))

        self.assertEqual(len(results), 4)
        self.assertTrue(all(result.passed for result in results))
        self.assertEqual(str(results[0]), "CHECK PASSED: fail ratio was 1.00% (threshold: at most 1.00%)")

    def test_each_missed_threshold_fails(self) -> None:
        stats = FakeStats(fail_ratio=0.2, p95=640, p99=2500, total_rps=12.5)
        thresholds = Thresholds(max_fail_ratio=0.01, max_p95=500, max_p99=2000, min_rps=100)

        self.assertEqual(
            [str(result) for result in check_thresholds(thresholds, stats)],
            [
                "CHECK FAILED: fail ratio was 20.00% (threshold: at most 1.00%)",
                "CHECK FAILED: p95 was 640 ms (threshold: at most 500 ms)",
                "CHECK FAILED: p99 was 2500 ms (threshold: at most 2000 ms)",
                "CHECK FAILED: requests per second was 12.50 (threshold: at least 100.00)",
            ],
        )

    def test_only_set_thresholds_are_checked(self) -> None:
        results = check_thresholds(Thresholds(max_p99=100), FakeStats(p99=150))

        self.assertEqual([str(r) for r in results], ["CHECK FAILED: p99 was 150 ms (threshold: at most 100 ms)"])

    def test_a_run_without_requests_fails(self) -> None:
        results = check_thresholds(Thresholds(max_fail_ratio=0.5), FakeStats(num_requests=0))

        self.assertFalse(results[0].passed)
        self.assertIn("no requests were made", str(results[0]))


class MasterCommandTests(unittest.TestCase):
    def options(self, thresholds: Thresholds) -> LocustOptions:
        return LocustOptions(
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
            target="https://node",
            thresholds=thresholds,
        )

    def test_thresholds_go_to_the_master_only(self) -> None:
        options = self.options(Thresholds(max_fail_ratio=0.01, max_p95=500))

        master = options.get_master_command()
        self.assertEqual(master[master.index("--max-fail-ratio") + 1], "0.01")
        self.assertEqual(master[master.index("--max-p95") + 1], "500.0")
        self.assertNotIn("--max-p99", master)
        self.assertNotIn("--min-rps", master)
        self.assertNotIn("--max-fail-ratio", options.get_worker_command())

    def test_no_thresholds_no_arguments(self) -> None:
        master = self.options(Thresholds()).get_master_command()

        self.assertFalse([arg for arg in master if arg.startswith(("--max-", "--min-rps"))])


class OnQuittingTests(unittest.TestCase):
    def environment(self, stats: FakeStats, exit_code: int | None = None, **thresholds) -> SimpleNamespace:
        options = SimpleNamespace(
            **{"max_fail_ratio": None, "max_p95": None, "max_p99": None, "min_rps": None, **thresholds}
        )
        return SimpleNamespace(
            runner=None, parsed_options=options, stats=SimpleNamespace(total=stats), process_exit_code=exit_code
        )

    def test_missed_threshold_sets_the_exit_code(self) -> None:
        environment = self.environment(FakeStats(fail_ratio=0.5), max_fail_ratio=0.01)

        on_quitting(environment)  # type: ignore[arg-type]

        self.assertEqual(environment.process_exit_code, THRESHOLDS_EXIT_CODE)
        self.assertNotEqual(THRESHOLDS_EXIT_CODE, TEST_DATA_EXIT_CODE)

    def test_met_thresholds_leave_the_exit_code_alone(self) -> None:
        environment = self.environment(FakeStats(), max_fail_ratio=0.01, min_rps=10)

        on_quitting(environment)  # type: ignore[arg-type]

        self.assertIsNone(environment.process_exit_code)

    def test_no_thresholds_leave_the_exit_code_alone(self) -> None:
        environment = self.environment(FakeStats(num_requests=0, fail_ratio=1.0))

        on_quitting(environment)  # type: ignore[arg-type]

        self.assertIsNone(environment.process_exit_code)

    def test_test_data_failure_keeps_its_exit_code(self) -> None:
        environment = self.environment(FakeStats(num_requests=0), TEST_DATA_EXIT_CODE, max_fail_ratio=0.01)

        on_quitting(environment)  # type: ignore[arg-type]

        self.assertEqual(environment.process_exit_code, TEST_DATA_EXIT_CODE)


if __name__ == "__main__":
    unittest.main()
