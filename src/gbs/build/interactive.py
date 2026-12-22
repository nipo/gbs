"""Base interactive session for shell-like interpreters

Provides a common base class for managing persistent subprocess sessions
that maintain state between commands (TCL interpreters, shells, etc.).
"""

from __future__ import annotations
import asyncio
import os
import signal
from abc import ABC, abstractmethod
from collections import deque
from typing import AsyncIterator, Generic, TypeVar
from pathlib import Path

from .. import logging
from .task import Task, BuildError, ToolFailure
from ..ui.messages import MessageSeverity, ToolMessage
from .platform import PtyProvider, ProcessControl, wrap_bat_argv
from .subprocess import OUTPUT_TAIL_LINES
from .process_tree import terminate_process_tree

__all__ = ["Session", "CommandTask"]

# Sentinel object for end-of-command marker
_eoc_marker = object()

# Sentinel object for end of the interpreter's output
_eof_marker = object()

# Type variable for command type
CommandT = TypeVar('CommandT')


class Session(ABC, Generic[CommandT]):
    """Base interactive session with command serialization

    Manages a persistent subprocess that maintains state between commands.
    Subclasses must implement command serialization for their specific
    command format.

    Type parameter CommandT represents the command type (e.g., tcl.Command
    or list[str] for shell commands).
    """

    prompt: str = "% "
    """Prompt string matched against stdout to detect command completion"""

    close_timeout: float = 5.0
    """Seconds given to the interpreter to exit on its own when closing"""

    def __init__(
        self,
        argv: list[str],
        cwd: Path = Path("."),
        env: dict[str, str] | None = None,
        use_pty: bool = False,
    ):
        """Initialize interactive session

        Args:
            argv: Command and arguments to execute
            cwd: Working directory for the subprocess
            env: Additional environment variables to inject (merged with current environment)
            use_pty: Use pseudo-tty instead of pipes for stdin/stdout. Some tools
                     (like Vivado) require a tty for proper interactive behavior.
        """
        self.argv = argv
        self.cwd = cwd
        self.env = env
        self.use_pty = use_pty
        self._process = None
        self._queue = asyncio.Queue()
        self._logger = logging.get_logger(self.__class__.__name__)
        self._lock = asyncio.Lock()
        self._output_tail: deque[str] = deque(maxlen=OUTPUT_TAIL_LINES)

        # PTY-specific state (Unix)
        self._pty_master_fd: int | None = None
        self._pty_master_file = None
        self._pty_transport = None
        # ConPTY-specific state (Windows)
        self._conpty_session = None

        # Abstracted I/O (set in _launch)
        self._stdout_stream = None
        self._stdin_writer = None

    @property
    def returncode(self):
        if self._process:
            return self._process.returncode
        return None

    @abstractmethod
    def _cmd_serialize(self, cmd: CommandT) -> str:
        """Serialize command to string for sending to interpreter

        Args:
            cmd: Command to serialize

        Returns:
            String representation to send to interpreter
        """
        ...

    @abstractmethod
    def _exit_command(self) -> CommandT:
        """Return the command to exit the interpreter

        Returns:
            Exit command in the appropriate format
        """
        ...

    async def stdout_transform(self, lines: AsyncIterator[str]) -> AsyncIterator[ToolMessage]:
        """Transform stdout lines into ToolMessage objects

        Override for custom message processing.

        Args:
            lines: Async iterator of stdout lines

        Yields:
            ToolMessage objects
        """
        async for line in lines:
            yield ToolMessage(severity=MessageSeverity.INFO, message=line)

    async def stderr_transform(self, lines: AsyncIterator[str]) -> AsyncIterator[ToolMessage]:
        """Transform stderr lines into ToolMessage objects

        Override for custom message processing.

        Args:
            lines: Async iterator of stderr lines

        Yields:
            ToolMessage objects
        """
        async for line in lines:
            yield ToolMessage(severity=MessageSeverity.ERROR, message=line)

    async def _stream_liner(self, stream, stream_tag: str) -> AsyncIterator[str]:
        """Read stream and yield lines, detecting prompt for command completion

        Lines, and an un-terminated chunk left at end of stream, are
        recorded in the output tail with their stream tag so a startup
        failure can report what the tool printed.
        """
        buffer = ""
        while True:
            try:
                chunk = await stream.read(1024)
            except (OSError, IOError):
                # PTY raises EIO when the slave side closes (process exited)
                chunk = b""
            if not chunk:
                if buffer:
                    self._output_tail.append(f"{stream_tag}: {buffer}")
                break

            buffer += chunk.decode('utf-8', errors='replace')

            while True:
                try:
                    line, buffer = buffer.split("\n", 1)
                except ValueError:
                    break
                # Strip trailing \r (carriage return) from PTY output
                # PTYs often use \r\n line endings
                line = line.rstrip('\r')
                self._output_tail.append(f"{stream_tag}: {line}")
                yield line

            if buffer == self.prompt:
                # Marker to say command is over
                await self._queue.put(_eoc_marker)
                buffer = ""

    async def _stream_handler(self, stream, transformer, stream_tag: str):
        """Read stream, transform lines, and put messages to queue"""
        async for msg in transformer(self._stream_liner(stream, stream_tag)):
            await self._queue.put(msg)
        # Prompts come on stdout: only its end tells no command completes
        # any more. A tool may close stderr and carry on.
        if stream is self._stdout_stream:
            await self._queue.put(_eof_marker)

    async def _launch_with_pipes(self, process_env):
        """Launch process with pipe-based I/O"""
        self._process = await asyncio.create_subprocess_exec(
            *wrap_bat_argv(self.argv),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(self.cwd),
            env=process_env,
            **ProcessControl.subprocess_extra_kwargs(),
        )

        self._stdout_stream = self._process.stdout
        self._stdin_writer = self._process.stdin

        self.stdout_task = asyncio.create_task(
            self._stream_handler(self._process.stdout, self.stdout_transform, "out"))
        self.stderr_task = asyncio.create_task(
            self._stream_handler(self._process.stderr, self.stderr_transform, "err"))

    async def _launch_with_pty(self, process_env):
        """Launch process with pseudo-tty for stdin/stdout"""
        # Create pty pair
        master_fd, slave_fd = PtyProvider.openpty()
        self._pty_master_fd = master_fd

        try:
            # Launch process with slave as stdin/stdout, keep stderr as pipe
            self._process = await asyncio.create_subprocess_exec(
                *self.argv,
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(self.cwd),
                env=process_env,
                **ProcessControl.subprocess_extra_kwargs(),
            )
        finally:
            # Close slave fd in parent - child has its own copy
            os.close(slave_fd)

        # Wrap master fd in async stream reader
        loop = asyncio.get_event_loop()
        self._pty_transport, reader, self._pty_master_file = \
            await PtyProvider.connect_reader(loop, master_fd)

        self._stdout_stream = reader

        # Create a simple writer wrapper for the pty master fd
        class PtyWriter:
            def __init__(self, fd):
                self._fd = fd

            def write(self, data: bytes):
                os.write(self._fd, data)

            async def drain(self):
                # PTY writes are synchronous, no drain needed
                pass

        self._stdin_writer = PtyWriter(master_fd)

        # Start stream handlers
        self.stdout_task = asyncio.create_task(
            self._stream_handler(self._stdout_stream, self.stdout_transform, "out"))
        self.stderr_task = asyncio.create_task(
            self._stream_handler(self._process.stderr, self.stderr_transform, "err"))

    async def _launch_with_conpty(self, process_env):
        """Launch process with Windows ConPTY for stdin/stdout.

        Uses pywinpty to create a pseudo-console. The ConPTY session
        manages the process; we create a lightweight wrapper so
        self._process provides .pid and .returncode.
        """
        self._conpty_session = PtyProvider.spawn(
            self.argv,
            cwd=str(self.cwd),
            env=process_env,
        )

        # Create a minimal process-like object for the rest of Session
        conpty = self._conpty_session

        class _ConPtyProcess:
            """Minimal wrapper giving ConPTY a .pid/.returncode/.wait() interface."""
            def __init__(self, session):
                self._session = session
                self.pid = session.pid
            @property
            def returncode(self):
                if self._session._pty.isalive():
                    return None
                try:
                    return self._session._pty.exitstatus()
                except Exception:
                    return -1
            async def wait(self):
                loop = asyncio.get_event_loop()
                while self._session._pty.isalive():
                    await asyncio.sleep(0.1)
                return self.returncode

        self._process = _ConPtyProcess(conpty)

        self._stdout_stream = conpty.setup_async_reader()
        self._stdin_writer = conpty.stdin_writer

        # Start stream handler — ConPTY merges stdout/stderr,
        # so only one handler for stdout; no separate stderr
        self.stdout_task = asyncio.create_task(
            self._stream_handler(self._stdout_stream, self.stdout_transform, "out"))
        self.stderr_task = None

    startup_retry_delay: float = 0.5
    """Delay before launching again after a retryable startup failure"""

    def startup_retryable(self, failure: ToolFailure) -> bool:
        """Whether a failure to reach the initial prompt is worth one retry

        Override for tools failing transiently at startup.
        """
        return False

    async def _launch(self):
        """Launch the interpreter process and wait for its initial prompt

        A startup failure accepted by `startup_retryable()` is retried
        once, after `startup_retry_delay`.
        """
        if not await self._spawn():
            return
        try:
            await self.session_init()
        except ToolFailure as failure:
            if not self.startup_retryable(failure):
                raise
            self._logger.warning(
                f"{Path(self.argv[0]).name} failed to start "
                f"({failure.log_tail[-1] if failure.log_tail else failure}), "
                f"retrying in {self.startup_retry_delay}s")
            for reader in (self.stdout_task, self.stderr_task):
                if reader is not None:
                    reader.cancel()
            async with self._lock:
                try:
                    await terminate_process_tree(self._process)
                finally:
                    self._release_process()
            self._queue = asyncio.Queue()
            self._output_tail.clear()
            await asyncio.sleep(self.startup_retry_delay)
            if await self._spawn():
                await self.session_init()

    async def _spawn(self) -> bool:
        """Start the interpreter process, False if it already runs"""
        async with self._lock:
            if self._process:
                return False
            self._logger.debug(f"Launching interpreter with argv={self.argv} (pty={self.use_pty})")

            await self.prepare()

            self.cwd.mkdir(parents=True, exist_ok=True)

            # Merge additional environment variables with current environment
            process_env = None
            if self.env:
                process_env = os.environ.copy()
                process_env.update(self.env)
                self._logger.debug(f"Injecting environment variables: {list(self.env.keys())}")

            if self.use_pty:
                if not PtyProvider.available:
                    raise RuntimeError(
                        "PTY requested but not available on this platform. "
                        "On Windows, install pywinpty: pip install pywinpty"
                    )
                if PtyProvider.use_conpty:
                    await self._launch_with_conpty(process_env)
                else:
                    await self._launch_with_pty(process_env)
            else:
                await self._launch_with_pipes(process_env)
        return True

    async def session_init(self):
        """Initialize session after process launch

        Waits for initial prompt. Override to send initialization commands.

        Raises:
            ToolFailure: If process exits before producing initial prompt
        """
        while True:
            # Check if process died while waiting for prompt
            if self._process.returncode is not None:
                raise await self._startup_failure()

            try:
                # Use timeout to periodically check process health
                m = await asyncio.wait_for(self._queue.get(), timeout=1.0)
            except asyncio.TimeoutError:
                continue

            if m is _eoc_marker:
                break

    async def _startup_failure(self) -> ToolFailure:
        """Describe the process exiting before its initial prompt"""
        return await self._exit_failure("before initialization completed")

    async def _command_failure(self, cmd: CommandT) -> ToolFailure:
        """Describe the process exiting before a command completed"""
        lines = self._cmd_serialize(cmd).splitlines() or [""]
        text = lines[0]
        if len(lines) > 1 or len(text) > 100:
            text = f"{text[:100]}..."
        return await self._exit_failure(f"while running `{text}`")

    async def _exit_failure(self, when: str) -> ToolFailure:
        """Describe the process exiting on its own

        Output still in flight when the process exited is collected
        first, a bounded wait guarding against a descendant holding
        the streams open.
        """
        readers = [t for t in (self.stdout_task, self.stderr_task) if t is not None]
        if readers:
            await asyncio.wait(readers, timeout=2.0)
        # The end of its output may come before its exit status
        try:
            await asyncio.wait_for(self._process.wait(), timeout=2.0)
        except asyncio.TimeoutError:
            pass

        returncode = self._process.returncode
        if returncode is None:
            what = "Process closed its output"
        elif returncode < 0:
            try:
                what = f"Process killed by {signal.Signals(-returncode).name}"
            except ValueError:
                what = f"Process killed by signal {-returncode}"
        else:
            what = f"Process exited with code {returncode}"

        return ToolFailure(
            message=f"{what} {when}",
            tool=Path(self.argv[0]).name,
            argv=self.argv,
            returncode=returncode,
            cwd=self.cwd,
            env_extra=self.env,
            log_tail=list(self._output_tail),
        )

    async def session_close(self):
        """Send commands to exit the interpreter"""
        try:
            await self.execute(self._exit_command())
        except ToolFailure:
            # Exiting is what the command is for
            pass

    async def _cmd_send(self, cmd: CommandT) -> None:
        """Send command to interpreter

        This method should be called with lock held.
        """
        cmd_str = self._cmd_serialize(cmd)
        self._logger.debug(f"send {cmd_str}")

        self._stdin_writer.write(f"{cmd_str}\n".encode('utf-8'))
        await self._stdin_writer.drain()

    async def prepare(self):
        """Pre-launch preparation hook

        Override to perform setup before process launch.
        """
        pass

    async def interact(self, cmd: CommandT) -> AsyncIterator[ToolMessage]:
        """Send command and yield messages as they arrive

        Args:
            cmd: Command to execute

        Yields:
            ToolMessage objects from stdout/stderr processing

        Raises:
            ToolFailure: If the process exits before completing the command
        """
        await self._launch()
        async with self._lock:
            # Once its output ended, the PTY is closed and its descriptor
            # number may already name another file: do not write to it.
            if self.stdout_task.done():
                raise await self._command_failure(cmd)
            try:
                await self._cmd_send(cmd)
            except OSError as e:
                raise await self._command_failure(cmd) from e
            while True:
                try:
                    msg = await asyncio.wait_for(self._queue.get(), timeout=1.0)
                except asyncio.TimeoutError:
                    # A descendant holding the PTY open hides the end of
                    # the output
                    if self._process.returncode is not None:
                        raise await self._command_failure(cmd)
                    continue
                if msg is _eoc_marker:
                    break
                if msg is _eof_marker:
                    raise await self._command_failure(cmd)
                yield msg

    async def execute(self, cmd: CommandT) -> None:
        """Execute command and wait for completion

        Args:
            cmd: Command to execute
        """
        async for msg in self.interact(cmd):
            pass

    def _kill_process_tree(self, force: bool = False):
        """Kill the process and its entire process tree.

        Operates on the process group/tree since we launched
        with process isolation.

        Args:
            force: If True, use forceful kill immediately
        """
        if self._process is None or self._process.returncode is not None:
            return

        ProcessControl.kill_process_tree(self._process.pid, force=force)

    async def close(self):
        """Shutdown interpreter cleanly.

        Sends exit command and waits briefly for the interpreter to
        leave. The process tree is then terminated, whether the
        interpreter left or not, so no descendant outlives the session.

        An interpreter still busy with a command does not read the exit
        command until that command completes, so the graceful phase is
        bounded rather than waiting for it.
        """
        if self._process is None:
            return

        async def graceful_exit():
            try:
                await self.session_close()
            except Exception:
                pass
            await self._process.wait()

        try:
            await asyncio.wait_for(graceful_exit(), timeout=self.close_timeout)
        except TimeoutError:
            self._logger.debug("Session did not exit gracefully, killing process tree")

        async with self._lock:
            try:
                await terminate_process_tree(self._process)
            finally:
                self._release_process()

    def _release_process(self):
        """Forget the process and close its I/O, with the lock held"""
        self._process = None

        # Clean up PTY resources (Unix)
        if self._pty_transport:
            self._pty_transport.close()
            self._pty_transport = None
        # Note: closing transport closes the underlying file,
        # which closes the fd, so we don't close _pty_master_fd separately
        self._pty_master_file = None
        self._pty_master_fd = None

        # Clean up ConPTY resources (Windows)
        if self._conpty_session:
            self._conpty_session.close()
            self._conpty_session = None

    def __del__(self):
        """Safety net: kill process tree on garbage collection."""
        self._kill_process_tree(force=True)


class CommandTask(Task, Generic[CommandT]):
    """Base task class for interactive session commands

    Provides common infrastructure for tasks that execute commands
    in an interactive session.
    """

    def __init__(
            self,
            dispatcher: "Dispatcher",
            name: str,
            session: Session[CommandT],
            inputs: list,
            outputs: list,
            description: str = "",
    ):
        super().__init__(
            dispatcher=dispatcher,
            name=name,
            inputs=inputs,
            outputs=outputs,
            description=description
        )
        self.session = session

    async def prepare(self):
        """Pre-command preparation hook

        Override to perform setup before command execution.
        """
        pass

    async def work(self):
        """Execute command and process messages"""
        had_error = False

        await self.prepare()

        cmd = self.command_get()
        async for msg in self.session.interact(cmd):
            # Check for errors (skip non-ToolMessage objects like progress indicators)
            if hasattr(msg, 'severity'):
                had_error |= (msg.severity == MessageSeverity.ERROR)
            await self.message_handle(msg)
        if had_error:
            raise BuildError("Command generated error messages")

    async def message_handle(self, msg: ToolMessage) -> None:
        """Handle a message from the session

        Override to customize message handling.
        """
        await self.add_message_obj(msg)

    def command_get(self) -> CommandT:
        """Return the command to execute

        Override to provide the command for this task.
        """
        return None
