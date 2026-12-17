"""Low-level helpers for controlling another app on macOS: the Accessibility API (menus and windows), keyboard events
and screenshots.

Keyboard events are posted to the process of the app (CGEventPostToPid), so they never end up in another app, even if
the user clicks somewhere else, and nothing depends on where the app's windows are or how big they are.

Needs the app that runs Python (e.g. Terminal or Visual Studio Code) to be allowed to control the computer in System
Settings > Privacy & Security > Accessibility, and to record the screen (Screen & System Audio Recording) for
screenshots.
"""
import subprocess
import sys
import time


from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, TypeVar


if sys.platform != "darwin":
    raise ImportError("The harness only works on macOS.")

try:
    import ApplicationServices as AS
    import Quartz
    from AppKit import NSRunningApplication, NSWorkspace
    from Foundation import NSDate, NSRunLoop
except ImportError as e:
    raise ImportError(
        "The harness needs PyObjC: pip install -e '.[harness]' (or pip install pyobjc-framework-Cocoa "
        "pyobjc-framework-Quartz pyobjc-framework-ApplicationServices).") from e


T = TypeVar("T")

# virtual key codes (they don't depend on the keyboard layout for these keys)
KEY_CODES: Dict[str, int] = {
    "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8, "v": 9, "b": 11, "q": 12, "w": 13,
    "e": 14, "r": 15, "y": 16, "t": 17, "1": 18, "2": 19, "3": 20, "4": 21, "6": 22, "5": 23, "9": 25, "7": 26,
    "8": 28, "0": 29, "o": 31, "u": 32, "i": 34, "p": 35, "l": 37, "j": 38, "k": 40, "n": 45, "m": 46,
    "return": 36, "tab": 48, "space": 49, "delete": 51, "escape": 53, "forward_delete": 117,
    "home": 115, "end": 119, "page_up": 116, "page_down": 121,
    "left": 123, "right": 124, "down": 125, "up": 126,
}

MODIFIER_FLAGS: Dict[str, int] = {
    "cmd": Quartz.kCGEventFlagMaskCommand,
    "shift": Quartz.kCGEventFlagMaskShift,
    "alt": Quartz.kCGEventFlagMaskAlternate,
    "ctrl": Quartz.kCGEventFlagMaskControl,
}

# the kinds of events that mean the user is using the computer (moving the pointer is checked by its position)
USER_INPUT_EVENTS = (
    Quartz.kCGEventKeyDown, Quartz.kCGEventFlagsChanged, Quartz.kCGEventLeftMouseDown,
    Quartz.kCGEventRightMouseDown, Quartz.kCGEventOtherMouseDown, Quartz.kCGEventLeftMouseDragged,
    Quartz.kCGEventRightMouseDragged, Quartz.kCGEventScrollWheel,
)


class AutomationError(Exception):
    pass


class PermissionError_(AutomationError):
    """The app running Python is not allowed to control the computer or record the screen."""
    pass


@dataclass
class Permissions:
    accessibility: bool = field()
    screen_recording: bool = field()

    def get_missing(self) -> List[str]:
        missing: List[str] = []
        if not self.accessibility:
            missing.append("Accessibility")
        if not self.screen_recording:
            missing.append("Screen & System Audio Recording")
        return missing


def check_permissions(prompt: bool = False) -> Permissions:
    """Checks what the app running Python is allowed to do. With prompt=True, macOS asks the user to allow what's missing."""
    if prompt:
        accessibility = bool(AS.AXIsProcessTrustedWithOptions(
            {AS.kAXTrustedCheckOptionPrompt: True}))
        screen = bool(Quartz.CGPreflightScreenCaptureAccess()) or bool(
            Quartz.CGRequestScreenCaptureAccess())
        return Permissions(accessibility, screen)
    return Permissions(bool(AS.AXIsProcessTrusted()), bool(Quartz.CGPreflightScreenCaptureAccess()))


def get_host_app_name() -> str:
    """Returns the name of the app that macOS asks permissions for, i.e. the app that runs this terminal."""
    import psutil
    try:
        process: Optional[psutil.Process] = psutil.Process()
        while process is not None:
            path = process.exe() if process.pid != 0 else ""
            if ".app/Contents/MacOS/" in path:
                app = path.split(".app/Contents/MacOS/")[0]
                # helper apps live inside the main app, e.g. 'Visual Studio Code.app/Contents/Frameworks/Code Helper.app'
                return Path(app.split(".app/")[0] + ".app").stem
            process = process.parent()
    except Exception:
        pass
    return "your terminal app"


# --- timing ---

def wait_for(condition: Callable[[], Optional[T]], timeout: float, interval: float = 0.1,
             description: str = "condition", check: Optional[Callable[[], None]] = None) -> T:
    """Calls a function until it returns something truthy, and returns that.

    :param check: Called between attempts, e.g. to stop (or pause) when the user takes over. May raise. Time spent in
        it (e.g. paused) doesn't count towards the timeout.
    :raises AutomationError: If the timeout runs out.
    """
    deadline = time.monotonic() + timeout
    while True:
        result = condition()
        if result:
            return result
        if time.monotonic() > deadline:
            raise AutomationError(
                f"Timed out after {timeout:.0f}s waiting for {description}.")
        if check is not None:
            started = time.monotonic()
            check()
            deadline += time.monotonic() - started
        time.sleep(interval)


def get_user_idle_seconds() -> float:
    """Returns how long ago the user last pressed a key or clicked, dragged or scrolled with the mouse or trackpad.

    Moving the pointer doesn't count, as mice and trackpads report tiny moves without anyone touching them; use
    get_mouse_position() to see whether the pointer really moved. Only real input counts: events posted to a process
    with post_key() don't update these timers. (They do update the timer for 'any input event', so that one can't be
    used.)
    """
    return min(float(Quartz.CGEventSourceSecondsSinceLastEventType(Quartz.kCGEventSourceStateHIDSystemState, kind))
               for kind in USER_INPUT_EVENTS)


def is_screen_locked() -> bool:
    """Whether the screen is locked (or the login window is in front), so that no app can be controlled."""
    session = Quartz.CGSessionCopyCurrentDictionary() or {}
    if session.get("CGSSessionScreenIsLocked"):
        return True
    app = get_frontmost_app()
    return app is not None and str(app.bundleIdentifier() or "") == "com.apple.loginwindow"


def get_mouse_position() -> Tuple[float, float]:
    location = Quartz.CGEventGetLocation(Quartz.CGEventCreate(None))
    return (location.x, location.y)


# --- apps ---

def find_app(bundle_id: str) -> Optional[Any]:
    """Returns the running app (NSRunningApplication) with a bundle id, or None if it isn't running."""
    apps = NSRunningApplication.runningApplicationsWithBundleIdentifier_(
        bundle_id)
    apps = [app for app in apps if not app.isTerminated()]
    return apps[0] if apps else None


def get_frontmost_app() -> Optional[Any]:
    """Returns the app (NSRunningApplication) in front right now.

    NSWorkspace learns which app is in front from notifications that only arrive while the process's run loop runs, and
    the harness never runs it otherwise, so without this the answer stays whatever it was the first time it was asked
    (e.g. the login window, while the screen was locked)."""
    NSRunLoop.currentRunLoop().runUntilDate_(NSDate.dateWithTimeIntervalSinceNow_(0.01))
    return NSWorkspace.sharedWorkspace().frontmostApplication()


def get_frontmost_pid() -> Optional[int]:
    app = get_frontmost_app()
    return int(app.processIdentifier()) if app is not None else None


def is_process_alive(pid: int) -> bool:
    app = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
    return app is not None and not app.isTerminated()


# --- keyboard ---

def post_key(pid: int, key: str, modifiers: Tuple[str, ...] = (), hold: float = 0.02):
    """Presses and releases a key in an app, e.g. post_key(pid, 'f', ('cmd',)) for Cmd+F."""
    code = KEY_CODES.get(key.lower())
    if code is None:
        raise AutomationError(f"Unknown key '{key}'.")
    flags = 0
    for modifier in modifiers:
        flags |= MODIFIER_FLAGS[modifier]
    for down in (True, False):
        event = Quartz.CGEventCreateKeyboardEvent(None, code, down)
        Quartz.CGEventSetFlags(event, flags)
        Quartz.CGEventPostToPid(pid, event)
        time.sleep(hold)


def post_text(pid: int, text: str, interval: float = 0.015):
    """Types text in an app, one character at a time, independent of the keyboard layout."""
    for char in text:
        for down in (True, False):
            event = Quartz.CGEventCreateKeyboardEvent(None, 0, down)
            Quartz.CGEventKeyboardSetUnicodeString(event, len(char), char)
            Quartz.CGEventSetFlags(event, 0)
            Quartz.CGEventPostToPid(pid, event)
        time.sleep(interval)


def post_key_hid(key: str, modifiers: Tuple[str, ...] = (), hold: float = 0.03):
    """Presses a key like the keyboard does, i.e. in whichever app is in front. Only needed for windows that another
    process draws for the app, e.g. the save panel, which don't get keys posted to the app's process. The caller must
    make sure the right app is in front."""
    code = KEY_CODES.get(key.lower())
    if code is None:
        raise AutomationError(f"Unknown key '{key}'.")
    flags = 0
    for modifier in modifiers:
        flags |= MODIFIER_FLAGS[modifier]
    for down in (True, False):
        event = Quartz.CGEventCreateKeyboardEvent(None, code, down)
        Quartz.CGEventSetFlags(event, flags)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, event)
        time.sleep(hold)


def post_text_hid(text: str, interval: float = 0.01):
    """Types text like the keyboard does (see post_key_hid)."""
    for char in text:
        for down in (True, False):
            event = Quartz.CGEventCreateKeyboardEvent(None, 0, down)
            Quartz.CGEventKeyboardSetUnicodeString(event, len(char), char)
            Quartz.CGEventSetFlags(event, 0)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, event)
        time.sleep(interval)


# --- accessibility ---

class AXElement:
    """A thin wrapper around an AXUIElement, e.g. a window, menu or button of another app."""

    def __init__(self, ref: Any):
        self.ref = ref

    @classmethod
    def for_app(cls, pid: int) -> "AXElement":
        element = cls(AS.AXUIElementCreateApplication(pid))
        # apps that are busy (e.g. loading a plugin) can take a while to answer
        AS.AXUIElementSetMessagingTimeout(element.ref, 5.0)
        return element

    def get(self, attribute: str, default: Any = None) -> Any:
        error, value = AS.AXUIElementCopyAttributeValue(
            self.ref, attribute, None)
        if error != 0 or value is None:
            return default
        return value

    def set(self, attribute: str, value: Any) -> bool:
        return AS.AXUIElementSetAttributeValue(self.ref, attribute, value) == 0

    def get_element(self, attribute: str) -> Optional["AXElement"]:
        value = self.get(attribute)
        return AXElement(value) if value is not None else None

    def get_children(self, attribute: str = "AXChildren") -> List["AXElement"]:
        return [AXElement(child) for child in (self.get(attribute) or [])]

    def press(self) -> bool:
        return self.perform("AXPress")

    def perform(self, action: str) -> bool:
        return AS.AXUIElementPerformAction(self.ref, action) == 0

    def get_actions(self) -> List[str]:
        error, actions = AS.AXUIElementCopyActionNames(self.ref, None)
        return list(actions or []) if error == 0 else []

    @property
    def role(self) -> str:
        return str(self.get("AXRole", ""))

    @property
    def subrole(self) -> str:
        return str(self.get("AXSubrole", ""))

    @property
    def title(self) -> str:
        return str(self.get("AXTitle", "") or "")

    @property
    def label(self) -> str:
        """What the element says, e.g. a button's text: Live puts it in the description rather than the title."""
        return self.title or str(self.get("AXDescription", "") or "")

    def get_frame(self) -> Optional[Tuple[float, float, float, float]]:
        """Returns (x, y, width, height) in screen points, if the element has a position and size."""
        position, size = self.get("AXPosition"), self.get("AXSize")
        if position is None or size is None:
            return None
        ok_position, point = AS.AXValueGetValue(
            position, AS.kAXValueCGPointType, None)
        ok_size, extent = AS.AXValueGetValue(size, AS.kAXValueCGSizeType, None)
        if not (ok_position and ok_size):
            return None
        return (point.x, point.y, extent.width, extent.height)

    def find_all(self, predicate: Callable[["AXElement"], bool], max_depth: int = 8) -> List["AXElement"]:
        """Returns the descendants of this element that match a predicate, breadth first."""
        found: List[AXElement] = []
        level = [self]
        for _ in range(max_depth):
            next_level: List[AXElement] = []
            for element in level:
                for child in element.get_children():
                    if predicate(child):
                        found.append(child)
                    next_level.append(child)
            level = next_level
            if not level:
                break
        return found

    def describe(self, depth: int = 0, max_depth: int = 3) -> List[str]:
        """Returns a readable outline of this element and its descendants, for debugging."""
        frame = self.get_frame()
        value = self.get("AXValue")
        line = "  " * depth + f"{self.role}" + (f" ({self.subrole})" if self.subrole else "") + \
            (f" '{self.title}'" if self.title else "") + \
            (f" value={str(value)[:40]!r}" if value is not None and not isinstance(value, (list, tuple)) else "") + \
            (f" @{tuple(round(v) for v in frame)}" if frame else "")
        lines = [line]
        if depth < max_depth:
            for child in self.get_children():
                lines += child.describe(depth + 1, max_depth)
        return lines


def find_menu_item(app: AXElement, path: Tuple[str, ...]) -> Optional[AXElement]:
    """Finds a menu item by the titles leading to it, e.g. ('File', 'Save Live Set').

    Titles are compared without case and trailing dots, so 'Save Live Set As' finds 'Save Live Set As...'.
    """
    menu_bar = app.get_element("AXMenuBar")
    if menu_bar is None:
        return None
    current: Optional[AXElement] = menu_bar
    for title in path:
        if current is None:
            return None
        items = current.get_children()
        # a menu bar item or menu item holds its items in a single AXMenu child
        if len(items) == 1 and items[0].role == "AXMenu":
            items = items[0].get_children()
        current = next((item for item in items
                        if _normalize_title(item.title) == _normalize_title(title)), None)
    return current


def list_menu(app: AXElement, title: str) -> List[Tuple[str, bool]]:
    """Returns the titles of the items of a menu in the menu bar, and whether each is enabled."""
    menu = find_menu_item(app, (title,))
    if menu is None:
        return []
    items = menu.get_children()
    if len(items) == 1 and items[0].role == "AXMenu":
        items = items[0].get_children()
    return [(item.title, bool(item.get("AXEnabled", True))) for item in items if item.title]


def _normalize_title(title: str) -> str:
    return title.replace("…", "").rstrip(".").strip().lower()


# --- windows and screenshots ---

@dataclass
class WindowInfo:
    """A window as the window server sees it."""
    number: int = field()
    title: str = field()
    # (x, y, width, height) in screen points
    bounds: Tuple[float, float, float, float] = field()
    layer: int = field()
    on_screen: bool = field()


def list_windows(pid: int) -> List[WindowInfo]:
    """Returns the windows of an app, front to back. Titles are only known with the screen recording permission."""
    windows = Quartz.CGWindowListCopyWindowInfo(
        Quartz.kCGWindowListOptionAll | Quartz.kCGWindowListExcludeDesktopElements, Quartz.kCGNullWindowID) or []
    found: List[WindowInfo] = []
    for window in windows:
        if int(window.get("kCGWindowOwnerPID", -1)) != pid:
            continue
        bounds = window.get("kCGWindowBounds") or {}
        found.append(WindowInfo(int(window.get("kCGWindowNumber", 0)), str(window.get("kCGWindowName") or ""),
                                (float(bounds.get("X", 0)), float(bounds.get("Y", 0)),
                                 float(bounds.get("Width", 0)), float(bounds.get("Height", 0))),
                                int(window.get("kCGWindowLayer", 0)), bool(window.get("kCGWindowIsOnscreen", False))))
    return found


def capture_window(window_number: int, path: Path) -> Path:
    """Saves a screenshot of one window, wherever it is, without its shadow."""
    path.parent.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(["screencapture", "-x", "-o", "-l", str(window_number), str(path)],
                            capture_output=True, text=True)
    if result.returncode != 0 or not path.exists():
        raise AutomationError(
            f"Could not take a screenshot: {result.stderr.strip() or 'screencapture failed'}")
    return path


def capture_screen(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        ["screencapture", "-x", str(path)], capture_output=True, text=True)
    if result.returncode != 0 or not path.exists():
        raise AutomationError(
            f"Could not take a screenshot: {result.stderr.strip() or 'screencapture failed'}")
    return path
