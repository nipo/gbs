"""AsyncIO-Native Task System for GBS"""

from __future__ import annotations
from pathlib import Path
from typing import Any
from ..logging import get_log_file
from ..ui import get_global_hub
from ..ui.reporter import UIReporter
from ..ui.messages import MessageSeverity, ToolMessage
from .task import VirtualResource, Resource, Stamp
from .lock import FileLock, LockSet
import asyncio

class BuildContext(UIReporter):
    """Shared build context passed to all tasks and resources

    Contains:
    - Semaphore for parallel execution control
    - Project configuration
    - Build settings
    - Resource registry
    - All steps
    """

    def __init__(
        self,
        max_parallel: int = 4,
        project: Optional[Any] = None,
        gbs_config: Optional[Any] = None,
        semaphore: Optional[asyncio.Semaphore] = None,
        base_output_path: Optional[Path] = None,
        parent_reporter: Optional['UIReporter'] = None,
        resource_registry: Optional[Any] = None,
        shared_cache_root: Optional[Path] = None,
    ):
        """Initialize build context

        Args:
            max_parallel: Maximum number of tasks to run in parallel (ignored if semaphore provided)
            project: Optional Project instance
            gbs_config: Optional GBSConfig instance for tool lookup
            semaphore: Optional shared semaphore for parallel execution control
                      (if provided, max_parallel is ignored)
            base_output_path: Optional base path for build outputs (defaults to "gbs-build")
                             Suite builds use this to scope projects to separate directories
            parent_reporter: Optional parent UIReporter (typically a BuildPlan)
            resource_registry: Optional shared ResourceRegistry for cross-output-group
                             dependency tracking. When provided, Resources are singletons
                             across all BuildContexts sharing the same registry.
            shared_cache_root: Optional root directory for content-addressed intermediate
                             artifacts shared across BuildContexts that hold the same
                             resource_registry. Typically points at gbs-build/suite/cache/
                             when running under SuiteExecutor.
        """
        # Initialize UIReporter with parent (typically BuildPlan)
        UIReporter.__init__(self,
            reporter_name="BuildContext",
            parent_reporter=parent_reporter
        )

        self._max_parallel = max_parallel
        self._semaphore: Optional[asyncio.Semaphore] = semaphore  # Use provided semaphore or None
        self._resource_registry = resource_registry
        self._resources: dict[Path, 'Resource'] = {}
        self._virtual_resources: dict[str, 'VirtualResource'] = {}
        self.project = project
        self.gbs_config = gbs_config
        # Plan and resolved source file set of the realization driving
        # this context. Both are assigned by the realization; dispatchers
        # that report on the build as a whole (rather than transform
        # files) read them.
        self.plan = None
        self.source_fileset = None
        # HDL a plugin generates for a partition, by partition name, see
        # generated_sources_register()
        self.generated_sources: dict[str, list] = {}
        # Entity of the cell of a DFX partition, by description file, see
        # dfx_cell_register()
        self.dfx_cells: dict[Path, str] = {}
        self.steps = set()
        self.running = set()
        self.__messages: list[ToolMessage] = []

        # Base output path (for suite scoping)
        self._base_output_path = base_output_path or Path("gbs-build")

        # Root for content-addressed artifacts shared via resource_registry.
        # When a registry spans multiple projects (suite build), the cache root
        # is suite-scoped and external to per-project base_output_path. For
        # single-project use, default to a cache directory inside the project's
        # build tree so the same code path serves both scenarios.
        self._shared_cache_root = shared_cache_root or (self._base_output_path / "cache")

        # Output group context (set when building a specific output group)
        self._topcell: Optional[str] = None
        self._topcell_library: Optional[str] = None
        self._output_group: Optional[Any] = None  # OutputGroup instance
        self.output_path = self._base_output_path / "undefined_yet"

        # Progress tracking
        self._progress_condition: Optional[asyncio.Condition] = None
        self._progress_version = 0

        # Pending work queue (merged from BuildFileSet)
        self._pending: dict[Path, 'Resource'] = {}  # path -> Resource (pending work)
        self._pending_modification_serial = 0
        self._pending_dependents: dict[Path, set['Resource']] = {}  # path -> dependents
        self._pending_source_deps: dict[Path, set['Resource']] = {}  # path -> source dependencies (partition deps)

        # Build result flag
        self.build_failed = False
        # Plain-text rendering of the last failure summary, kept so a
        # caller that is not a terminal — a suite run feeding JUnit
        # XML, say — can report what failed instead of just that
        # something did, plus a one-line form of it for wherever only
        # one line fits.
        self.failure_report: list[str] = []
        self.failure_headline: str = ""

        # Progress tracking for UI
        self._total_steps = 0
        self._completed_steps = 0
        # Note: self._reporter_progress_id from UIReporter is used instead of _progress_task_id

        # Dispatcher registry (per-build state)
        self._dispatchers: list['Dispatcher'] = []

    def messages_get(
        self,
        severity: Optional[MessageSeverity] = None,
        min_severity: Optional[MessageSeverity] = None,
    ) -> list[ToolMessage]:
        """Get messages collected by this step

        Args:
            severity: If provided, only return messages with this exact severity
            min_severity: If provided, only return messages at or above this severity

        Returns:
            List of ToolMessage objects matching the filter criteria
        """
        if severity is not None:
            return [msg for msg in self.__messages if msg.severity == severity]
        elif min_severity is not None:
            # Define severity ordering
            severity_order = [
                MessageSeverity.DEBUG,
                MessageSeverity.NOTICE,
                MessageSeverity.INFO,
                MessageSeverity.WARNING,
                MessageSeverity.ERROR,
                MessageSeverity.FATAL,
            ]
            min_index = severity_order.index(min_severity)
            return [
                msg for msg in self.__messages
                if severity_order.index(msg.severity) >= min_index
            ]
        return self.__messages.copy()

    def message_add(self, message: ToolMessage):
        """Add a message to the build context

        Messages are stored locally for later retrieval.
        Note: Messages are emitted to FeedbackHub by the Task via UIReporter,
        not here, to avoid duplication.
        """
        self.__messages.append(message)

    @property
    def semaphore(self) -> asyncio.Semaphore:
        """Get semaphore, creating it lazily if needed"""
        if self._semaphore is None:
            self._semaphore = asyncio.Semaphore(self._max_parallel)
        return self._semaphore

    @property
    def base_output_path(self) -> Path:
        """Directory under which every output group of the build writes."""
        return self._base_output_path

    @property
    def shared_cache_root(self) -> Path:
        """Root for content-addressed artifacts shared via the resource registry."""
        return self._shared_cache_root

    def get_resource(
        self,
        path: Path,
        file_type: str | None = None,
        library: str | None = None,
        file_type_version: str | None = None,
        typology: 'ResourceTypology | None' = None,
        generated_by: str | None = None,
        metadata: dict[str, str] | None = None,
        legacy_file_type: str | list[str] | None = None,
        directory: bool | None = None,
    ) -> 'Resource':
        """Get or create a Resource for a file or directory path (singleton)

        Args:
            path: File path
            file_type: Type of file (e.g., 'vhdl', 'verilog')
            library: Library name for HDL files
            file_type_version: File type version
            typology: Resource typology (SOURCE, INTERMEDIATE, OUTPUT), defaults to INTERMEDIATE
            generated_by: Backend name that generated this file
            metadata: Additional backend-specific metadata
            legacy_file_type: One or more legacy type names that
                should also resolve to this resource. Recorded on the
                resource so an output goal written with the old name
                still finds this producer (with a rename warning
                emitted by OutputCopyDispatcher).
            directory: Whether the path is a directory tree read or
                written as a whole (see Resource). Defaults to False
                on creation.

        Returns:
            Resource instance (same instance for same path)
        """
        from .task import ResourceTypology
        from .type_aliases import sibling_aliases

        path = path.resolve()  # Normalize path

        if isinstance(legacy_file_type, str):
            legacy_aliases: set[str] = {legacy_file_type}
        elif legacy_file_type is not None:
            legacy_aliases = set(legacy_file_type)
        else:
            legacy_aliases = set()

        # Any resource whose file_type is a known terminal type
        # automatically inherits the sibling names too — so dispatchers
        # creating a `vivado-bitstream` resource in the old code path
        # keep working while output goals written as `bitstream` (or
        # any other alias) still match them.
        if file_type is not None:
            legacy_aliases |= sibling_aliases(file_type)

        # Check shared registry first (cross-output-group sharing)
        if self._resource_registry is not None:
            existing = self._resource_registry.get(path)
            if existing is not None:
                # Resource exists in shared registry — update metadata and
                # ensure it's also in our local dict
                r = existing
                if file_type is not None:
                    r.file_type = file_type
                if library is not None:
                    r.library = library
                if file_type_version is not None:
                    r.file_type_version = file_type_version
                if typology is not None:
                    r.typology = typology
                if generated_by is not None:
                    r.generated_by = generated_by
                if metadata:
                    r.metadata.update(metadata)
                if legacy_aliases:
                    r.file_type_aliases |= legacy_aliases
                if directory is not None:
                    r.directory = directory
                self._resources[path] = r
                return r

        if path not in self._resources:
            # Use provided typology or default to INTERMEDIATE
            if typology is None:
                typology = ResourceTypology.INTERMEDIATE

            r = Resource(
                self, path,
                file_type=file_type,
                library=library,
                file_type_version=file_type_version,
                typology=typology,
                generated_by=generated_by,
                file_type_aliases=legacy_aliases,
                directory=bool(directory),
            )
            if metadata:
                r.metadata.update(metadata)
            self._resources[path] = r

            # Register in shared registry
            if self._resource_registry is not None:
                self._resource_registry.register(path, r)
        else:
            # Update existing resource if new metadata provided
            r = self._resources[path]
            if file_type is not None:
                r.file_type = file_type
            if library is not None:
                r.library = library
            if file_type_version is not None:
                r.file_type_version = file_type_version
            if typology is not None:
                r.typology = typology
            if generated_by is not None:
                r.generated_by = generated_by
            if metadata:
                r.metadata.update(metadata)
            if legacy_aliases:
                r.file_type_aliases |= legacy_aliases
            if directory is not None:
                r.directory = directory

        return self._resources[path]

    def get_stamp(self, name) -> Stamp:
        from .task import ResourceTypology

        path = self.output_path / name
        path = path.resolve()
        try:
            return self._resources[path]
        except KeyError:
            pass

        r = Stamp(self, path)

        self._resources[path] = r

        return r

    def get_virtual_resource(self, name: str) -> 'VirtualResource':
        """Get or create a VirtualResource (singleton)

        Args:
            name: Unique name for virtual resource

        Returns:
            VirtualResource instance (same instance for same name)
        """
        if name not in self._virtual_resources:
            self._virtual_resources[name] = VirtualResource(self, name)
        return self._virtual_resources[name]

    def step_register(self, step: "BuildStep") -> None:
        self.steps.add(step)

    def set_output_group_context(self, topcell: str, topcell_library: Optional[str] = None, output_group: Optional[Any] = None):
        """Set the current output group build context

        Args:
            topcell: Top-level entity/module name for this output group
            topcell_library: Library containing topcell (defaults to 'work')
            output_group: The OutputGroup being built (for output path resolution)
        """
        self._topcell = topcell
        self._topcell_library = topcell_library or (self.project.root_library_name if self.project else "work")
        self._output_group = output_group
        self.output_path = self._base_output_path / output_group.name

    def get_topcell(self) -> Optional[str]:
        """Get the current output group topcell name

        Returns:
            Topcell name or None if not set
        """
        return self._topcell

    def get_topcell_library(self) -> Optional[str]:
        """Get the library name containing the topcell

        Returns:
            Topcell library name or None if not set
        """
        return self._topcell_library

    def get_output_group(self) -> Optional[Any]:
        """Get the current output group being built

        Returns:
            OutputGroup instance or None if not set
        """
        return self._output_group

    def get_target(self) -> dict[str, Any]:
        """Get the target device configuration for the current output group

        Returns:
            Target device configuration dict (may be empty if no target configured)
        """
        if self._output_group is None:
            return {}
        return self._output_group.target

    def get_tool(self, identifier: str, required: bool = True) -> Optional[dict[str, Any]]:
        """Get tool configuration by identifier

        Args:
            identifier: 'name', 'name:variant', 'name@version', or
                        'name:variant@version'
            required: If True, raise error if tool not found

        Returns:
            Tool config dict, or None if not found and not required

        Raises:
            BuildError: If required=True and tool not found
            ConfigurationError: If the tool is redirected to a remote
                host, whether required or not

        Examples:
            >>> ctx.get_tool("ghdl:llvm")            # variant filter
            >>> ctx.get_tool("gcc")                  # any variant
            >>> ctx.get_tool("yosys@2026-03-24")     # version filter
        """
        from ..config.model import ToolRedirected
        from .task import BuildError, ConfigurationError

        if self.gbs_config is None:
            if required:
                raise BuildError(f"Tool '{identifier}' requested but no GBS config loaded")
            return None

        tool = self.gbs_config.get_tool(identifier)

        if tool is None:
            if required:
                raise BuildError(f"Tool '{identifier}' not found in configuration")
            return None

        try:
            return tool.local().config
        except ToolRedirected as e:
            raise ConfigurationError(str(e)) from e

    @property
    def progress_condition(self) -> asyncio.Condition:
        """Get progress condition, creating it lazily if needed"""
        if self._progress_condition is None:
            self._progress_condition = asyncio.Condition()
        return self._progress_condition

    async def notify_progress_update(self):
        """Notify all watchers that some task's progress changed

        Called by tasks when they update their own progress.
        Wakes all UI coroutines waiting for updates.
        """
        async with self.progress_condition:
            self._progress_version += 1
            self.progress_condition.notify_all()

    async def wait_for_progress_update(self) -> int:
        """Wait for any task to update its progress

        Returns:
            Current version number (increments on each update)
        """
        async with self.progress_condition:
            await self.progress_condition.wait()
            return self._progress_version

    def get_progress_version(self) -> int:
        """Get current progress version (non-blocking)"""
        return self._progress_version

    def _on_step_start(self, step: 'BuildStep'):
        """Called by BuildStep when a step starts executing

        Args:
            step: The BuildStep that is starting
        """
        # Only report progress for steps that should emit UI progress
        if not step._EMIT_UI_PROGRESS:
            return

        if self._reporter_progress_id:
            self.update_progress(
                completed=self._completed_steps,
                message=step.name
            )

    def _on_step_complete(self, step: 'BuildStep'):
        """Called by BuildStep when a step completes

        Args:
            step: The BuildStep that completed
        """
        # Only count progress for steps that should emit UI progress
        if not step._EMIT_UI_PROGRESS:
            return

        self._completed_steps += 1

        # Update progress via UIReporter
        if self._reporter_progress_id:
            self.update_progress(completed=self._completed_steps)

    async def _launch(self) -> None:
        self.debug("Launch")

        # Initialize progress tracking - count only steps that emit UI progress (Tasks)
        self._total_steps = sum(1 for s in self.steps if s._EMIT_UI_PROGRESS)
        self._completed_steps = 0

        # Start progress tracking via UIReporter
        self.start_progress(
            description=f"Building {self._output_group.name if self._output_group else 'project'}",
            total=self._total_steps,
            transient=True
        )

        for s in self.steps:
            self.running.add(s.launch())

    async def progress_bar(self):
        """Wait for all tasks to complete and mark progress done"""
        pending = self.running

        # Wait for all tasks to complete (progress updates happen in _on_step_complete)
        while pending:
            done, pending = await asyncio.wait(pending, return_when = asyncio.FIRST_COMPLETED)

        # Mark progress as complete via UIReporter
        self.end_progress(success=not self.build_failed)

    async def _cleanup(self) -> None:
        self.debug("Cleanup")

        # Collect failed steps from BuildStep futures
        # (not from running tasks, since we catch exceptions in execute())
        failed_steps = []
        for step in self.steps:
            if step.done():
                try:
                    exc = step.exception()  # Retrieve to suppress asyncio warning
                    if exc is not None:
                        failed_steps.append((step, exc))
                except Exception:
                    pass  # Ignore errors when retrieving

        # Cancel any tasks that are still running
        for p in self.running:
            if not p.done():
                p.cancel()

        # Close all dispatcher sessions (kills process groups)
        for dispatcher in self._dispatchers:
            try:
                await dispatcher.close()
            except Exception as e:
                self.debug(f"Error closing dispatcher {dispatcher.name}: {e}")

        self.build_failed = bool(failed_steps)

        if failed_steps:
            # Emit the failure summary through the hub. Rich composes
            # SummaryLine messages above its live progress area
            # cleanly; SimpleBackend and FileBackend write plain
            # lines; any future GUI backend gets structured messages.
            self._print_failure_summary(failed_steps)

        self.end_progress(success=not self.build_failed)

        if failed_steps:
            # Wait for the hub's processor to drain every message we
            # just enqueued. Necessary because the CLI raises
            # SystemExit on BuildError, which bypasses Click's async
            # result_callback (the normal hub shutdown path) — without
            # this drain the summary lines would sit in the queue
            # unrendered.
            from ..ui.hub import get_global_hub
            hub = get_global_hub()
            if hub is not None:
                await hub.flush()

    def _summary_emitter(self, sink: list[str]):
        """Build the emit() used by the failure summary.

        Lines go to the feedback hub as before and are appended to
        `sink` as plain text, so the terminal rendering and whatever a
        non-interactive caller reports cannot drift apart.
        """
        from ..ui.hub import get_global_hub

        hub = get_global_hub()

        def emit(text: str = "", **kwargs) -> None:
            sink.append(text)
            if hub is not None:
                hub.summary(text, **kwargs)

        return emit

    def _print_failure_detail(self, exc: Exception, emit, indent: str = "    ") -> None:
        """Emit a structured failure diagnostic through the feedback hub.

        ToolFailure expands into command/cwd/exit code/output tail.
        MissingToolError prints with a configuration hint. Any other
        BuildError shows just its message. Every line goes through
        :meth:`FeedbackHub.summary` so the same rendering shows up
        on every registered backend (Rich composes above the live
        progress area, SimpleBackend and FileBackend get plain text,
        a future GUI backend receives structured SummaryLine objects
        it can lay out).
        """
        from .task import ToolFailure, MissingToolError
        import shlex

        if isinstance(exc, ToolFailure):
            emit(f"{indent}Tool '{exc.tool}' failed", fg="red")
            if exc.message and exc.message != f"{exc.tool} failed":
                for i, line in enumerate(exc.message.splitlines() or [""]):
                    prefix = f"{indent}  " if i == 0 else f"{indent}    "
                    emit(f"{prefix}{line}")
            cmd = " ".join(shlex.quote(str(a)) for a in exc.argv)
            emit(f"{indent}  Command: {cmd}")
            if exc.cwd is not None:
                emit(f"{indent}  In: {exc.cwd}")
            if exc.returncode is not None:
                emit(f"{indent}  Exit code: {exc.returncode}")
            if exc.env_extra:
                emit(f"{indent}  Env: {', '.join(f'{k}={v}' for k, v in exc.env_extra.items())}")
            if exc.log_tail:
                emit(f"{indent}  Last output lines:", fg="yellow")
                for line in exc.log_tail:
                    emit(f"{indent}    {line}")
            if exc.log_path is not None:
                emit(f"{indent}  Full output: {exc.log_path}", fg="blue")
            return

        if isinstance(exc, MissingToolError):
            emit(f"{indent}Reason: {exc}", fg="red")
            emit(f"{indent}Hint: Check tool configuration", fg="yellow")
            return

        # A failure relayed from another build carries that build's
        # summary, which already states the reason
        from .task import BuildError
        if isinstance(exc, BuildError) and exc.report:
            for line in exc.report:
                emit(f"{indent}{line}" if line else "")
            return

        exc_msg = str(exc)
        if exc_msg:
            emit(f"{indent}Reason: {exc_msg}", fg="red")

    @staticmethod
    def _failure_headline(tasks_with_messages, task_to_exc, root_causes) -> str:
        """Name the failure in one line.

        A CI web view lists that line and nothing else until the
        reader expands the entry, so it has to carry the task that
        failed and what it said — "make dsp_pid: mismatching vector
        length" rather than "Build failed".
        """
        from .task import Task

        task = None
        if tasks_with_messages:
            task = next(iter(tasks_with_messages))
        else:
            for step, _ in root_causes:
                if isinstance(step, Task):
                    task = step
                    break

        if task is None:
            return ""

        what = task.description or task.name

        for msg in tasks_with_messages.get(task, []):
            if msg.severity in (MessageSeverity.ERROR, MessageSeverity.FATAL):
                text = (msg.message or "").strip()
                if text:
                    return f"{what}: {text.splitlines()[0]}"

        exc = task_to_exc.get(task)
        reason = str(exc).strip() if exc is not None else ""
        if reason and reason != "Build failed":
            return f"{what}: {reason.splitlines()[0]}"

        return what

    def _print_failure_summary(self, failed_steps: list[tuple['BuildStep', Exception]]):
        """Print structured summary of build failures

        Every line is emitted through :meth:`FeedbackHub.summary` so
        the same rendering reaches Rich, SimpleBackend, FileBackend
        and any future GUI backend uniformly. Rich composes summary
        lines above its live progress area natively — no pause /
        teardown of the progress display is required.

        Args:
            failed_steps: List of (BuildStep, Exception) tuples for failed steps
        """
        from .task import Task, Resource, PrerequisiteFailed, MissingToolError, BuildError, ToolFailure

        self.failure_report = []
        self.failure_headline = ""
        emit = self._summary_emitter(self.failure_report)

        # Warnings were already streamed to the terminal as they were
        # emitted; repeating the accumulated list here would drown the
        # actual failure message under a wall of yellow text every
        # time. Skip the replay and go straight to the failure
        # summary — the user still has the live stream above and the
        # full record in the log file.
        emit("")
        emit("Build Failed!", fg="red", bold=True)
        emit("")

        # Find root cause failures (not dependency failures)
        root_causes = []
        dependency_failures = []
        missing_inputs = []

        for step, exc in failed_steps:
            if isinstance(exc, PrerequisiteFailed):
                dependency_failures.append((step, exc))
                # Check if this is a missing source file
                if isinstance(step, Resource) and not step.path.exists():
                    from .task import ResourceTypology
                    if step.typology == ResourceTypology.SOURCE:
                        missing_inputs.append(step)
            else:
                root_causes.append((step, exc))

        # For each failed step, collect the associated task and its messages
        tasks_with_messages = {}
        task_to_exc: dict[Task, Exception] = {}

        for step, exc in root_causes:
            task = None
            if isinstance(step, Task):
                # The task itself failed
                task = step
            elif isinstance(step, Resource) and isinstance(exc, BuildError):
                # Find the task that should have created this resource
                for dep in step.depends_on:
                    if isinstance(dep, Task):
                        task = dep
                        break

            if task is not None and task not in task_to_exc:
                task_to_exc[task] = exc

            if task and task not in tasks_with_messages:
                # Get ALL warnings and errors from this task (not just errors)
                # Include messages with no origin (backend parsers often don't set it)
                task_messages = [m for m in self.__messages
                               if (m.origin == task or m.origin is None) and
                                  m.severity in (MessageSeverity.WARNING, MessageSeverity.ERROR, MessageSeverity.FATAL)]
                if task_messages:
                    tasks_with_messages[task] = task_messages

        # Also check ALL tasks for ERROR/FATAL messages, even if they didn't fail
        # A task can complete successfully but still have errors (e.g., syntax errors that don't stop the tool)
        for step in self.steps:
            if isinstance(step, Task) and step not in tasks_with_messages:
                # Check if this task has any ERROR or FATAL messages
                task_errors = [m for m in self.__messages
                             if m.origin == step and
                                m.severity in (MessageSeverity.ERROR, MessageSeverity.FATAL)]
                if task_errors:
                    # Get all warnings and errors from this task
                    task_messages = [m for m in self.__messages
                                   if m.origin == step and
                                      m.severity in (MessageSeverity.WARNING, MessageSeverity.ERROR, MessageSeverity.FATAL)]
                    tasks_with_messages[step] = task_messages

        self.failure_headline = self._failure_headline(
            tasks_with_messages, task_to_exc, root_causes)

        # Print root cause failures
        if root_causes or tasks_with_messages:
            emit("Root Cause Failures:", fg="red", bold=True)
            emit("")

            # First show Tasks that have messages
            for task, messages in tasks_with_messages.items():
                emit(f"  ✗ {task.name}", fg="red", bold=True)

                if task.description and task.description != task.name:
                    emit(f"    {task.description}")

                # Show outputs that failed
                failed_outputs = [step for step, exc in root_causes
                                if isinstance(step, Resource) and step in task.expected_by]
                if failed_outputs:
                    emit(f"    Failed outputs: {', '.join(str(o.name) for o in failed_outputs[:3])}" +
                         (f" (+{len(failed_outputs)-3} more)" if len(failed_outputs) > 3 else ""))

                # Render structured failure detail (command, exit code, tail
                # for ToolFailure; reason text for plain BuildError).
                if task in task_to_exc:
                    self._print_failure_detail(task_to_exc[task], emit)

                # Show all warnings and errors from this task
                emit(f"    Messages:", fg="yellow")
                for msg in messages[:10]:  # Limit to 10 messages
                    for line in str(msg).split('\n'):
                        emit(f"      {line}")
                if len(messages) > 10:
                    emit(f"      ... and {len(messages) - 10} more messages")
                emit("")

            # Show other root cause failures that aren't covered above
            shown_resources = set()
            for task in tasks_with_messages:
                shown_resources.update(step for step, _ in root_causes
                                     if isinstance(step, Resource) and step in task.expected_by)

            # Track which steps have already been shown
            shown_steps = set(tasks_with_messages.keys()) | shown_resources

            for step, exc in root_causes:
                if step in shown_steps:
                    continue

                if isinstance(step, Task):
                    emit(f"  ✗ {step.name}", fg="red", bold=True)

                    if step.description and step.description != step.name:
                        emit(f"    {step.description}")

                    self._print_failure_detail(exc, emit)

                    # Show warnings and errors from this task
                    task_messages = [m for m in self.__messages
                                   if m.origin == step and m.severity in (MessageSeverity.WARNING, MessageSeverity.ERROR, MessageSeverity.FATAL)]
                    if task_messages:
                        emit(f"    Messages:", fg="yellow")
                        for msg in task_messages[:10]:
                            for line in str(msg).split('\n'):
                                emit(f"      {line}")
                        if len(task_messages) > 10:
                            emit(f"      ... and {len(task_messages) - 10} more messages")
                    emit("")

        # Show log file location
        log_file = get_log_file()
        if log_file:
            emit(f"Full build log: {log_file}", fg="blue")

    # ========================================================================
    # Pending Work Queue Methods (merged from BuildFileSet)
    # ========================================================================

    @property
    def pending_modification_serial(self) -> int:
        """Current modification serial number for pending work queue

        Increments each time the pending queue is modified. Used to detect convergence.
        """
        return self._pending_modification_serial

    def add_pending(
        self,
        resource: 'Resource',
        source_dependencies: Optional[set['Resource']] = None,
        before: Optional['Resource'] = None,
    ) -> None:
        """Add a Resource to the pending work queue

        Args:
            resource: The Resource to add to pending queue
            source_dependencies: Optional set of Resources this depends on (partition dependencies)
            before: Pending resource to insert the new one before, rather
                than at the end. The queue keeps the order sources are
                analysed in: a generator turning a source into others
                inserts them at its place.

        Note:
            - Increments modification serial
            - Updates dependency tracking
            - If resource already exists in queue, replaces it
        """
        path = resource.path.resolve()

        # Remove old resource if exists (to update dependencies properly)
        if path in self._pending:
            self.remove_pending(path)

        # Add new resource
        self._pending[path] = resource
        if before is not None and before.path.resolve() in self._pending:
            anchor = before.path.resolve()
            items = list(self._pending.items())
            items.insert([p for p, _ in items].index(anchor), items.pop())
            self._pending = dict(items)
        self._pending_modification_serial += 1

        # Update dependency tracking
        if path not in self._pending_dependents:
            self._pending_dependents[path] = set()

        # Store source dependencies if provided
        if source_dependencies:
            self._pending_source_deps[path] = source_dependencies

            # Register this resource as dependent on its source dependencies
            for dep in source_dependencies:
                dep_path = dep.path.resolve()
                if dep_path not in self._pending_dependents:
                    self._pending_dependents[dep_path] = set()
                self._pending_dependents[dep_path].add(resource)

    def remove_pending(self, path: Path) -> set['Resource']:
        """Remove a Resource from the pending work queue

        Args:
            path: Path of resource to remove

        Returns:
            Set of Resources that depended on the removed resource

        Note:
            - Increments modification serial
            - Updates dependency tracking
            - Returns dependents so caller can handle them (usually add as task deps)
        """
        path = path.resolve()

        if path not in self._pending:
            return set()

        resource = self._pending[path]
        del self._pending[path]
        self._pending_modification_serial += 1

        # Get dependents before cleanup
        dependents = self._pending_dependents.get(path, set()).copy()

        # Clean up dependency tracking
        # Remove this resource from its source dependencies' dependent lists
        source_deps = self._pending_source_deps.get(path, set())
        for dep in source_deps:
            dep_path = dep.path.resolve()
            if dep_path in self._pending_dependents:
                self._pending_dependents[dep_path].discard(resource)

        # Remove from dependents dict
        if path in self._pending_dependents:
            del self._pending_dependents[path]

        # Remove from source deps dict
        if path in self._pending_source_deps:
            del self._pending_source_deps[path]

        return dependents

    def filter_pending(self, **criteria) -> list['Resource']:
        """Query pending resources by criteria

        Args:
            **criteria: Key-value pairs to match against Resource attributes
                       Special handling:
                       - library=None matches resources with library=None
                       - file_type can be a string or list of strings
                       - typology can be a ResourceTypology enum value

        Returns:
            List of matching Resources in stable order

        Examples:
            context.filter_pending(file_type='vhdl', library='work')
            context.filter_pending(file_type=['vhdl', 'verilog'])
            context.filter_pending(typology=ResourceTypology.SOURCE)
        """
        results = []

        for resource in self._pending.values():
            match = True
            for key, value in criteria.items():
                attr_value = getattr(resource, key, None)

                # Handle list of acceptable values
                if isinstance(value, (list, tuple, set)):
                    if attr_value not in value:
                        if key == "file_type":
                            aliases = getattr(resource, "file_type_aliases", ()) or ()
                            if any(v in aliases for v in value):
                                continue
                        match = False
                        break
                # Handle exact match
                elif attr_value != value:
                    if key == "file_type":
                        aliases = getattr(resource, "file_type_aliases", ()) or ()
                        if value in aliases:
                            continue
                    match = False
                    break

            if match:
                results.append(resource)

        return results

    def get_pending(self, path: Path) -> Optional['Resource']:
        """Get pending Resource by path

        Args:
            path: Path to look up

        Returns:
            Resource if found in pending queue, None otherwise
        """
        return self._pending.get(path.resolve())

    def pending_count(self) -> int:
        """Get number of resources in pending queue"""
        return len(self._pending)

    def iter_pending(self):
        """Iterate over all pending Resources"""
        return iter(self._pending.values())

    def get_pending_by_library_ordered(self) -> list[tuple[Optional[str], list['Resource']]]:
        """Get pending resources grouped by library in dependency order

        Returns:
            List of (library_name, resources) tuples ordered by library dependencies.
            Libraries are in topological order (dependencies before dependents).
            Resources within each library are in stable order (sorted by path).
        """
        # Build library dependency graph
        lib_deps = self._pending_library_dependency_graph()

        # Topological sort of libraries
        ordered_libs = self._pending_libraries_in_dependency_order()

        # Group resources by library
        result = []
        for lib in ordered_libs:
            lib_resources = self.filter_pending(library=lib)
            if lib_resources:
                # Preserve insertion order from partition definition
                # (files are already in dependency order from the source YAML)
                result.append((lib, lib_resources))

        # Also include resources with no library
        no_lib_resources = self.filter_pending(library=None)
        if no_lib_resources:
            result.append((None, no_lib_resources))

        return result

    def _pending_library_dependency_graph(self) -> dict[str, set[str]]:
        """Build dependency graph between libraries in pending queue

        Returns:
            Dict mapping library_name -> set of libraries it depends on (direct only)

        Note:
            Only includes libraries that are actually in the pending queue.
        """
        graph: dict[str, set[str]] = {}

        for resource in self._pending.values():
            if resource.library is None:
                continue

            if resource.library not in graph:
                graph[resource.library] = set()

            # Add dependencies from source dependencies
            source_deps = self._pending_source_deps.get(resource.path.resolve(), set())
            for dep in source_deps:
                if dep.library and dep.library != resource.library:
                    graph[resource.library].add(dep.library)

        return graph

    def _pending_library_dependency_graph_transitive(self) -> dict[str, set[str]]:
        """Build transitive dependency graph between libraries in pending queue

        Returns:
            Dict mapping library_name -> set of ALL libraries it depends on (directly or transitively)
        """
        # Start with direct dependencies
        graph = self._pending_library_dependency_graph()

        # Compute transitive closure
        changed = True
        while changed:
            changed = False
            for lib in list(graph.keys()):
                # Get current dependencies
                current_deps = graph[lib].copy()

                # Add transitive dependencies
                for dep in current_deps:
                    if dep in graph:
                        for trans_dep in graph[dep]:
                            if trans_dep not in graph[lib] and trans_dep != lib:
                                graph[lib].add(trans_dep)
                                changed = True

        return graph

    def _pending_libraries_in_dependency_order(self) -> list[str]:
        """Get libraries in topological dependency order

        Returns:
            List of library names ordered so dependencies come before dependents

        Raises:
            ValueError: If circular dependency detected
        """
        graph = self._pending_library_dependency_graph()

        if not graph:
            return []

        # Kahn's algorithm for topological sort
        # graph[lib] = libraries that lib depends on
        # We want: dependencies before dependents
        # in_degree = number of dependencies each library has

        # Dependencies on libraries absent from the pending queue are
        # already dealt with and never get released here: they must not
        # count, or a library depending on them is reported as circular.
        in_degree = {lib: len([dep for dep in graph[lib] if dep in graph])
                     for lib in graph}

        # Find all nodes with no dependencies
        queue = [lib for lib in graph if in_degree[lib] == 0]
        result = []

        while queue:
            # Sort for stable ordering
            queue.sort()
            lib = queue.pop(0)
            result.append(lib)

            # For each library that depends on lib, decrease its dependency count
            for dependent_lib in graph:
                if lib in graph[dependent_lib]:
                    in_degree[dependent_lib] -= 1
                    if in_degree[dependent_lib] == 0:
                        queue.append(dependent_lib)

        # Check for cycles
        if len(result) != len(graph):
            remaining = set(graph.keys()) - set(result)
            raise ValueError(f"Circular dependency detected in libraries: {remaining}")

        return result

    def get_pending_dependents(self, path: Path) -> set['Resource']:
        """Get all pending resources that depend on the given path

        Args:
            path: Path to query

        Returns:
            Set of Resources that depend on this path
        """
        return self._pending_dependents.get(path.resolve(), set()).copy()

    def get_pending_unconsumed_sources(self) -> list['Resource']:
        """Source resources no dispatcher took once the queue settled.

        Every source a build enumerates must end up read by a pass of
        the plan. One left pending would silently be missing from the
        artifact.
        """
        from .task import ResourceTypology

        return sorted(
            (r for r in self._pending.values()
             if r.typology == ResourceTypology.SOURCE),
            key=lambda r: str(r.path),
        )

    def get_pending_unsatisfied_outputs(self) -> list['Resource']:
        """Get output goals in pending queue that don't have producers yet.

        An output is unsatisfied if:
        - typology=OUTPUT (it's a desired output goal)
        - The Resource has no task dependencies (no task produces it)

        Returns:
            List of Resources that are outputs without producers
        """
        from .task import ResourceTypology

        unsatisfied = []
        for resource in self._pending.values():
            if resource.typology == ResourceTypology.OUTPUT and not resource.depends_on:
                unsatisfied.append(resource)
        return unsatisfied

    def generated_sources_register(self, partition_name: str, resources: list) -> None:
        """Register the HDL a dispatcher generates for a partition

        A partition whose sources are a description, which a plugin turns
        into HDL, is not built from its sources. Flows that resolve
        partitions apart from the pending queue, such as the reference
        modules of a DFX platform, look up what to build here.

        Args:
            partition_name: "library.partition"
            resources: Generated resources, in analysis order
        """
        self.generated_sources.setdefault(partition_name, []).extend(resources)

    def dfx_cell_register(self, description: Path, entity: str) -> None:
        """Register the entity of the cell of a DFX partition

        A plugin generating the black box of a partition from its
        description tells its entity: the DFX flow finds the cell by it,
        or checks the instance the partition gives.

        Args:
            description: Description file of the partition, as its
                platform names it (`file`)
            entity: Entity of the black box
        """
        self.dfx_cells[Path(description).resolve()] = entity

    def source_resource_get(self, partition_name: str, source_file,
                            types_with_library: set[str]) -> 'Resource':
        """Resource of a source file, left out of the pending queue

        Args:
            partition_name: Partition of the file, "library.partition"
            source_file: SourceFile to get the resource of
            types_with_library: File types that require library
                classification, as for populate_pending()
        """
        from .task import ResourceTypology

        # Map language to file type
        file_type = source_file.file_type
        if source_file.variant:
            file_type = f"{file_type}_{source_file.variant}"

        # Determine if this file should be associated with a library
        # Only types declared by passes as requiring library classification get library assignment
        # This allows constraint/config files (PCF, LPF, CST, etc.) to be excluded automatically
        lib_name = partition_name.split('.', 1)[0]
        use_library = lib_name if file_type in types_with_library else None

        res = self.get_resource(
            source_file.path,
            file_type=file_type,
            library=use_library,
            typology=ResourceTypology.SOURCE,
            generated_by=None,
            directory=source_file.path.is_dir(),
        )

        # Carry compile include directories the repository attached to
        # this source into the resource metadata, where the compiling
        # backend reads them. Resources are singletons by path, so
        # extend rather than overwrite to stay order-stable if the same
        # source is contributed twice.
        if source_file.include_dirs:
            existing = res.metadata.setdefault("include_dirs", [])
            for d in source_file.include_dirs:
                if d not in existing:
                    existing.append(d)

        return res

    def populate_pending(self, build_set, types_with_library: set[str]):
        """Populate pending work queue from resolved build set

        Args:
            build_set: Resolved BuildSet from dependency resolver
            types_with_library: Set of file types that require library classification.
                               Types not in this set will have library=None.

        Returns:
            Number of resources added to pending queue
        """
        # First pass: create all Resources
        partition_to_resources: dict[str, list['Resource']] = {}

        # Iterate over partitions in the resolved build set
        for partition_name in build_set.partitions:
            files = build_set.sources.get(partition_name, [])
            partition_to_resources[partition_name] = []

            for source_file in files:
                partition_to_resources[partition_name].append(
                    self.source_resource_get(partition_name, source_file, types_with_library))

        # Second pass: compute source dependencies based on partition dependencies
        # and add resources to pending queue
        for partition_name, resources in partition_to_resources.items():
            partition_deps = build_set.partition_deps.get(partition_name, set())

            # Collect all dependency resources from dependent partitions
            source_deps = set()
            for dep_partition_name in partition_deps:
                dep_resources = partition_to_resources.get(dep_partition_name, [])
                source_deps.update(dep_resources)

            # Add each resource to pending queue with its source dependencies
            for res in resources:
                self.add_pending(res, source_dependencies=source_deps)

        return len(self._pending)

    # ========================================================================
    # End of Pending Work Queue Methods
    # ========================================================================

    # ========================================================================
    # Dispatcher Management Methods
    # ========================================================================

    def register_dispatcher(self, dispatcher: 'Dispatcher') -> None:
        """Register a dispatcher for this build

        Args:
            dispatcher: Dispatcher to register

        Raises:
            ValueError: If dispatcher with same name already registered
        """
        # Check for duplicate names
        if any(d.name == dispatcher.name for d in self._dispatchers):
            raise ValueError(f"Dispatcher with name '{dispatcher.name}' already registered")

        self._dispatchers.append(dispatcher)
        self.debug(f"Registered dispatcher: {dispatcher.name}")

    def get_dispatcher_count(self) -> int:
        """Get number of registered dispatchers

        Returns:
            Number of dispatchers
        """
        return len(self._dispatchers)

    async def run_dispatcher_iteration(self, max_iterations: int = 100) -> int:
        """Run dispatcher iteration loop until convergence

        Iteratively runs all dispatchers until the pending queue stops changing
        (modification serial stabilizes). Once a round leaves it unchanged,
        dispatchers get process_settled() calls, in order, until one changes
        the queue; iteration goes on if one did.

        Args:
            max_iterations: Maximum iterations before giving up

        Returns:
            Number of iterations performed

        Raises:
            RuntimeError: If max_iterations exceeded without convergence

        Example:
            # Register dispatchers
            ctx.register_dispatcher(VerilogToVHDLDispatcher())
            ctx.register_dispatcher(GHDLDispatcher())

            # Populate pending queue with source files
            ctx.populate_pending(build_set, types_with_library)

            # Run until convergence
            iterations = await ctx.run_dispatcher_iteration()
            print(f"Converged after {iterations} iterations")
        """
        iteration = 0

        self.info(f"Starting dispatcher iteration with {len(self._dispatchers)} dispatchers")

        while iteration < max_iterations:
            iteration += 1
            serial_before = self.pending_modification_serial

            self.debug(f"Iteration {iteration}: serial={serial_before}, pending={self.pending_count()}")

            # Run all dispatchers in registration order
            for dispatcher in self._dispatchers:
                s = self.pending_modification_serial
                self.debug(f"Running dispatcher: {dispatcher.name}")
                await dispatcher.process()
                if s != self.pending_modification_serial:
                    self.debug(f"  Changes happened")

            serial_after = self.pending_modification_serial

            if serial_after == serial_before:
                for dispatcher in self._dispatchers:
                    await dispatcher.process_settled()
                    if self.pending_modification_serial != serial_after:
                        self.debug(f"  {dispatcher.name} acted on the settled queue")
                        break
                serial_after = self.pending_modification_serial

            # Check for convergence
            if serial_after == serial_before:
                self.info(
                    f"Converged after {iteration} iterations "
                    f"(serial={serial_after}, pending={self.pending_count()})"
                )

                # Verify all outputs have producers
                unsatisfied = self.get_pending_unsatisfied_outputs()
                if unsatisfied:
                    unsatisfied_info = [
                        f"  - {res.file_type} at {res.path}" for res in unsatisfied
                    ]
                    raise RuntimeError(
                        f"Build planning failed: {len(unsatisfied)} output(s) have no producer:\n"
                        + "\n".join(unsatisfied_info)
                    )

                return iteration

            self.debug(
                f"Iteration {iteration} complete: "
                f"serial {serial_before} -> {serial_after}, "
                f"pending={self.pending_count()}"
            )

        # Failed to converge
        raise RuntimeError(
            f"Dispatcher iteration did not converge after {max_iterations} iterations. "
            f"This may indicate a dispatcher is continuously modifying the pending queue."
        )

    # ========================================================================
    # End of Dispatcher Management Methods
    # ========================================================================


    def build(self):
        return ContextBuildManager(self)

    def tree_locks(self, cache_exclusive: bool) -> LockSet:
        """Locks guarding this context's part of the build tree.

        The output group directory is locked exclusively, so concurrent
        runs on the same group are serialized. The shared cache root is
        locked shared by builds, which may all use it at once, and
        exclusively by anything deleting from it.
        """
        return LockSet([
            FileLock.beside(self.output_path, exclusive=True, reporter=self),
            FileLock.beside(self.shared_cache_root, exclusive=cache_exclusive, reporter=self),
        ])

    def to_clean(self) -> set(Path):
        from ..build.task import Task, Resource
        ret = set()
        for step in self.steps:
            if isinstance(step, Task):
                for o in step.outputs:
                    if isinstance(o, Resource):
                        ret.add(o.path)
        return ret
    
class ContextBuildManager:
    def __init__(self, context):
        self.context = context
        self.locks = context.tree_locks(cache_exclusive=False)

    async def __aenter__(self):
        await self.locks.acquire()
        await self.context._launch()

    async def __aexit__(self, exc_type, exc, tb):
        try:
            await self.context._cleanup()
        finally:
            self.locks.release()
