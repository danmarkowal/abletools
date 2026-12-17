"""The harness control panel: a small window that floats above every other window (also over a fullscreen Live) and
shows what the harness is doing, with buttons to pause, resume and stop it.

It runs in its own process (see control.ensure_panel) and closes itself once no harness command has run for a while.
Run it by hand with: python -m abletools.harness.panel
"""
import argparse
import os
import time


from pathlib import Path
from typing import Any, Dict


import objc
from AppKit import (NSApplication, NSBackingStoreBuffered, NSButton, NSColor, NSFont, NSMakeRect, NSObject, NSPanel,
                    NSScreen, NSStatusWindowLevel, NSTextField, NSTimer, NSWindowCollectionBehaviorCanJoinAllSpaces,
                    NSWindowCollectionBehaviorFullScreenAuxiliary, NSWindowStyleMaskClosable,
                    NSWindowStyleMaskNonactivatingPanel, NSWindowStyleMaskTitled, NSWindowStyleMaskUtilityWindow)


from abletools.harness.control import Controller, get_state_dir


# the panel closes itself when no harness command has run for this long
IDLE_TIMEOUT_SECONDS = 20 * 60
WIDTH, HEIGHT = 340, 156
MARGIN = 16

STATE_LABELS: Dict[str, str] = {
    "running": "Running", "paused": "Paused", "stopped": "Stopped", "done": "Finished", "error": "Failed",
}


class PanelController(NSObject):
    def initWithStateDir_(self, state_dir: str):
        self = objc.super(PanelController, self).init()
        if self is None:
            return None
        self.controller = Controller(Path(state_dir), show_panel=False)
        self.last_activity = time.time()
        self._build()
        return self

    @objc.python_method
    def _build(self):
        screen = NSScreen.mainScreen().visibleFrame()
        x = screen.origin.x + screen.size.width - WIDTH - MARGIN
        y = screen.origin.y + screen.size.height - HEIGHT - MARGIN
        style = NSWindowStyleMaskTitled | NSWindowStyleMaskClosable | NSWindowStyleMaskUtilityWindow | \
            NSWindowStyleMaskNonactivatingPanel
        panel = NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            NSMakeRect(x, y, WIDTH, HEIGHT), style, NSBackingStoreBuffered, False)
        panel.setTitle_("Abletools harness")
        panel.setLevel_(NSStatusWindowLevel)
        panel.setFloatingPanel_(True)
        panel.setHidesOnDeactivate_(False)
        panel.setBecomesKeyOnlyIfNeeded_(True)
        panel.setCollectionBehavior_(
            NSWindowCollectionBehaviorCanJoinAllSpaces | NSWindowCollectionBehaviorFullScreenAuxiliary)
        panel.setReleasedWhenClosed_(False)
        # closing the panel quits its process, so that the next harness command opens it again
        panel.setDelegate_(self)
        content = panel.contentView()

        self.state_label = self._label(
            NSMakeRect(14, HEIGHT - 34, WIDTH - 28, 20), NSFont.boldSystemFontOfSize_(13))
        content.addSubview_(self.state_label)
        self.step_label = self._label(
            NSMakeRect(14, 62, WIDTH - 28, HEIGHT - 98), NSFont.systemFontOfSize_(12))
        self.step_label.setLineBreakMode_(0)  # wrap by word
        content.addSubview_(self.step_label)
        self.hint_label = self._label(
            NSMakeRect(14, 42, WIDTH - 28, 16), NSFont.systemFontOfSize_(10.5))
        self.hint_label.setTextColor_(NSColor.secondaryLabelColor())
        content.addSubview_(self.hint_label)

        self.pause_button = self._button(
            "Pause", NSMakeRect(WIDTH - 196, 8, 90, 30), "togglePause:")
        self.stop_button = self._button(
            "Stop", NSMakeRect(WIDTH - 100, 8, 90, 30), "stop:")
        content.addSubview_(self.pause_button)
        content.addSubview_(self.stop_button)

        self.panel = panel
        panel.orderFrontRegardless()
        self.tick_(None)
        NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            0.25, self, "tick:", None, True)

    @objc.python_method
    def _label(self, frame: Any, font: Any) -> Any:
        label = NSTextField.alloc().initWithFrame_(frame)
        label.setEditable_(False)
        label.setSelectable_(False)
        label.setBezeled_(False)
        label.setDrawsBackground_(False)
        label.setFont_(font)
        return label

    @objc.python_method
    def _button(self, title: str, frame: Any, action: str) -> Any:
        button = NSButton.alloc().initWithFrame_(frame)
        button.setTitle_(title)
        button.setBezelStyle_(1)  # rounded
        button.setTarget_(self)
        button.setAction_(action)
        return button

    def windowWillClose_(self, notification: Any):
        NSApplication.sharedApplication().terminate_(None)

    def togglePause_(self, sender: Any):
        state = self.controller.read_control()
        state.paused = not state.paused
        state.reason = "Paused from the panel." if state.paused else ""
        self.controller.write_control(state)
        self.tick_(None)

    def stop_(self, sender: Any):
        state = self.controller.read_control()
        state.stop = True
        state.paused = False
        self.controller.write_control(state)
        self.tick_(None)

    def tick_(self, timer: Any):
        status = _read_status(self.controller)
        control = self.controller.read_control()
        state = status.get("state", "idle")
        running = state in ("running", "paused") and _is_alive(
            int(status.get("pid", 0)))
        if running:
            self.last_activity = time.time()
        elif time.time() - max(self.last_activity, float(status.get("updated", 0))) > IDLE_TIMEOUT_SECONDS:
            NSApplication.sharedApplication().terminate_(None)
            return

        if not running and state in ("running", "paused"):
            # the harness command ended without saying so, e.g. because it was killed
            state = "stopped"
        if control.stop and running:
            label = "Stopping..."
        elif control.paused:
            label = "Paused" if running else "Paused (the next command waits)"
        else:
            label = STATE_LABELS.get(state, "Idle")
        command = status.get("command", "")
        self.state_label.setStringValue_(
            label + (f" · {command}" if command else ""))
        self.state_label.setTextColor_(_state_color(
            "paused" if control.paused else state))

        step = status.get("step", "")
        if control.paused and control.reason:
            step = f"{control.reason}\n{step}" if running else control.reason
        self.step_label.setStringValue_(step or "Waiting for a harness command.")
        self.hint_label.setStringValue_("Using the mouse or keyboard pauses the harness." if not control.paused
                                        else "Click Resume when you're done. Live has to be left as it was.")
        self.pause_button.setTitle_("Resume" if control.paused else "Pause")
        self.stop_button.setEnabled_(running and not control.stop)


def _read_status(controller: Controller) -> Dict[str, Any]:
    from abletools.harness.control import _read_json
    return _read_json(controller.status_path)


def _is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _state_color(state: str) -> Any:
    if state == "running":
        return NSColor.systemGreenColor()
    if state == "paused":
        return NSColor.systemOrangeColor()
    if state in ("stopped", "error"):
        return NSColor.systemRedColor()
    return NSColor.labelColor()


def main():
    parser = argparse.ArgumentParser(description="The abletools harness control panel.")
    parser.add_argument("--state-dir", default=str(get_state_dir()))
    args = parser.parse_args()
    state_dir = Path(args.state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "panel.pid").write_text(str(os.getpid()))

    app = NSApplication.sharedApplication()
    # no Dock icon or menu bar, and the panel doesn't take the focus away from Live
    app.setActivationPolicy_(1)
    controller = PanelController.alloc().initWithStateDir_(str(state_dir))
    try:
        app.run()
    finally:
        del controller
        try:
            if (state_dir / "panel.pid").read_text().strip() == str(os.getpid()):
                (state_dir / "panel.pid").unlink()
        except OSError:
            pass


if __name__ == "__main__":
    main()
