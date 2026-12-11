"""Safe execution layer for every external CLI invocation."""

import re
import shutil
import subprocess
import threading
import time
from collections.abc import Mapping, Sequence
from html import unescape
from pathlib import Path
from typing import Protocol

from pydantic import BaseModel, ConfigDict

from harness.errors import (
    AuthRequiredError,
    CommandFailedError,
    CommandTimeoutError,
    ToolNotFoundError,
)

# Interactive credential prompts: stdin is closed, so a tool that prints one loops forever
# (ibcmd repeats the prompt endlessly on EOF). Seeing one aborts the run immediately.
AUTH_PROMPTS = ("Имя пользователя:", "User name:")
# Runaway output guard: a sane CLI run never prints this much; keep memory and logs bounded.
MAX_OUTPUT_CHARS = 8_000_000
_POLL_S = 0.2


class CommandResult(BaseModel):
    """Structured result of a finished command."""

    model_config = ConfigDict(frozen=True)

    argv: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str
    duration_s: float


class CommandRunner(Protocol):
    """Callable signature shared by `run` and test doubles."""

    def __call__(
        self,
        argv: Sequence[str],
        *,
        timeout_s: float,
        cwd: Path | None = None,
        check: bool = True,
        input_text: str | None = None,
    ) -> CommandResult:
        """Run a command and return its result."""
        ...


def run(
    argv: Sequence[str],
    *,
    timeout_s: float,
    cwd: Path | None = None,
    check: bool = True,
    env: Mapping[str, str] | None = None,
    input_text: str | None = None,
) -> CommandResult:
    """Run an external command without a shell.

    Args:
        argv: Program and arguments. The program is resolved via PATH.
        timeout_s: Mandatory timeout in seconds; the process is killed on expiry.
        cwd: Working directory.
        check: Raise on a non-zero return code.
        env: Full replacement environment, or None to inherit.
        input_text: Text fed to stdin (keeps secrets out of argv); stdin is closed when None.

    Returns:
        The captured result.

    Raises:
        ValueError: If `argv` is empty or `timeout_s` is not positive.
        ToolNotFoundError: If the program is not found.
        CommandTimeoutError: If the timeout expires.
        CommandFailedError: If `check` is set and the return code is non-zero.
    """
    if not argv:
        msg = "argv must not be empty"
        raise ValueError(msg)
    if timeout_s <= 0:
        msg = "timeout_s must be positive"
        raise ValueError(msg)
    program = shutil.which(argv[0])
    if program is None:
        msg = f"executable not found on PATH: {argv[0]}"
        raise ToolNotFoundError(msg)
    full = (program, *argv[1:])
    start = time.monotonic()
    try:
        proc = subprocess.Popen(  # noqa: S603 - shell=False, argv list, resolved executable
            full,
            stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=cwd,
            env=dict(env) if env is not None else None,
        )
    except OSError as exc:
        msg = f"cannot execute {argv[0]}: {exc}"
        raise CommandFailedError(msg) from exc
    stdout, stderr, abort = _watch(proc, input_text, timeout_s)
    if abort == "timeout":
        msg = f"command timed out after {timeout_s}s: {' '.join(argv)}"
        raise CommandTimeoutError(msg)
    if abort == "auth":
        msg = f"command stopped at a user/password prompt: {' '.join(argv[:3])}"
        raise AuthRequiredError(msg)
    if abort == "output":
        msg = f"command printed over {MAX_OUTPUT_CHARS} chars and was stopped: {' '.join(argv[:3])}"
        raise CommandFailedError(msg)
    result = CommandResult(
        argv=full,
        returncode=proc.returncode,
        stdout=stdout,
        stderr=stderr,
        duration_s=time.monotonic() - start,
    )
    if check and result.returncode != 0:
        tail = result.stderr.strip()[-500:]
        msg = f"command failed with code {result.returncode}: {' '.join(argv)}\n{tail}"
        raise CommandFailedError(msg)
    return result


def _watch(
    proc: "subprocess.Popen[str]", input_text: str | None, timeout_s: float
) -> tuple[str, str, str]:
    """Collect output while watching for prompts, runaway output and the timeout.

    Returns:
        stdout, stderr and the abort reason ("" when the process finished by itself).
    """
    chunks: dict[str, list[str]] = {"out": [], "err": []}
    sizes = {"out": 0, "err": 0}
    flags: dict[str, bool] = {"auth": False}

    def pump(name: str, stream: object) -> None:
        tail = ""
        for piece in iter(lambda: stream.read(4096), ""):  # type: ignore[attr-defined]
            if sizes[name] < MAX_OUTPUT_CHARS:
                chunks[name].append(piece)
            sizes[name] += len(piece)
            window = tail + piece
            if any(prompt in window for prompt in AUTH_PROMPTS):
                flags["auth"] = True
            tail = window[-64:]

    readers = [
        threading.Thread(target=pump, args=("out", proc.stdout), daemon=True),
        threading.Thread(target=pump, args=("err", proc.stderr), daemon=True),
    ]
    for reader in readers:
        reader.start()
    if input_text is not None and proc.stdin is not None:
        try:
            proc.stdin.write(input_text)
            proc.stdin.close()
        except OSError:
            pass
    deadline = time.monotonic() + timeout_s
    abort = ""
    while proc.poll() is None:
        if flags["auth"]:
            abort = "auth"
        elif sizes["out"] + sizes["err"] > MAX_OUTPUT_CHARS:
            abort = "output"
        elif time.monotonic() > deadline:
            abort = "timeout"
        if abort:
            proc.kill()
            break
        time.sleep(_POLL_S)
    proc.wait()
    for reader in readers:
        reader.join(timeout=5)
    if not abort and flags["auth"] and proc.returncode != 0:
        abort = "auth"
    return "".join(chunks["out"]), "".join(chunks["err"]), abort


_CLIXML_ERROR = re.compile(r'<S S="Error">(.*?)</S>', re.DOTALL)
_PS_NOISE = re.compile(
    r"^(At line:|\+ |строка:|.*\.ps1:\d+ (знак|char):"
    r"|\s*\+ (CategoryInfo|FullyQualifiedErrorId)|\s*~+\s*$)"
)


def clean_powershell_error(text: str) -> str:
    """Turn PowerShell CLIXML / error-record noise into the plain error lines.

    Args:
        text: Raw stderr of `powershell -EncodedCommand ...` (may contain `#< CLIXML`).

    Returns:
        Error messages only, without progress records, positions and category lines.
    """
    found = _CLIXML_ERROR.findall(text)
    if found:
        text = "".join(unescape(item).replace("_x000D__x000A_", "\n") for item in found)
    lines: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or _PS_NOISE.match(stripped) or stripped.startswith("+"):
            continue
        if stripped not in lines:
            lines.append(stripped)
    return "\n".join(lines)
