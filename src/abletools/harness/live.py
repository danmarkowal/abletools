"""Controls a running Ableton Live with its menus and keyboard shortcuts.

Nothing here clicks at a position on the screen: menu commands are run through the Accessibility API, and keys are
posted straight to Live's process. That way it doesn't matter where Live's window is, how big it is, or whether it is
fullscreen. Whatever is done is checked afterwards, mostly by saving the set and reading it.
"""
import logging
import subprocess
import time


from pathlib import Path
from typing import Callable, List, Optional, Tuple


from abletools.harness import macos
from abletools.harness.control import Controller
from abletools.harness.macos import AutomationError, AXElement
from abletools.utils.process_utils import LIVE_BUNDLE_ID



# how long things may take
OPEN_TIMEOUT = 90.0
SAVE_TIMEOUT = 60.0
MENU_TIMEOUT = 10.0
ACTIVATE_TIMEOUT = 20.0
# how long to wait for Live to show search results after typing
SEARCH_SETTLE = 1.5


class LiveError(AutomationError):
    pass


class LiveNotRunning(LiveError):
    pass


class UnexpectedDialog(LiveError):
    """Live shows a dialog that the harness doesn't know how to answer."""
    pass


class LiveApp:
    def __init__(self, controller: Controller):
        self.controller = controller
        app = macos.find_app(LIVE_BUNDLE_ID)
        if app is None:
            raise LiveNotRunning("Ableton Live is not running. Open it first.")
        self.pid = int(app.processIdentifier())
        self.name = str(app.localizedName())
        self.ax = AXElement.for_app(self.pid)
        # the set that is open, as far as the harness knows (Live doesn't say where its set is saved)
        self.set_path: Optional[Path] = None

    # --- state ---

    def ensure_alive(self):
        if not macos.is_process_alive(self.pid):
            raise LiveError(
                "Live has quit (did it crash?). Open it again and run the command again.")

    def is_frontmost(self) -> bool:
        return macos.get_frontmost_pid() == self.pid

    def is_ready(self) -> bool:
        """Whether Live is in front and its windows can be seen. They can't while they are on another Space (e.g.
        after the user switched to another desktop), even if Live is the frontmost app."""
        return self.is_frontmost() and len(self.get_windows()) > 0

    def activate(self):
        """Brings Live (and the Space its windows are on) to the front, so that it gets the keys the harness presses
        and the Accessibility API can see its windows and dialogs.

        macOS sometimes takes a while to switch Spaces or doesn't let an app come to the front while the user is busy
        in another one, so several ways are tried for a while. If none works, the harness pauses until the user brings
        Live to the front.
        """
        self.ensure_alive()
        while not self.is_ready():
            # nothing can be brought to the front while the screen is locked
            self.controller.wait_until(lambda: not macos.is_screen_locked(),
                                       "The screen is locked: the harness goes on once it is unlocked.")
            deadline = time.monotonic() + ACTIVATE_TIMEOUT
            while time.monotonic() < deadline and not self.is_ready():
                self._try_to_activate()
                try:
                    macos.wait_for(self.is_ready, 2.5, description="Live to come to the front")
                except AutomationError:
                    continue
            if self.is_ready():
                break
            if macos.is_screen_locked():
                continue
            self.controller.pause("Live's window can't be brought to the front. Switch to Live (and its desktop), "
                                  "then click Resume.")
        time.sleep(0.2)

    def _try_to_activate(self):
        from AppKit import NSApplicationActivateAllWindows
        self.ax.set("AXFrontmost", True)
        app = macos.find_app(LIVE_BUNDLE_ID)
        if app is not None:
            app.activateWithOptions_(NSApplicationActivateAllWindows)
        # Launch Services also switches to the Space Live's windows are on
        subprocess.run(["open", "-b", LIVE_BUNDLE_ID])
        main = self.ax.get_element("AXMainWindow")
        if main is not None:
            main.perform("AXRaise")

    def get_windows(self) -> List[AXElement]:
        return self.ax.get_children("AXWindows")

    def get_main_window(self) -> Optional[AXElement]:
        """Returns the window with the set in it."""
        main = self.ax.get_element("AXMainWindow")
        if main is not None and main.subrole == "AXStandardWindow":
            return main
        windows = [window for window in self.get_windows()
                   if window.subrole == "AXStandardWindow"]
        # the main window is the biggest one, plugin windows are smaller
        return max(windows, key=_area, default=None)

    def get_title(self) -> str:
        window = self.get_main_window()
        return window.title if window is not None else ""

    def get_other_windows(self) -> List[AXElement]:
        """Returns the windows besides the main window, e.g. plugin windows and dialogs."""
        main = self.get_main_window()
        main_title = main.title if main is not None else None
        main_frame = main.get_frame() if main is not None else None
        return [window for window in self.get_windows()
                if not (window.title == main_title and window.get_frame() == main_frame)]

    def find_dialog(self) -> Optional[AXElement]:
        """Returns a dialog that Live (or a plugin) shows, e.g. to ask whether to save changes, if there is one."""
        for window in self.get_windows():
            if window.subrole in ("AXDialog", "AXSystemDialog") or window.get("AXModal") is True:
                return window
            sheets = [child for child in window.get_children()
                      if child.role == "AXSheet"]
            if sheets:
                return sheets[0]
        return None

    def describe_windows(self) -> List[str]:
        lines: List[str] = []
        main = self.get_main_window()
        for window in self.get_windows():
            frame = window.get_frame()
            marker = "*" if main is not None and window.ref == main.ref else " "
            lines.append(f"{marker} {window.role} ({window.subrole}) '{window.title}'"
                         f"{' @' + str(tuple(round(v) for v in frame)) if frame else ''}"
                         f"{' modal' if window.get('AXModal') else ''}")
        return lines

    # --- menus and keys ---

    def menu(self, *path: str):
        """Runs a menu command, e.g. menu('File', 'Save Live Set')."""
        self.controller.check()
        self.activate()
        item = macos.wait_for(lambda: macos.find_menu_item(self.ax, path), MENU_TIMEOUT,
                              description=f"the menu item {' > '.join(path)}", check=self.controller.check)
        if not item.get("AXEnabled", True):
            raise LiveError(
                f"The menu item {' > '.join(path)} is disabled right now.")
        if not item.press():
            raise LiveError(f"Could not run the menu item {' > '.join(path)}.")

    def list_menus(self) -> List[Tuple[str, List[Tuple[str, bool]]]]:
        menu_bar = self.ax.get_element("AXMenuBar")
        if menu_bar is None:
            return []
        titles = [item.title for item in menu_bar.get_children()
                  if item.title and item.title != "Apple"]
        return [(title, macos.list_menu(self.ax, title)) for title in titles]

    def key(self, key: str, *modifiers: str):
        """Presses a key in Live, e.g. key('f', 'cmd'). Live is brought to the front first."""
        self.controller.check()
        self.activate()
        macos.post_key(self.pid, key, modifiers)

    def type_text(self, text: str):
        self.controller.check()
        self.activate()
        macos.post_text(self.pid, text)

    # --- sets ---

    def open_set(self, path: Path, discard_changes: bool = False):
        """Opens a set. If the open set has changes that aren't saved, Live asks whether to save them first: the
        harness only answers that if discard_changes is True, and otherwise stops so that nothing is lost."""
        path = path.resolve()
        self.controller.step(f"Opening '{path.name}'")
        self.activate()
        before = self.get_title()
        if _title_matches(before, path):
            # Live would only bring the set it has open to the front instead of reading the file again, so it gets a
            # new set first
            self.menu("File", "New Live Set")
            self._wait_for_title(lambda title: title != before, discard_changes, "Live to make a new set")
            before = self.get_title()
        subprocess.run(["open", "-b", LIVE_BUNDLE_ID,
                       str(path)], check=True)
        self._wait_for_title(lambda title: title != before and _title_matches(title, path), discard_changes,
                             f"Live to open '{path.name}'")
        self.set_path = path
        # Live keeps loading plugins for a moment after the window shows the new set
        time.sleep(1.0)

    def _wait_for_title(self, condition: Callable[[str], bool], discard_changes: bool, description: str):
        """Waits until Live's window title shows that a set was opened, answering 'save changes?' on the way. Other
        dialogs (e.g. one the user opened while the harness was paused) make the harness pause until they are closed.
        Time spent paused doesn't count towards the time Live has to open the set."""
        deadline = time.monotonic() + OPEN_TIMEOUT
        while True:
            self.activate()
            dialog = self.find_dialog()
            if dialog is not None:
                if not self._answer_save_changes(dialog, discard_changes):
                    started = time.monotonic()
                    self.controller.pause(f"Live shows a dialog the harness didn't open "
                                          f"({_describe_dialog(dialog)[:100]}). Close it, then click Resume.")
                    deadline += time.monotonic() - started
                continue
            if condition(self.get_title()):
                return
            if time.monotonic() > deadline:
                raise AutomationError(f"Timed out waiting for {description}.")
            started = time.monotonic()
            self.controller.check()
            deadline += time.monotonic() - started
            time.sleep(0.25)

    def has_unsaved_changes(self) -> bool:
        """Whether the open set has changes that aren't saved: Live only enables File > Save Live Set if it does."""
        item = macos.find_menu_item(self.ax, ("File", "Save Live Set"))
        return item is not None and bool(item.get("AXEnabled", True))

    def save(self, force: bool = False) -> Path:
        """Saves the open set where it is, and waits until the file has been written.

        Live doesn't save a set without changes. With force=True a harmless change is made first (see _make_change),
        e.g. to make plugins save their states again after a set was opened.
        """
        if self.set_path is None:
            raise LiveError(
                "The harness doesn't know where the open set is saved. Open a set with the harness, or use save-as.")
        if not self.has_unsaved_changes():
            if not force:
                return self.set_path
            self.controller.step("Changing the set a little so that Live saves it")
            self._make_change()
            macos.wait_for(self.has_unsaved_changes, MENU_TIMEOUT, description="Live to see a change to save",
                           check=self.controller.check)
        self.controller.step(f"Saving '{self.set_path.name}'")
        before = _get_mtime(self.set_path)
        self.menu("File", "Save Live Set")

        def saved() -> bool:
            self.activate()
            dialog = self.find_dialog()
            if dialog is not None:
                save_as = next((button for button in dialog.find_all(lambda e: e.role == "AXButton")
                                if button.label.startswith("Save As")), None)
                text = _describe_dialog(dialog)
                # sets made by older Live versions (e.g. the template) have to be saved with 'Save As', which is fine
                # here: the set is saved under the same name in the same folder
                if save_as is not None and "older" in text:
                    save_as.press()
                    raise _SavedAs(self._complete_save_panel(self.set_path.parent, self.set_path.stem))
                raise UnexpectedDialog(f"Live shows a dialog after saving: {text}")
            mtime = _get_mtime(self.set_path)
            return mtime is not None and mtime != before
        try:
            macos.wait_for(saved, SAVE_TIMEOUT, interval=0.2,
                           description=f"Live to save '{self.set_path.name}'", check=self.controller.check)
        except _SavedAs as e:
            return e.path
        # wait until the file stops changing, so that it isn't read while Live is still writing it
        _wait_until_stable(self.set_path)
        return self.set_path

    def _make_change(self):
        """Makes a harmless change to the set, using the first of these menu commands that Live allows right now."""
        for path in (("Create", "Add Locator"), ("Create", "Capture and Insert Scene"), ("Create", "Insert MIDI Track")):
            item = macos.find_menu_item(self.ax, path)
            if item is not None and item.get("AXEnabled", True):
                self.menu(*path)
                return
        raise LiveError("Could not make a change to the set so that Live saves it.")

    def save_as(self, folder: Path, name: str) -> Path:
        """Saves the open set under a new name in a folder, with Live's save panel.

        If the folder isn't a Live project, Live makes a new project folder in it: '<folder>/<name> Project/<name>.als'.
        """
        folder = folder.resolve()
        folder.mkdir(parents=True, exist_ok=True)
        self.controller.step(f"Saving the set as '{name}' in '{folder}'")
        self.menu("File", "Save Live Set As")
        return self._complete_save_panel(folder, name)

    def _complete_save_panel(self, folder: Path, name: str) -> Path:
        """Fills in Live's save panel (once it shows) to save the set in a folder, and waits until it is saved."""
        candidates = [folder / f"{name}.als", folder / f"{name} Project" / f"{name}.als"]
        before = {path: _get_mtime(path) for path in candidates}
        panel = macos.wait_for(lambda: self.activate() or self._find_save_panel(), MENU_TIMEOUT,
                               description="the save panel", check=self.controller.check)

        name_field = _find_by_id(panel, "saveAsNameTextField")
        if name_field is None or not name_field.set("AXValue", f"{name}.als"):
            raise LiveError("Could not type the name in the save panel.")
        # the panel starts in the folder of the open set
        in_set_folder = self.set_path is not None and self.set_path.parent.resolve() == folder
        if not (in_set_folder and _panel_shows(panel, folder)):
            self._go_to_folder(panel, folder)

        ok = _find_by_id(panel, "OKButton")
        if ok is None:
            raise LiveError("Could not find the save panel's Save button.")
        ok.press()
        time.sleep(0.8)
        # saving over an existing set asks for confirmation
        sheet = next((child for child in panel.get_children() if child.role == "AXSheet"), None)
        if sheet is not None:
            replace = next((button for button in sheet.find_all(lambda e: e.role == "AXButton")
                            if button.label == "Replace"), None)
            if replace is None:
                raise UnexpectedDialog(f"The save panel asks: {_describe_dialog(sheet)}")
            replace.press()

        def saved() -> Optional[Path]:
            for path in candidates:
                mtime = _get_mtime(path)
                if mtime is not None and mtime != before[path]:
                    return path
            return None
        path = macos.wait_for(saved, SAVE_TIMEOUT, interval=0.25, description=f"Live to save '{name}'",
                              check=self.controller.check)
        _wait_until_stable(path)
        self.set_path = path
        return path

    def _find_save_panel(self) -> Optional[AXElement]:
        for window in self.get_windows():
            if window.subrole == "AXDialog" and _find_by_id(window, "saveAsNameTextField") is not None:
                return window
        return None

    def _go_to_folder(self, panel: AXElement, folder: Path):
        """Makes the save panel show a folder, with its 'Go to folder' sheet (Cmd+Shift+G).

        The save panel is drawn by another process, so keys posted to Live don't reach it: they are pressed like the
        keyboard does, after checking that Live is in front.
        """
        def press(key: str, *modifiers: str):
            self.controller.check()
            self.activate()
            if not self.is_frontmost():
                raise LiveError("Live isn't in front, so the harness can't type in the save panel.")
            macos.post_key_hid(key, modifiers)
            self.controller.ignore_input()

        press("g", "cmd", "shift")
        sheet = macos.wait_for(lambda: next((child for child in panel.get_children() if child.role == "AXSheet"), None),
                               MENU_TIMEOUT, description="the 'Go to folder' sheet", check=self.controller.check)
        field = _find_by_id(sheet, "PathTextField")
        if field is not None:
            field.set("AXFocused", True)
        press("a", "cmd")
        self.activate()
        macos.post_text_hid(str(folder) + "/")
        self.controller.ignore_input()
        time.sleep(0.6)
        press("return")
        macos.wait_for(lambda: not any(child.role == "AXSheet" for child in panel.get_children()), MENU_TIMEOUT,
                       description="the save panel to go to the folder", check=self.controller.check)
        time.sleep(0.5)
        if not _panel_shows(panel, folder):
            raise LiveError(f"The save panel didn't go to '{folder}'.")

    # --- tracks and devices ---

    def insert_track(self, kind: str) -> int:
        """Inserts a 'midi' or 'audio' track after the selected track. Live selects the new track, so what is loaded
        from the browser next goes onto it.

        :return: The new track's position (0 is the first track), found by comparing the track names before and after:
            the first name that differs is the new track's (the harness names all other tracks, so they don't change).
        """
        self.controller.step(f"Inserting a {kind.upper()} track")
        before = self.get_track_names()
        title = {"midi": "Insert MIDI Track",
                 "audio": "Insert Audio Track"}[kind]
        self.menu("Create", title)

        def inserted() -> Optional[List[str]]:
            names = self.get_track_names()
            return names if len(names) > len(before) else None
        after = macos.wait_for(inserted, MENU_TIMEOUT, description="the new track", check=self.controller.check)
        time.sleep(0.3)
        return next((i for i, name in enumerate(before) if after[i] != name), len(before))

    def get_track_headers(self) -> AXElement:
        """Returns the Session view's list of tracks, whose names the Accessibility API can read (setting them only
        changes what Live shows, not the tracks, and selecting tracks does nothing)."""
        def find() -> Optional[AXElement]:
            window = self.get_main_window()
            if window is None:
                return None
            found = window.find_all(lambda element: element.role == "AXOutline"
                                    and element.get("AXDescription") == "Track Headers", max_depth=4)
            return found[0] if found else None
        headers = find()
        if headers is None:
            self.controller.step("Showing the Session view")
            self.menu("Navigate", "Session View")
            headers = macos.wait_for(find, MENU_TIMEOUT, description="the Session view's tracks",
                                     check=self.controller.check)
        return headers

    def get_track_titles(self) -> List[AXElement]:
        """Returns the title fields of the audio and MIDI tracks in the Session view (not of the return tracks or the
        Main track), in order."""
        titles = []
        for row in self.get_track_headers().get_children("AXRows"):
            title = _get_title_field(row)
            if title is not None and title.get("AXDescription") == "Track Title Bar":
                titles.append(title)
        return titles

    def get_track_names(self) -> List[str]:
        """Returns the names of the audio and MIDI tracks, in order."""
        return [str(title.get("AXValue") or "") for title in self.get_track_titles()]

    # --- browser ---

    def get_browser(self) -> "Browser":
        """Returns Live's browser, showing it first if it is hidden."""
        self.activate()
        browser = Browser.find(self)
        if browser is None:
            self.controller.step("Showing the browser")
            self.menu("Navigate", "Browser")
            browser = macos.wait_for(lambda: Browser.find(self), MENU_TIMEOUT, description="the browser",
                                     check=self.controller.check)
        return browser

    def search_browser(self, query: str):
        """Searches Live's browser, like pressing Cmd+F and typing (but without the keyboard)."""
        self.controller.step(f"Searching the browser for '{query}'")
        self.get_browser().search(query)

    def load_search_result(self, index: int):
        """Loads a result of the last search onto the selected track: the first result is 0."""
        self.controller.step(f"Loading search result {index + 1}")
        browser = self.get_browser()
        rows = browser.get_rows()
        if index >= len(rows):
            raise LiveError(f"The browser shows only {len(rows)} results.")
        browser.load(rows[index])

    def close_plugin_windows(self) -> int:
        """Closes the windows that plugins opened. Returns how many were closed."""
        closed = 0
        for window in self.get_other_windows():
            if window.subrole in ("AXDialog", "AXSystemDialog") or window.get("AXModal") is True:
                continue
            button = window.get_element("AXCloseButton")
            if button is not None and button.press():
                closed += 1
        return closed

    def undo(self):
        self.controller.step("Undoing the last change")
        self.menu("Edit", "Undo")
        time.sleep(0.5)

    # --- screenshots ---

    def screenshot(self, path: Path, whole_screen: bool = False) -> Path:
        """Saves a screenshot of Live's main window (or of the whole screen)."""
        if whole_screen:
            return macos.capture_screen(path)
        windows = [window for window in macos.list_windows(self.pid)
                   if window.layer == 0 and window.on_screen and window.bounds[3] > 100]
        if not windows:
            return macos.capture_screen(path)
        main = max(windows, key=lambda window: window.bounds[2] * window.bounds[3])
        return macos.capture_window(main.number, path)

    def _answer_save_changes(self, dialog: AXElement, discard_changes: bool) -> bool:
        """Answers Live's 'save changes?' question (and tells about sets Live can't open). Returns False if the dialog
        is something else, which is left alone."""
        description = _describe_dialog(dialog)
        buttons = dialog.find_all(lambda element: element.role == "AXButton")
        labels = {button.label.lower() for button in buttons}
        if "corrupt" in description.lower() or "cannot be loaded" in description.lower():
            # 'OK', or 'No' when Live offers to repair the set: the harness's sets are made again instead
            ok = next((button for button in buttons if button.label in ("OK", "Close", "No")), None)
            if ok is not None:
                ok.press()
            raise LiveError(f"Live can't open the set: {description}")
        if "save" not in description.lower() or not labels & {"no", "don't save", "don’t save", "discard", "yes"}:
            return False
        if not discard_changes:
            # leave Live as it was: cancel, then tell the user
            self.key("escape")
            raise UnexpectedDialog(
                f"Live asks whether to save the changes to the open set ({description}). Save or close it first, "
                f"or use --discard-changes.")
        no_button = next((button for button in buttons if button.label.lower() in (
            "no", "don't save", "don’t save", "discard")), None)
        if no_button is None or not no_button.press():
            self.key("escape")
            raise UnexpectedDialog(
                f"Live asks whether to save the changes to the open set, but the harness couldn't find the button "
                f"that discards them ({description}).")
        return True


class _SavedAs(Exception):
    """The set was saved with 'Save As' while waiting for a normal save."""

    def __init__(self, path: Path):
        super().__init__(str(path))
        self.path = path


def _find_by_id(element: AXElement, identifier: str) -> Optional[AXElement]:
    found = element.find_all(lambda e: e.get("AXIdentifier") == identifier, max_depth=10)
    return found[0] if found else None


def _panel_shows(panel: AXElement, folder: Path) -> bool:
    """Whether the save panel's 'Where' menu shows a folder's name."""
    where = _find_by_id(panel, "where popup")
    return where is not None and str(where.get("AXValue")) == folder.name


def _title_matches(title: str, path: Path) -> bool:
    """Whether Live's window title shows a set, e.g. 'Test [Test Project]' or 'Test' for 'Test.als'."""
    return title == path.stem or title.startswith(f"{path.stem} [") or title.startswith(f"{path.stem} -") or \
        title.startswith(f"{path.stem}*")


def _get_title_field(row: AXElement) -> Optional[AXElement]:
    """Returns the text field that shows (and sets) the name of a track in the Session view's track list."""
    return next((child for child in row.get_children() if child.role == "AXTextField"), None)


def _describe_dialog(dialog: AXElement) -> str:
    texts = [str(element.get("AXValue") or element.label) for element in dialog.find_all(
        lambda element: element.role in ("AXStaticText", "AXButton"), max_depth=6)]
    texts = [text for text in texts if text]
    return " | ".join(texts) if texts else f"{dialog.role} '{dialog.title}'"


def _area(window: AXElement) -> float:
    frame = window.get_frame()
    return frame[2] * frame[3] if frame else 0.0


def _get_mtime(path: Path) -> Optional[float]:
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def _wait_until_stable(path: Path, interval: float = 0.25, timeout: float = 15.0):
    deadline = time.monotonic() + timeout
    last = (-1.0, -1)
    while time.monotonic() < deadline:
        stat = path.stat()
        current = (stat.st_mtime, stat.st_size)
        if current == last:
            return
        last = current
        time.sleep(interval)


# the names Live gives the format tags in the browser's filter view
FORMAT_TAGS = {"VST2": "VST2", "VST3": "VST3", "AU": "AUv2"}


class Browser:
    """Live's browser, as the Accessibility API sees it: a sidebar of labels, a search field, filter tags (e.g. the
    plugin formats) and a list of results. Live 12 exposes all of these, so nothing has to be clicked."""

    def __init__(self, live: LiveApp, group: AXElement):
        self.live = live
        self.group = group

    @classmethod
    def find(cls, live: LiveApp) -> Optional["Browser"]:
        window = live.get_main_window()
        if window is None:
            return None
        groups = window.find_all(lambda element: element.role == "AXGroup" and element.title == "Browser",
                                 max_depth=3)
        return cls(live, groups[0]) if groups else None

    def _child(self, role: str, description: Optional[str] = None, contains: bool = False) -> AXElement:
        for child in self.group.get_children():
            if child.role != role:
                continue
            text = str(child.get("AXDescription") or "")
            if description is None or text == description or (contains and description in text):
                return child
        raise LiveError(f"Could not find the browser's {description or role}.")

    @property
    def sidebar(self) -> AXElement:
        return self._child("AXOutline", "Browser Sidebar")

    @property
    def results(self) -> AXElement:
        return self._child("AXOutline", "List", contains=True)

    @property
    def search_field(self) -> AXElement:
        return self._child("AXTextField", "Search")

    def get_label(self) -> Optional[str]:
        """Returns the label (or place) that is selected in the sidebar, e.g. 'Plug-Ins'."""
        rows = self.sidebar.get_children("AXSelectedRows")
        return rows[0].title if rows else None

    def select_label(self, name: str):
        sidebar = self.sidebar
        row = next((row for row in sidebar.get_children("AXRows") if row.title == name), None)
        if row is None:
            raise LiveError(f"The browser has no '{name}' label.")
        if not sidebar.set("AXSelectedRows", [row.ref]):
            raise LiveError(f"Could not select the '{name}' label.")
        time.sleep(0.5)

    def get_format_tags(self) -> List[str]:
        """Returns the format tags the results can be filtered by, i.e. the formats among the results."""
        return list(self._format_boxes())

    def get_format_filter(self) -> List[str]:
        """Returns the format tags (e.g. 'VST3') that the filter view is filtering by."""
        return [name for name, box in self._format_boxes().items() if box.get("AXValue") == 1]

    def set_format_filter(self, tags: List[str]):
        """Filters the results by plugin formats, e.g. ['VST3']. An empty list turns the filter off."""
        boxes = self._format_boxes()
        missing = [tag for tag in tags if tag not in boxes]
        if missing:
            raise LiveError(f"The browser has no format filter for {', '.join(missing)} "
                            f"(it has {', '.join(boxes) or 'none'}).")
        for name, box in boxes.items():
            if (box.get("AXValue") == 1) != (name in tags):
                box.press()
                time.sleep(0.3)

    def search(self, text: str):
        field = self.search_field
        if not field.set("AXValue", text):
            raise LiveError("Could not type in the browser's search field.")
        # wait until the number of results stops changing
        last = -1
        for _ in range(20):
            time.sleep(0.4)
            count = len(self.get_rows())
            if count == last:
                return
            last = count

    def get_rows(self) -> List[AXElement]:
        return self.results.get_children("AXRows")

    def load(self, row: AXElement):
        """Loads a result onto the selected track, like selecting it and pressing Return."""
        results = self.results
        if not results.set("AXSelectedRows", [row.ref]):
            raise LiveError(f"Could not select '{row.title}' in the browser.")
        time.sleep(0.3)
        results.set("AXFocused", True)
        time.sleep(0.2)
        self.live.key("return")

    def _format_boxes(self) -> dict:
        filters = next((child for child in self.group.get_children()
                        if child.role == "AXGroup" and child.title == "Filters"), None)
        if filters is None:
            # the filter view is hidden
            toggle = self._child("AXCheckBox", "Show Filter View")
            toggle.press()
            time.sleep(0.5)
            filters = next((child for child in self.group.get_children()
                            if child.role == "AXGroup" and child.title == "Filters"), None)
            if filters is None:
                raise LiveError("Could not show the browser's filter view.")
        group = next((child for child in filters.get_children() if child.title == "Format"), None)
        if group is None:
            raise LiveError("The browser's filter view has no 'Format' filter (select the Plug-Ins label first).")
        boxes = {str(box.get("AXDescription")): box for box in group.get_children() if box.role == "AXCheckBox"}
        heading = boxes.pop("Format", None)
        if heading is not None and heading.get("AXValue") != 1:
            # the format tags are folded away
            heading.press()
            time.sleep(0.3)
            boxes = {str(box.get("AXDescription")): box for box in group.get_children()
                     if box.role == "AXCheckBox" and box.get("AXDescription") != "Format"}
        return boxes


class BrowserState:
    """Remembers the browser's label, search and format filter, so that they can be put back afterwards."""

    def __init__(self, browser: Browser):
        self.label = browser.get_label()
        self.search = str(browser.search_field.get("AXValue") or "")
        try:
            self.formats: Optional[List[str]] = browser.get_format_filter() if self.label == "Plug-Ins" else None
        except LiveError:
            self.formats = None

    def restore(self, browser: Browser):
        steps = [lambda: browser.select_label("Plug-Ins") if self.formats is not None else None,
                 lambda: browser.set_format_filter([]) if browser.get_label() == "Plug-Ins" else None,
                 lambda: browser.search(self.search),
                 lambda: browser.set_format_filter([tag for tag in self.formats or [] if tag in browser.get_format_tags()])
                 if self.formats else None,
                 lambda: browser.select_label(self.label) if self.label and self.label != browser.get_label() else None]
        for step in steps:
            try:
                step()
            except LiveError as e:
                logging.debug(f"Could not put the browser back as it was: {e}")