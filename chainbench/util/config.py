"""Config file support for chainbench commands.

A config file is a TOML file with one table per command. Keys are the command's long option names, with
dashes or underscores; options given on the command line override values from the file. Example::

    [start]
    profile = "evm.light"
    target = "https://node-url"
    users = 50
    workers = 2
    test-time = "10m"
    headless = true
    autoquit = true
    exclude-tags = ["trace"]

Relative paths in path-type options are resolved against the config file's directory, and ``~`` is expanded.
Options that can be repeated on the command line take a TOML list or a comma-separated string. Numbers given for
text options are used as text, e.g. ``test-time = 60`` is the same as ``--test-time 60``.

Text, path, number and choice options declared with the ``Optional*`` types below treat an empty string as "not
set", so ``--profile ""`` on the command line clears a value the config file sets. An empty string in the file
means the same: the option is left unset.
"""

import sys
import typing as t
from pathlib import Path

import click
from click.core import ParameterSource

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

CONFIG_OPTION_NAME = "config"
_SKIP_CONFIG = "chainbench.skip_config"


class _BlankIsNone:
    """Mixin for parameter types: an empty string means the option is not set."""

    def convert(self, value: t.Any, param: click.Parameter | None, ctx: click.Context | None) -> t.Any:
        if value == "":
            return None
        return super().convert(value, param, ctx)  # type: ignore[misc]


class OptionalStr(_BlankIsNone, click.types.StringParamType):
    pass


class OptionalInt(_BlankIsNone, click.types.IntParamType):
    pass


class OptionalFloat(_BlankIsNone, click.FloatRange):
    pass


class OptionalPath(_BlankIsNone, click.Path):
    pass


class OptionalChoice(_BlankIsNone, click.Choice):
    pass


class ConfigCommand(click.Command):
    """Command class for commands with a --config option.

    Skips loading the config file when help is requested, so ``-c broken.toml --help`` still shows help.
    """

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        if any(arg in ctx.help_option_names for arg in args):
            ctx.meta[_SKIP_CONFIG] = True
        return super().parse_args(ctx, args)


def load_config_file(path: Path) -> dict[str, t.Any]:
    try:
        with path.open("rb") as f:
            return tomllib.load(f)
    except tomllib.TOMLDecodeError as e:
        raise click.BadParameter(f"{path} is not valid TOML: {e}", param_hint="--config")
    except OSError as e:
        raise click.BadParameter(f"Could not read {path}: {e}", param_hint="--config")


def _config_commands(ctx: click.Context) -> dict[str, click.Command]:
    """The commands that accept --config, by name. A config file may have one table for each."""
    root = ctx.find_root().command
    if not isinstance(root, click.Group):
        return {ctx.info_name or (ctx.command.name or ""): ctx.command}
    return {
        name: command
        for name, command in root.commands.items()
        if any(p.name == CONFIG_OPTION_NAME for p in command.params)
    }


def _check_scalar(path: Path, where: str, param_type: click.ParamType, value: t.Any) -> t.Any:
    if isinstance(value, (bool, list, dict)):
        raise click.BadParameter(f"{where} must be a single value", param_hint="--config")
    if value == "" and isinstance(param_type, _BlankIsNone):
        # left unset, as an empty string on the command line
        return value
    if isinstance(param_type, click.types.IntParamType) and not isinstance(value, int):
        raise click.BadParameter(f"{where} must be a whole number", param_hint="--config")
    if isinstance(param_type, click.types.StringParamType) and isinstance(value, (int, float)):
        return str(value)
    if isinstance(param_type, click.Path) and isinstance(value, str) and value != "":
        resolved = Path(value).expanduser()
        if not resolved.is_absolute():
            resolved = path.parent / resolved
        resolved = resolved.resolve()
        if param_type.exists and not resolved.exists():
            raise click.BadParameter(f"{where}: {resolved} does not exist", param_hint="--config")
        return str(resolved)
    return value


def _check_value(path: Path, section: str, key: str, param: click.Parameter, value: t.Any) -> t.Any:
    """Reject values whose TOML type does not fit the option, instead of letting click coerce them silently."""
    where = f"'{key}' in [{section}] of {path}"
    if isinstance(param, click.Option) and param.is_flag:
        if not isinstance(value, bool):
            raise click.BadParameter(f"{where} must be true or false", param_hint="--config")
        return value
    if isinstance(value, list):
        if not param.multiple:
            raise click.BadParameter(
                f"{where} takes a single value, not a list. "
                f'For options that take a comma-separated list write one string, e.g. {key} = "a,b"',
                param_hint="--config",
            )
        return [_check_scalar(path, where, param.type, v) for v in value]
    if param.multiple:
        if isinstance(value, str):
            # same as on the command line, where repeatable options also accept "a,b"
            return [_check_scalar(path, where, param.type, v.strip()) for v in value.split(",") if v.strip()]
        return [_check_scalar(path, where, param.type, value)]
    return _check_scalar(path, where, param.type, value)


def _command_params(command: click.Command) -> dict[str, click.Parameter]:
    return {p.name: p for p in command.params if p.name and p.name != CONFIG_OPTION_NAME}


def _check_section(path: Path, section: str, command: click.Command, values: dict[str, t.Any]) -> dict[str, t.Any]:
    params = _command_params(command)
    checked: dict[str, t.Any] = {}
    seen: dict[str, str] = {}
    for key, value in values.items():
        name = key.replace("-", "_")
        if name in seen:
            raise click.BadParameter(
                f"'{seen[name]}' and '{key}' in [{section}] of {path} are the same option; give it once",
                param_hint="--config",
            )
        seen[name] = key
        if name not in params:
            valid = ", ".join(sorted(n.replace("_", "-") for n in params))
            raise click.BadParameter(
                f"Unknown option '{key}' in [{section}] of {path}. Valid options: {valid}",
                param_hint="--config",
            )
        checked[name] = _check_value(path, section, key, params[name], value)
    return checked


def get_command_config(ctx: click.Context, path: Path, config: dict[str, t.Any]) -> dict[str, t.Any]:
    """Return the values for the current command, keyed by parameter name, after validating the whole file."""
    command_name = ctx.info_name or (ctx.command.name or "")
    commands = _config_commands(ctx)

    for key, value in config.items():
        if not isinstance(value, dict):
            raise click.BadParameter(
                f"'{key}' in {path} must be inside a command table, e.g. [{command_name}]", param_hint="--config"
            )
        if key not in commands:
            raise click.BadParameter(
                f"Unknown table [{key}] in {path}. Tables must be named after a command that takes --config: "
                f"{', '.join(sorted(commands))}",
                param_hint="--config",
            )

    values: dict[str, t.Any] = {}
    # check every table, not only this command's, so a mistake in [discover] shows up when running start too
    for section, command in commands.items():
        checked = _check_section(path, section, command, config.get(section, {}))
        if section == command_name:
            values = checked
    return values


def from_config_file(ctx: click.Context, name: str) -> bool:
    """True if the value of parameter `name` came from the config file rather than the command line or a default."""
    return ctx.get_parameter_source(name) == ParameterSource.DEFAULT_MAP


def from_command_line(ctx: click.Context, name: str) -> bool:
    """True if the value of parameter `name` was given on the command line."""
    return ctx.get_parameter_source(name) == ParameterSource.COMMANDLINE


def drop_config_values_overridden_by_cli(ctx: click.Context, names: t.Sequence[str]) -> dict[str, t.Any]:
    """For options that are alternatives to each other, ignore the ones set in the config file when any of them
    was given on the command line, so a command-line choice always wins over the file.

    Returns the parameter values with the dropped ones set to None.
    """
    values = {name: ctx.params.get(name) for name in names}
    if any(ctx.get_parameter_source(name) == ParameterSource.COMMANDLINE for name in names):
        for name in names:
            if from_config_file(ctx, name) and values[name] is not None:
                click.echo(f"Ignoring '{name.replace('_', '-')}' from the config file: overridden on the command line")
                values[name] = None
    return values


def _apply_config(ctx: click.Context, param: click.Parameter, value: t.Sequence[Path]) -> None:
    # The option is declared multiple only so that a repeated --config can be rejected, in any spelling
    # (-c a, -ca, --config=a), instead of click silently keeping the last one
    if not value or ctx.resilient_parsing or ctx.meta.get(_SKIP_CONFIG):
        return
    if len(value) > 1:
        raise click.UsageError("--config can only be given once", ctx=ctx)
    path = value[0]
    values = get_command_config(ctx, path, load_config_file(path))
    # default_map supplies values for options not given on the command line
    ctx.default_map = {**(ctx.default_map or {}), **values}
    click.echo(f"Using config file {path}")


def config_option(f: t.Callable) -> t.Callable:
    """Add a --config option that reads option values for the command from a TOML file.

    Declare the command with ``cls=ConfigCommand``.
    """
    return click.option(
        "-c",
        "--config",
        CONFIG_OPTION_NAME,
        type=click.Path(exists=True, dir_okay=False, file_okay=True, path_type=Path),
        multiple=True,
        is_eager=True,
        expose_value=False,
        callback=_apply_config,
        help="TOML file with option values for this command, in a table named after the command, e.g. [start]. "
        "Options given on the command line take precedence.",
    )(f)
