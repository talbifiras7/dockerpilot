"""Run the docker command line safely.

Arguments are always a fixed list, never a shell string, and never a
command from the model. A timeout stops docker and every process it started.
"""

import os
import signal
import subprocess
from dataclasses import dataclass

MAX_OUTPUT_CHARS = 20_000  # keep the end of long build logs, where errors are


@dataclass
class CommandResult:
    returncode: int | None  # None when the command timed out
    output: str
    timed_out: bool = False


def _kill_process_tree(process: subprocess.Popen) -> None:
    """Stop the process and its children."""
    if os.name == "nt":
        # /T stops the whole tree, /F forces it.
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)], capture_output=True, check=False)
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)  # the process leads its own group
        except ProcessLookupError:
            pass
    process.kill()


class DockerRunner:
    """Runs `docker <args>` and returns its combined output."""

    def __init__(self, executable: str = "docker") -> None:
        self.executable = executable

    def run(self, args: list[str], timeout: float) -> CommandResult:
        command = [self.executable, *args]
        # A new process group lets a timeout stop docker's children too.
        if os.name == "nt":
            group_options = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
        else:
            group_options = {"start_new_session": True}
        try:
            process = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                shell=False,
                **group_options,
            )
        except FileNotFoundError:
            return CommandResult(returncode=127, output=f"{self.executable} was not found")
        except OSError as error:
            return CommandResult(returncode=126, output=f"{self.executable} could not be started: {error}")

        try:
            output, _ = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_process_tree(process)
            try:
                output, _ = process.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                output = ""
            return CommandResult(returncode=None, output=(output or "")[-MAX_OUTPUT_CHARS:], timed_out=True)
        return CommandResult(returncode=process.returncode, output=(output or "")[-MAX_OUTPUT_CHARS:])
