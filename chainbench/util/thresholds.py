"""Pass/fail thresholds for a run, checked on the master when it quits."""

import re
import typing as t
from dataclasses import dataclass, fields

import click

from chainbench.util.config import OptionalStr

# The master exits with this code when a run misses a threshold, so the chainbench CLI can tell it apart from Locust's
# own exit codes (1 means some requests failed) and from TEST_DATA_EXIT_CODE (3)
THRESHOLDS_EXIT_CODE = 4

_DURATION = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(ms|s)?\s*$", re.IGNORECASE)
_RATIO = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(%)?\s*$")


def parse_duration_ms(value: str) -> float:
    """Parse a response time such as "500ms", "2s" or "1.5s" into milliseconds; a plain number is milliseconds."""
    match = _DURATION.match(value)
    if not match:
        raise ValueError(f"{value!r} is not a duration, e.g. 500ms or 2s")
    number, unit = float(match.group(1)), (match.group(2) or "ms").lower()
    milliseconds = number * 1000 if unit == "s" else number
    if milliseconds <= 0:
        raise ValueError(f"{value!r} must be greater than zero")
    return milliseconds


def parse_ratio(value: str) -> float:
    """Parse a share of requests such as "0.01" or "1%" into a ratio between 0 and 1."""
    match = _RATIO.match(value)
    if not match:
        raise ValueError(f"{value!r} is not a ratio, e.g. 0.01 or 1%")
    ratio = float(match.group(1)) / (100 if match.group(2) else 1)
    if ratio > 1:
        raise ValueError(f"{value!r} must be between 0 and 1 (or 0% and 100%)")
    return ratio


class Duration(OptionalStr):
    """A response time option: "500ms", "2s", or a plain number of milliseconds. Converts to milliseconds."""

    name = "duration"

    def convert(self, value: t.Any, param: click.Parameter | None, ctx: click.Context | None) -> t.Any:
        value = super().convert(value, param, ctx)
        if value is None:
            return None
        try:
            return parse_duration_ms(value)
        except ValueError as e:
            self.fail(str(e), param, ctx)


class Ratio(OptionalStr):
    """A share of requests: "0.01" or "1%". Converts to a ratio between 0 and 1."""

    name = "ratio"

    def convert(self, value: t.Any, param: click.Parameter | None, ctx: click.Context | None) -> t.Any:
        value = super().convert(value, param, ctx)
        if value is None:
            return None
        try:
            return parse_ratio(value)
        except ValueError as e:
            self.fail(str(e), param, ctx)


@dataclass
class Thresholds:
    max_fail_ratio: float | None = None
    max_p95: float | None = None  # milliseconds
    max_p99: float | None = None  # milliseconds
    min_rps: float | None = None

    @classmethod
    def from_options(cls, options: t.Any) -> "Thresholds":
        return cls(**{f.name: getattr(options, f.name, None) for f in fields(cls)})

    def is_set(self) -> bool:
        return any(getattr(self, f.name) is not None for f in fields(self))

    def locust_args(self) -> list[str]:
        """The master's command line arguments for these thresholds."""
        args: list[str] = []
        for f in fields(self):
            value = getattr(self, f.name)
            if value is not None:
                args += [f"--{f.name.replace('_', '-')}", repr(float(value))]
        return args


@dataclass
class CheckResult:
    passed: bool
    description: str
    name: str = ""
    value: float | None = None
    threshold: float | None = None
    comparison: str = ""  # "<=" or ">=": how value must compare to threshold to pass

    def __str__(self) -> str:
        return f"CHECK {'PASSED' if self.passed else 'FAILED'}: {self.description}"

    def to_json(self) -> dict[str, t.Any]:
        return {
            "name": self.name,
            "passed": self.passed,
            "value": self.value,
            "threshold": self.threshold,
            "comparison": self.comparison,
        }


class _Stats(t.Protocol):
    """The parts of Locust's StatsEntry the checks use."""

    num_requests: int
    fail_ratio: float
    total_rps: float

    def get_response_time_percentile(self, percent: float) -> float: ...


def _ms(value: float) -> str:
    return f"{value:g} ms"


def _percent(value: float) -> str:
    return f"{value * 100:.2f}%"


def _rps(value: float) -> str:
    return f"{value:.2f}"


def check_thresholds(thresholds: Thresholds, total: _Stats) -> list[CheckResult]:
    """Check the aggregated stats of a run against each threshold that is set."""
    # (key used in summary.json, name in messages, threshold, measure, format, whether the threshold is a maximum)
    checks: list[tuple[str, str, float | None, t.Callable[[], float], t.Callable[[float], str], bool]] = [
        ("max_fail_ratio", "fail ratio", thresholds.max_fail_ratio, lambda: total.fail_ratio, _percent, True),
        ("max_p95", "p95", thresholds.max_p95, lambda: total.get_response_time_percentile(0.95), _ms, True),
        ("max_p99", "p99", thresholds.max_p99, lambda: total.get_response_time_percentile(0.99), _ms, True),
        ("min_rps", "requests per second", thresholds.min_rps, lambda: total.total_rps, _rps, False),
    ]
    results: list[CheckResult] = []
    for key, name, limit, measure, show, is_max in checks:
        if limit is None:
            continue
        bound = f"{'at most' if is_max else 'at least'} {show(limit)}"
        comparison = "<=" if is_max else ">="
        if total.num_requests == 0:
            # A run that made no requests says nothing about the endpoint, so it does not pass
            description = f"{name}: no requests were made (threshold: {bound})"
            results.append(CheckResult(False, description, key, None, limit, comparison))
            continue
        value = measure()
        passed = value <= limit if is_max else value >= limit
        description = f"{name} was {show(value)} (threshold: {bound})"
        results.append(CheckResult(passed, description, key, value, limit, comparison))
    return results
