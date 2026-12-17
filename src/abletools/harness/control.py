"""Lets the user take back control while the harness is using Live.

The harness checks in with a Controller before everything it does. The Controller pauses the harness as soon as the
user moves the mouse or presses a key (events that the harness posts itself don't count), and while the control panel
says so. The panel is a small window that floats above every other window, and shows what the harness is doing with
buttons to pause, resume and stop it.

The harness and the panel run in different processes and talk through two small JSON files, so that the panel keeps
working while separate harness commands come and go:
    - status.json: what the harness is doing (written by the harness)
    - control.json: whether the harness should pause or stop (written by both)
"""
import json
import logging
import os
import subprocess
import sys
import time


from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Optional


import platformdirs


# how long after the harness starts or resumes the user's input is ignored, e.g. pressing Enter to run a command or
# clicking 'Resume'
INPUT_GRACE_SECONDS = 1.5
# how far (in points) the pointer has to move for the harness to take it as the user taking over, as mice and
# trackpads report tiny moves on their own
POINTER_MOVE_THRESHOLD = 40.0
# how often a paused harness checks whether it may go on
PAUSE_POLL_SECONDS = 0.2


class HarnessStopped(Exception):
    """The user stopped the harness."""
    pass


def get_state_dir() -> Path:
    return Path(platformdirs.user_state_dir("abletools")) / "harness"


@dataclass
class ControlState:
    paused: bool = field(default=False)
    stop: bool = field(default=False)
    # why the harness was paused, e.g. 'You used the mouse or keyboard.'
    reason: str = field(default="")
    updated: float = field(default=0.0)


class Controller:
    def __init__(self, state_dir: Optional[Path] = None, auto_pause: bool = True, show_panel: bool = True,
                 on_resume: Optional[Callable[[], None]] = None):
        """
        :param auto_pause: Whether to pause when the user uses the mouse or keyboard.
        :param show_panel: Whether to open the control panel.
        :param on_resume: Called after the harness was paused and resumes, e.g. to bring Live back to the front.
        """
        self.state_dir = state_dir or get_state_dir()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.auto_pause = auto_pause
        self.show_panel = show_panel
        self.on_resume = on_resume
        self._resumed_at = time.time()
        self._pointer: Optional[tuple] = None
        self._command = ""
        self._step = ""

    @property
    def control_path(self) -> Path:
        return self.state_dir / "control.json"

    @property
    def status_path(self) -> Path:
        return self.state_dir / "status.json"

    def start(self, command: str):
        """Called when a harness command starts. Clears an earlier request to stop, and opens the control panel."""
        self._command = command
        state = self.read_control()
        # a stop request is meant for the command that was running then, but a pause stays until the user resumes
        if state.stop:
            state.stop = False
        self.write_control(state)
        self._resumed_at = time.time()
        if self.show_panel:
            ensure_panel(self.state_dir)
        self._write_status("running", "Starting")

    def step(self, text: str):
        """Says what the harness is about to do, and waits or stops if the user wants it to."""
        self._step = text
        logging.debug(f"Harness: {text}")
        self._write_status("running", text)
        self.check()

    def check(self):
        """Pauses while the user wants the harness to, and raises HarnessStopped if the user stopped it."""
        state = self.read_control()
        if not state.paused and not state.stop and self._user_took_over():
            state.paused = True
            state.reason = "You used the mouse or keyboard."
            self.write_control(state)
            logging.warning(
                "Paused because you used the mouse or keyboard. Click 'Resume' in the harness panel to go on.")
        if state.stop:
            self._write_status("stopped", self._step)
            raise HarnessStopped("The harness was stopped.")
        if not state.paused:
            return

        self._write_status("paused", state.reason or self._step)
        while state.paused and not state.stop:
            time.sleep(PAUSE_POLL_SECONDS)
            state = self.read_control()
        if state.stop:
            self._write_status("stopped", self._step)
            raise HarnessStopped("The harness was stopped.")

        logging.info("Resuming.")
        self._resumed_at = time.time()
        self._pointer = None
        self._write_status("running", self._step)
        if self.on_resume is not None:
            self.on_resume()

    def ignore_input(self):
        """Forgets about input so far, e.g. after the harness pressed keys like the keyboard does (see
        macos.post_key_hid), so that they aren't mistaken for the user's."""
        self._resumed_at = time.time()
        self._pointer = None

    def wait_until(self, condition: Callable[[], bool], reason: str, interval: float = 1.0):
        """Waits (showing why in the panel) until something is true, e.g. until the screen is unlocked, then goes on by
        itself. The user can stop the harness meanwhile; using the mouse or keyboard afterwards pauses it as usual."""
        if condition():
            return
        logging.warning(reason)
        self._write_status("paused", reason)
        while not condition():
            if self.read_control().stop:
                self._write_status("stopped", self._step)
                raise HarnessStopped("The harness was stopped.")
            time.sleep(interval)
        logging.info("Going on.")
        self._resumed_at = time.time()
        self._pointer = None
        self._write_status("running", self._step)

    def pause(self, reason: str):
        """Pauses the harness until the user resumes it, e.g. when Live shows a dialog the harness can't handle."""
        state = self.read_control()
        state.paused = True
        state.reason = reason
        self.write_control(state)
        self.check()

    def finish(self, outcome: str = "done", message: str = ""):
        """Called when a harness command ends, e.g. with outcome 'done', 'error' or 'stopped'."""
        self._write_status(outcome, message or self._step)

    def read_control(self) -> ControlState:
        data = _read_json(self.control_path)
        return ControlState(bool(data.get("paused", False)), bool(data.get("stop", False)),
                            str(data.get("reason", "")), float(data.get("updated", 0.0)))

    def write_control(self, state: ControlState):
        state.updated = time.time()
        _write_json(self.control_path, state.__dict__)

    def _user_took_over(self) -> bool:
        """Whether the user pressed a key, clicked, dragged or scrolled, or moved the pointer, since the harness started
        or resumed."""
        if not self.auto_pause:
            return False
        from abletools.harness.macos import get_mouse_position, get_user_idle_seconds
        now = time.time()
        last_input = now - get_user_idle_seconds()
        if last_input > self._resumed_at + INPUT_GRACE_SECONDS:
            return True
        position = get_mouse_position()
        if self._pointer is None or now < self._resumed_at + INPUT_GRACE_SECONDS:
            # remember where the pointer is once the user is done clicking 'Resume' or starting the command
            self._pointer = position
            return False
        moved = ((position[0] - self._pointer[0]) ** 2 + (position[1] - self._pointer[1]) ** 2) ** 0.5
        return moved > POINTER_MOVE_THRESHOLD

    def _write_status(self, state: str, step: str):
        _write_json(self.status_path, {"pid": os.getpid(), "command": self._command, "state": state,
                                       "step": step, "updated": time.time()})


def ensure_panel(state_dir: Path):
    """Opens the control panel in its own process, unless it is open already."""
    pid_path = state_dir / "panel.pid"
    try:
        pid = int(pid_path.read_text().strip())
        os.kill(pid, 0)
        return
    except (OSError, ValueError):
        pass

    log = open(state_dir / "panel.log", "ab")
    process = subprocess.Popen([sys.executable, "-m", "abletools.harness.panel", "--state-dir", str(state_dir)],
                               stdout=log, stderr=log, stdin=subprocess.DEVNULL, start_new_session=True)
    pid_path.write_text(str(process.pid))


def _read_json(path: Path) -> Dict[str, Any]:
    try:
        with open(path) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_json(path: Path, data: Dict[str, Any]):
    # write to another file first, so that the other process never reads half a file
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with open(temp, "w") as f:
        json.dump(data, f)
    os.replace(temp, path)
