"""GBS Command Line Interface

Main entry point for the gbs command.
"""

import asyncclick as click
import sys
from pathlib import Path

from ..logging import setup_logging, get_logger, get_log_file
from ..config.model import ConfigError, GBSConfig
from ..ui import FeedbackHub, SimpleBackend, set_global_hub
from ..ui.messages import MessageSeverity, LogLevel
from .group import ReMatchGroup
from ._tool_overrides import (
    TOOL_SYNTAX, TOOL_VERSION_SYNTAX, PRECEDENCE_SYNTAX,
    parse_backend_kv, parse_backend_precedence, check_backend_kv,
)

# Try to import Rich backend
try:
    from ..ui import RichBackend, is_rich_available
    _has_rich = is_rich_available()
except ImportError:
    _has_rich = False


def discover_project_files() -> list[Path]:
    """List the candidate project files in the current directory.

    Callers decide what an empty result means: most commands need a
    project and treat it as an error, while partition validation falls
    back to the configuration alone.
    """
    import glob
    import os

    # Use glob.glob to avoid asyncio issues with Path.glob
    return [Path(f) for f in glob.glob("*.gbs.yaml", root_dir=os.getcwd())]


def find_project_file() -> Path:
    """Find project file in current directory

    Looks for *.gbs.yaml files. If exactly one is found, returns it.
    Otherwise raises an error.

    Returns:
        Path to the project file

    Raises:
        click.ClickException: If no project file or multiple project files found
    """
    project_files = discover_project_files()

    if len(project_files) == 0:
        raise click.ClickException(
            "No project file found. Please specify with -f/--file or create a *.gbs.yaml file."
        )
    elif len(project_files) > 1:
        files_str = ", ".join(str(f.name) for f in project_files)
        raise click.ClickException(
            f"Multiple project files found: {files_str}. Please specify which one with -f/--file."
        )

    return project_files[0]


def parse_filter_vars(filter_specs: tuple[str, ...]) -> dict[str, str | int]:
    """Parse ``var=value`` filter options into a filter-vars dict.

    Values that look like integers are coerced to ``int`` so that numeric
    filter expressions (e.g. ``sim=0``) evaluate correctly.
    """
    filter_vars: dict[str, str | int] = {}
    for spec in filter_specs:
        if "=" not in spec:
            raise click.ClickException(
                f"Invalid filter '{spec}', expected format: var=value"
            )
        var, value = spec.split("=", 1)
        try:
            filter_vars[var] = int(value)
        except ValueError:
            filter_vars[var] = value
    return filter_vars


def get_project_file(ctx) -> Path:
    """Get project file from context, with auto-discovery if needed

    Args:
        ctx: Click context

    Returns:
        Path to the project file

    Raises:
        click.ClickException: If no project file found or multiple found
    """
    project_file = ctx.obj.get("project_file_option")
    if project_file is None:
        project_file = find_project_file()
    return project_file


DEFAULT_MAX_LOG_COUNT = 10

# Command groups that run where the user's files are not: `remote
# serve` starts wherever ssh lands on the remote host. They log to
# standard error only, unless a log directory is given explicitly.
NO_LOG_FILE_COMMANDS = {"remote"}


@click.group(cls = ReMatchGroup)
@click.version_option()
@click.option(
    "-C", "--directory",
    type=click.Path(exists=True, file_okay=False, dir_okay=True, path_type=Path),
    help="Change to directory before executing command"
)
@click.option(
    "-v", "--verbose",
    is_flag=True,
    help="Enable verbose output (INFO level)"
)
@click.option(
    "-d", "--debug",
    is_flag=True,
    help="Enable debug output (DEBUG level)"
)
@click.option(
    "-q", "--quiet",
    is_flag=True,
    help="Only show errors"
)
@click.option(
    "-P", "--no-progress",
    is_flag=True,
    help="Disable progress bars"
)
@click.option(
    "--log-dir",
    type=click.Path(path_type=Path),
    help="Custom directory for log files (default: gbs-build/logs)"
)
@click.option(
    "-t", "--tool",
    "tool_overrides",
    multiple=True,
    metavar=TOOL_SYNTAX,
    help="Override tool for a backend (e.g. gowin=gowin:1.9.12.04). "
         "May be given multiple times."
)
@click.option(
    "--tool-version",
    "tool_version_overrides",
    multiple=True,
    metavar=TOOL_VERSION_SYNTAX,
    help="Pin a tool version for a backend (e.g. yosys=2026-03-24). "
         "May be given multiple times."
)
@click.option(
    "--precedence",
    "precedence_overrides",
    multiple=True,
    metavar=PRECEDENCE_SYNTAX,
    help="Set a backend's precedence, used to choose between plans "
         "that remain viable (e.g. yavs=10). May be given multiple times."
)
@click.pass_context
async def cli(
    ctx,
    directory: Path | None,
    verbose: bool,
    debug: bool,
    quiet: bool,
    no_progress: bool,
    log_dir: Path | None,
    tool_overrides,
    tool_version_overrides,
    precedence_overrides,
):
    """GBS: Gateware Build System

    A build system for gateware projects.
    """
    if quiet and (verbose or debug):
        raise click.UsageError("--quiet cannot be combined with --verbose or --debug")

    # Change directory if -C specified
    import os
    original_cwd = None
    if directory is not None:
        original_cwd = Path.cwd()
        os.chdir(directory)

    # Set up logging (after changing directory so logs go to correct location)
    gbs_logger = setup_logging(
        verbose=verbose,
        debug=debug,
        quiet=quiet,
        log_dir=log_dir,
        log_file=log_dir is not None or ctx.invoked_subcommand not in NO_LOG_FILE_COMMANDS,
    )
    logger = get_logger()

    if original_cwd is not None:
        logger.debug(f"Changed directory from {original_cwd} to {directory}")

    # Load GBS configuration
    logger.debug("Loading GBS configuration...")
    try:
        gbs_config = GBSConfig.load()
    except ConfigError as e:
        raise click.ClickException(str(e)) from e

    # Confine gbs and the tools it starts before anything heavy runs
    from ..build.resources import confine
    confine(gbs_config.resource_limits)

    # Cleanup old logs based on config (0 = keep all)
    max_log_count = gbs_config.max_log_count if gbs_config.max_log_count is not None else DEFAULT_MAX_LOG_COUNT
    gbs_logger.cleanup_old_logs(max_log_count)

    # Determine minimum severity based on flags
    if debug:
        min_severity = MessageSeverity.DEBUG
        min_log_level = LogLevel.DEBUG
    elif verbose:
        min_severity = MessageSeverity.INFO
        min_log_level = LogLevel.INFO
    elif quiet:
        min_severity = MessageSeverity.ERROR
        min_log_level = LogLevel.ERROR
    else:
        min_severity = MessageSeverity.WARNING
        min_log_level = LogLevel.WARNING

    # Determine if progress bars should be shown
    # Disable if: verbose, debug, quiet, or --no-progress flag
    show_progress = not verbose and not debug and not quiet and not no_progress

    # Create FeedbackHub for unified UI output
    # Use RichBackend if available and stdout is a TTY, otherwise SimpleBackend
    if _has_rich and sys.stdout.isatty() and not verbose and not debug:
        terminal_backend = RichBackend(
            show_progress=show_progress,
            min_severity=min_severity,
            min_log_level=min_log_level,
            quiet=quiet,
            file_url_template=gbs_config.file_url_template
        )
        logger.debug("Using RichBackend for fancy terminal output")
    else:
        terminal_backend = SimpleBackend(
            show_progress=show_progress,
            min_severity=min_severity,
            min_log_level=min_log_level,
            quiet=quiet,
        )
        logger.debug("Using SimpleBackend for plain text output")

    # Add FileBackend for structured logging to file
    # This captures all UIReporter messages to the log file
    from ..ui.backends.file import FileBackend
    log_file_path = get_log_file()
    if log_file_path:
        file_backend = FileBackend(
            file_path=log_file_path,
            format='text',
            min_severity=MessageSeverity.DEBUG,  # Log everything to file
            min_log_level=LogLevel.DEBUG,         # Log everything to file
            include_progress=True
        )
        backends = [terminal_backend, file_backend]
        logger.debug(f"Added FileBackend logging to {log_file_path}")
    else:
        backends = [terminal_backend]
        logger.debug("No log file, FileBackend disabled")

    hub = FeedbackHub(backends)
    await hub.__aenter__()

    # Set as global hub
    set_global_hub(hub)

    # Parse the tool overrides once here and store them on the
    # gbs_config object. Every command that goes through the planner
    # picks them up transparently — no per-command threading needed.
    gbs_config.tool_overrides = parse_backend_kv(tool_overrides, "--tool")
    gbs_config.tool_version_overrides = parse_backend_kv(
        tool_version_overrides, "--tool-version"
    )
    precedence_config = list(gbs_config.backend_precedence)
    precedence_cli = parse_backend_precedence(precedence_overrides)
    gbs_config.backend_precedence = precedence_config + precedence_cli
    if (gbs_config.tool_overrides or gbs_config.tool_version_overrides
            or gbs_config.backend_precedence):
        from ..plugins.loader import get_plugin_registry
        backend_names = [b.name for b in get_plugin_registry().get_all_backends()]
        check_backend_kv(gbs_config.tool_overrides, "--tool",
                         TOOL_SYNTAX, backend_names)
        check_backend_kv(gbs_config.tool_version_overrides, "--tool-version",
                         TOOL_VERSION_SYNTAX, backend_names)
        check_backend_kv(precedence_config, "backend_precedence",
                         PRECEDENCE_SYNTAX, backend_names)
        check_backend_kv(precedence_cli, "--precedence",
                         PRECEDENCE_SYNTAX, backend_names)

    # Store in context for subcommands
    ctx.ensure_object(dict)
    ctx.obj["logger"] = logger
    ctx.obj["log_file"] = get_log_file()
    ctx.obj["gbs_config"] = gbs_config
    ctx.obj["allow_progress_bars"] = not verbose and not debug and not quiet
    ctx.obj["feedback_hub"] = hub
    ctx.obj["_hub_cleanup"] = lambda: hub.__aexit__(None, None, None)

    logger.debug(
        f"CLI invoked with verbose={verbose}, debug={debug}, quiet={quiet}"
    )
    logger.debug(f"Loaded {len(gbs_config.tools)} tools")


# Import and register command groups
from .repo import repo
from .project import project
from .partition import partition
from .suite import suite
from .config import config
from .convert import convert
from .openxc7 import openxc7
from .vivado import vivado
from .remote import remote

cli.add_command(repo)
cli.add_command(project)
cli.add_command(partition)
cli.add_command(suite)
cli.add_command(config)
cli.add_command(convert)
cli.add_command(openxc7)
cli.add_command(vivado)
cli.add_command(remote)


# Add result callback to cleanup hub
@cli.result_callback()
@click.pass_context
async def cleanup_hub(ctx, result, **kwargs):
    """Clean up FeedbackHub after command completes"""
    if "_hub_cleanup" in ctx.obj:
        await ctx.obj["_hub_cleanup"]()
        set_global_hub(None)


# Signals asking gbs to stop, other than the interrupt. Some do not exist
# on every platform.
TERMINATION_SIGNALS = ("SIGTERM", "SIGHUP")


def forward_termination_signals():
    """Make termination signals behave like an interrupt

    The asyncio runner turns an interrupt into a cancellation of the
    command, which unwinds the build and terminates the tool processes
    it started. Other termination signals would kill gbs on the spot and
    leave the tools running, so they are raised again as an interrupt.
    """
    import signal

    def handler(signum, frame):
        signal.raise_signal(signal.SIGINT)

    for name in TERMINATION_SIGNALS:
        signum = getattr(signal, name, None)
        if signum is None:
            continue
        signal.signal(signum, handler)


def main():
    """Entry point for the gbs command"""
    forward_termination_signals()
    cli(_anyio_backend="asyncio")
