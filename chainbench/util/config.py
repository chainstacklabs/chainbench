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


def load_config_file(path: Path) -> dict[str, t.Any]:
    try:
        with path.open("rb") as f:
            return tomllib.load(f)
    except tomllib.TOMLDecodeError as e:
        raise click.BadParameter(f"{path} is not valid TOML: {e}", param_hint="--config")
    except OSError as e:
        raise click.BadParameter(f"Could not read {path}: {e}", param_hint="--config")


def _config_commands(ctx: click.Context) -> set[str]:
    """Names of the commands that accept --config, which are the tables a config file may have."""
    root = ctx.find_root().command
    if not isinstance(root, click.Group):
        return {ctx.info_name or (ctx.command.name or "")}
    return {
        name for name, command in root.commands.items() if any(p.name == CONFIG_OPTION_NAME for p in command.params)
    }


def _check_scalar(path: Path, where: str, param_type: click.ParamType, value: t.Any) -> t.Any:
    if isinstance(value, (bool, list, dict)):
        raise click.BadParameter(f"{where} must be a single value", param_hint="--config")
    if isinstance(param_type, click.types.IntParamType) and not isinstance(value, int):
        raise click.BadParameter(f"{where} must be a whole number", param_hint="--config")
    if isinstance(param_type, click.Path) and isinstance(value, str):
        resolved = Path(value).expanduser()
        if not resolved.is_absolute():
            resolved = path.parent / resolved
        return str(resolved.resolve())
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
        return [_check_scalar(path, where, param.type, value)]
    return _check_scalar(path, where, param.type, value)


def get_command_config(ctx: click.Context, path: Path, config: dict[str, t.Any]) -> dict[str, t.Any]:
    """Return the values for the current command, keyed by parameter name, after validating the file."""
    command_name = ctx.info_name or (ctx.command.name or "")
    known_sections = _config_commands(ctx)

    for key, value in config.items():
        if not isinstance(value, dict):
            raise click.BadParameter(
                f"'{key}' in {path} must be inside a command table, e.g. [{command_name}]", param_hint="--config"
            )
        if key not in known_sections:
            raise click.BadParameter(
                f"Unknown table [{key}] in {path}. Tables must be named after a command that takes --config: "
                f"{', '.join(sorted(known_sections))}",
                param_hint="--config",
            )

    params = {p.name: p for p in ctx.command.params if p.name and p.name != CONFIG_OPTION_NAME}
    values: dict[str, t.Any] = {}
    for key, value in config.get(command_name, {}).items():
        name = key.replace("-", "_")
        if name not in params:
            valid = ", ".join(sorted(n.replace("_", "-") for n in params))
            raise click.BadParameter(
                f"Unknown option '{key}' in [{command_name}] of {path}. Valid options: {valid}",
                param_hint="--config",
            )
        values[name] = _check_value(path, command_name, key, params[name], value)
    return values


def from_config_file(ctx: click.Context, name: str) -> bool:
    """True if the value of parameter `name` came from the config file rather than the command line or a default."""
    return ctx.get_parameter_source(name) == ParameterSource.DEFAULT_MAP


def conflict_from_same_source(ctx: click.Context, name: str, other: str) -> bool:
    """True if `other` is set and came from the same place as `name` (both from the config file, or both not).

    When one came from the file and the other from the command line, the command line wins without a conflict.
    """
    return ctx.params.get(other) is not None and from_config_file(ctx, name) == from_config_file(ctx, other)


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


def _apply_config(ctx: click.Context, param: click.Parameter, value: Path | None) -> None:
    if value is None:
        return
    values = get_command_config(ctx, value, load_config_file(value))
    # default_map supplies values for options not given on the command line
    ctx.default_map = {**(ctx.default_map or {}), **values}
    click.echo(f"Using config file {value}")


def config_option(f: t.Callable) -> t.Callable:
    """Add a --config option that reads option values for the command from a TOML file."""
    return click.option(
        "-c",
        "--config",
        CONFIG_OPTION_NAME,
        type=click.Path(exists=True, dir_okay=False, file_okay=True, path_type=Path),
        is_eager=True,
        expose_value=False,
        callback=_apply_config,
        help="TOML file with option values for this command, in a table named after the command, e.g. [start]. "
        "Options given on the command line take precedence.",
    )(f)
