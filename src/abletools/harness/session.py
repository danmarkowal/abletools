"""What the harness does with Live: make test sets, add plugins in each format, and check what Live saved.

A test set has one MIDI track per format of a plugin, named after the format and the plugin (e.g. 'VST3 Portal'), and
nothing else, so that its file is easy to read. Test sets are reused: Live is only used to make the ones that don't
exist yet, or to add the formats they are missing.

Every step is checked by saving the set and reading it. For example, to load the VST3 version of a plugin, the harness
filters Live's browser by the VST3 format, searches for the plugin's name and loads the result with that name, then
saves the set and checks that what was added is that plugin in that format.
"""
import json
import logging
import shutil
import time


from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


from abletools.api.plugin import PluginFormat
from abletools.harness import macos
from abletools.harness.catalog import PluginFamily, PluginVariant
from abletools.harness.live import FORMAT_TAGS, Browser, BrowserState, LiveApp, LiveError, \
    _title_matches as _title_matches_path
from abletools.harness.live_set import PluginState, find_plugins, get_track, get_tracks, read_set, remove_track, \
    set_track_name, write_set


# Live only saves sets that are in a project, i.e. a folder with this (empty) folder in it
PROJECT_INFO_FOLDER = "Ableton Project Info"
LIVE_DEFAULT_SET = Path(
    "/Applications/Ableton Live 12 Suite.app/Contents/App-Resources/Builtin/Templates/DefaultLiveSet.als")
TEMPLATE_NAME = "Template"
# the name of the template's track, until a plugin is loaded onto it and the track is named after the plugin
TEMPLATE_TRACK_NAME = "Plugin"
# what the harness knows about a test set: which plugin versions it was made with
TEST_SET_INFO = "test-set.json"

# how long a plugin may take to load before the harness gives up on it
LOAD_TIMEOUT = 25.0


@dataclass
class TestSet:
    """A set with the same plugin in several formats, one per track."""
    path: Path = field()
    family: PluginFamily = field()
    plugins: Dict[PluginFormat, PluginState] = field(default_factory=lambda: {})
    # the formats that couldn't be added, with the reason
    failed: Dict[PluginFormat, str] = field(default_factory=lambda: {})


class Harness:
    def __init__(self, live: LiveApp, workspace: Path, discard_changes: bool = False):
        """
        :param workspace: The folder that test sets are saved in.
        :param discard_changes: Whether the harness may throw away changes to the set that is open in Live.
        """
        self.live = live
        self.controller = live.controller
        self.workspace = workspace
        self.discard_changes = discard_changes
        # why the template couldn't be made, so that one command doesn't try again for every plugin
        self._template_error: Optional[str] = None

    # --- sets ---

    def get_template(self) -> Path:
        """Returns the set that test sets start from: a single MIDI track, which gets the first plugin.

        It is made from Live's own default set the first time (without its other tracks and return tracks; Live needs
        at least one track), then opened and saved by Live so that it is in the format of the installed Live.
        """
        template = self.workspace / ".template" / f"{TEMPLATE_NAME}.als"
        if template.exists() and _is_template(template):
            return template
        if self._template_error is not None:
            raise LiveError(self._template_error)
        try:
            source = _find_default_set()
            make_project_folder(template.parent)
            _write_template(source, template)
            logging.info(f"Making the template for test sets from '{source}'.")
            self.open_set(template)
            # Live only saves a set with changes, so save(force=True) makes one (e.g. adds a locator), which is taken
            # out again below. Live's default set is from an older version, so Live saves it with 'Save As', which the
            # harness answers with the same name and folder.
            self.live.save(force=True)
            _write_template(template, template)
            if not _is_template(template):
                raise LiveError(f"The template '{template}' should have a single MIDI track, but doesn't.")
        except Exception as e:
            self._template_error = f"Could not make the template for test sets: {e}"
            raise
        return template

    def new_set(self, path: Path) -> Path:
        """Makes a new test set from the template and opens it. An existing set at the path is replaced."""
        template = self.get_template()
        path = path.resolve()
        make_project_folder(path.parent)
        shutil.copyfile(template, path)
        self.open_set(path)
        return path

    def open_set(self, path: Path):
        """Opens a set. Unsaved changes to the open set are only thrown away if it is one of the harness's own sets
        (or the user allowed it)."""
        self.live.open_set(path, self.discard_changes or self._owns_open_set())

    def _owns_open_set(self) -> bool:
        if self.live.set_path is None or not _title_matches_path(self.live.get_title(), self.live.set_path):
            return False
        try:
            self.live.set_path.resolve().relative_to(self.workspace.resolve())
            return True
        except ValueError:
            return False

    def save_and_read(self) -> List[PluginState]:
        """Saves the open set and returns its plugins."""
        path = self.live.save()
        return find_plugins(read_set(path))

    # --- plugins ---

    def add_plugin(self, variant: PluginVariant, new_track: bool = True, query: Optional[str] = None) -> PluginState:
        """Loads a plugin onto a track from Live's browser.

        The browser's Plug-Ins label is filtered by the plugin's format and searched for its name, so that only that
        format is listed. Then the result with the plugin's name is loaded, and the set is saved to check that it was
        the right plugin.

        :param new_track: Whether to insert a MIDI track for the plugin, or to use the first track (e.g. the template's).
            MIDI tracks take instruments as well as effects.
        :param query: What to search for. Defaults to the plugin's name in that format.
        :return: The plugin as Live saved it.
        """
        query = query or variant.name
        before = self.save_and_read()
        browser = self.live.get_browser()
        state = BrowserState(browser)
        try:
            # find the plugin first, so that no track is added for a plugin that can't be found
            self.controller.step(f"Finding {variant.name} ({variant.format}) in the browser")
            browser.select_label("Plug-Ins")
            # Live only offers the format tags of the formats among the results, so search first, then filter
            browser.set_format_filter([])
            browser.search(query)
            tag = FORMAT_TAGS[variant.format.name]
            if tag not in browser.get_format_tags():
                raise LiveError(f"Searching the plugins for '{query}' found no {variant.format} plugins "
                                f"(only {', '.join(browser.get_format_tags()) or 'none'}).")
            browser.set_format_filter([tag])
            if not _find_rows(browser, variant.name):
                titles = ", ".join(f"'{row.title}'" for row in browser.get_rows()[:12]) or "nothing"
                raise LiveError(f"Searching the {variant.format} plugins for '{query}' found {titles}, "
                                f"but not '{variant.name}'.")

            if new_track:
                track_index = self.live.insert_track("midi")
            else:
                # the template's track: the set is saved with it selected, so it is selected when the set opens (Live
                # doesn't let the Accessibility API select tracks)
                track_index = 0

            tried: List[str] = []
            for row in _find_rows(self.live.get_browser(), variant.name):
                self.controller.step(f"Loading {variant.name} ({variant.format})")
                browser.load(row)
                added, devices_changed = self._wait_for_new_plugin(before)
                if added is not None and _matches(added, variant) and _get_track_position(added) != track_index:
                    self.live.close_plugin_windows()
                    self.live.undo()
                    raise LiveError(f"{variant.name} ({variant.format}) was loaded onto another track than track "
                                    f"{track_index + 1}: '{added.track}'.")
                if added is not None and _matches(added, variant):
                    closed = self.live.close_plugin_windows()
                    logging.info(f"Loaded {added.label}{f', closed {closed} plugin windows' if closed else ''}.")
                    return added
                what = added.label if added is not None else (
                    "something that isn't a plugin" if devices_changed else "nothing")
                tried.append(what)
                logging.info(f"Loading '{row.title}' added {what}, not {variant.name} ({variant.format}).")
                # take back whatever was loaded instead, and try the next result with the same name
                if added is not None or devices_changed:
                    self.live.close_plugin_windows()
                    self.live.undo()
            raise LiveError(f"Could not load {variant.name} ({variant.format}): loading the results named "
                            f"'{variant.name}' added {', '.join(tried)}.")
        finally:
            state.restore(self.live.get_browser())

    def get_test_set_path(self, family: PluginFamily) -> Path:
        return self.workspace / family.slug / f"{family.slug}.als"

    def find_test_set(self, family: PluginFamily, formats: List[PluginFormat]) -> Tuple[TestSet, List[PluginFormat], bool]:
        """Reads the test set of a plugin, if there is one, without using Live.

        :return: The test set with the formats it has, the formats it is missing, and whether it can be added to. It
            can't if it was made by an older version of the harness (with other tracks in it) or a plugin in it was
            updated since (and may save its state differently now): then it has to be made again.
        """
        path = self.get_test_set_path(family)
        test_set = TestSet(path, family)
        loadable: List[PluginFormat] = []
        for plugin_format in formats:
            variant = family.variants.get(plugin_format)
            if variant is None:
                test_set.failed[plugin_format] = "not installed"
            elif plugin_format == PluginFormat.VST2 and not variant.in_live:
                test_set.failed[plugin_format] = "not installed (its state is taken from another set)"
            else:
                loadable.append(plugin_format)
        info = _read_json(path.parent / TEST_SET_INFO).get("formats")
        if path.exists() and info is None:
            # made by an older version of the harness, with other tracks in it: tidied up without Live
            info = _adopt_test_set(path, family)
        if not path.exists() or info is None:
            return test_set, loadable, False

        plugins = find_plugins(read_set(path))
        for plugin_format in loadable:
            variant = family.variants[plugin_format]
            state = next((plugin for plugin in plugins if _matches(plugin, variant)), None)
            if state is None:
                continue
            if info.get(str(plugin_format), {}).get("version", variant.version) != variant.version:
                logging.info(f"{variant.name} ({plugin_format}) was updated since its test set was made.")
                return TestSet(path, family, failed=test_set.failed), loadable, False
            test_set.plugins[plugin_format] = state
        return test_set, [f for f in loadable if f not in test_set.plugins], True

    def make_test_set(self, family: PluginFamily, formats: Optional[List[PluginFormat]] = None,
                      recreate: bool = False) -> TestSet:
        """Returns a set with the plugin in each of its formats, one per track.

        An existing test set is used as it is if it has all the formats, so Live isn't needed. If it lacks some
        formats, only those are added. It is only made again if it has to be (see find_test_set) or recreate=True.
        """
        formats = formats or family.get_formats()
        test_set, missing, extendable = self.find_test_set(family, formats)
        if recreate:
            test_set.plugins.clear()
            missing = [f for f in formats if f not in test_set.failed]
            extendable = False
        if not missing:
            if test_set.plugins:
                logging.info(f"Using the existing test set of {family.name} ({', '.join(map(str, test_set.plugins))}).")
            return test_set

        if extendable and test_set.plugins:
            self.controller.step(f"Adding {', '.join(map(str, missing))} to the test set of {family.name}")
            self.open_set(test_set.path)
            first_on_template = False
        else:
            self.controller.step(f"Making a test set for {family.name} ({', '.join(map(str, missing))})")
            self.new_set(test_set.path)
            first_on_template = True

        # the template's track gets the first plugin that loads
        template_free = first_on_template
        for plugin_format in missing:
            variant = family.variants[plugin_format]
            # Live's plugin database doesn't always list the Audio Units that its browser does, so they are tried
            # either way
            try:
                test_set.plugins[plugin_format] = self.add_plugin(variant, new_track=not template_free)
                template_free = False
            except LiveError as e:
                if not variant.in_live:
                    e = LiveError(f"{e} Live's plugin database doesn't list it either: are Audio Units turned on in "
                                  "Live's Settings > Plug-Ins?")
                logging.error(e)
                test_set.failed[plugin_format] = str(e)
        # read the final set, so that every state is the one in the saved file
        plugins = self.save_and_read()
        for plugin_format, state in list(test_set.plugins.items()):
            test_set.plugins[plugin_format] = next(
                (plugin for plugin in plugins if plugin.device_id == state.device_id and plugin.track == state.track),
                state)
        _name_tracks(test_set)
        _write_json(test_set.path.parent / TEST_SET_INFO, {
            "plugin": family.name, "updated": time.strftime("%Y-%m-%d %H:%M:%S"),
            "formats": {str(plugin_format): {"version": family.variants[plugin_format].version,
                                             "device_id": state.device_id, "track": state.track}
                        for plugin_format, state in test_set.plugins.items()}})
        return test_set

    def _wait_for_new_plugin(self, before: List[PluginState]) -> Tuple[Optional[PluginState], bool]:
        """Saves the set until a plugin was added, or the time runs out.

        :return: The added plugin (or None), and whether any device was added at all, e.g. a sample's Simpler.
        """
        deadline = time.monotonic() + LOAD_TIMEOUT
        known = Counter(_key(plugin) for plugin in before)
        _, devices_before = self._inspect()
        time.sleep(2.0)
        while True:
            self.live.save()
            plugins, devices = self._inspect()
            remaining = known.copy()
            for plugin in plugins:
                if remaining[_key(plugin)] > 0:
                    remaining[_key(plugin)] -= 1
                else:
                    return plugin, True
            if time.monotonic() > deadline or devices != devices_before:
                return None, devices != devices_before
            self.controller.check()
            time.sleep(2.0)

    def _inspect(self) -> Tuple[List[PluginState], int]:
        """Reads the saved set: its plugins, and how many devices it has."""
        if self.live.set_path is None:
            return [], 0
        root = read_set(self.live.set_path)
        return find_plugins(root), sum(len(devices) for devices in root.iter("Devices"))


def _adopt_test_set(path: Path, family: PluginFamily) -> Optional[Dict]:
    """Tidies up a test set made by an older version of the harness, in the file: removes the tracks without plugins
    and the return tracks, and names the plugin tracks after their formats. Returns what is recorded about it, or None
    if it doesn't hold this plugin."""
    root = read_set(path)
    plugins = find_plugins(root)
    formats: Dict[str, Dict[str, Any]] = {}
    # the elements themselves are kept (lxml makes new Python objects for elements that nothing refers to, so their
    # ids can't be used)
    kept: List[Any] = []
    for plugin_format, variant in family.variants.items():
        state = next((plugin for plugin in plugins if _matches(plugin, variant)), None)
        if state is None or state.element is None:
            continue
        track = get_track(state.element)
        if track is None or any(track is other for other in kept):
            continue
        kept.append(track)
        name = f"{plugin_format} {variant.name}"
        set_track_name(track, name)
        formats[str(plugin_format)] = {"version": variant.version, "device_id": state.device_id, "track": name}
    if not formats:
        return None
    for track in get_tracks(root):
        if not any(track is other for other in kept):
            remove_track(root, track)
    _remove_return_tracks(root)
    write_set(path, root)
    _write_json(path.parent / TEST_SET_INFO, {"plugin": family.name, "updated": time.strftime("%Y-%m-%d %H:%M:%S"),
                                              "formats": formats})
    logging.info(f"Tidied up the test set of {family.name}: only the plugins' tracks are left.")
    return formats


def _remove_return_tracks(root: Any):
    """Removes the return tracks of a set, and the sends to them."""
    tracks = root.find("LiveSet/Tracks")
    if tracks is not None:
        for track in list(tracks):
            if track.tag == "ReturnTrack":
                tracks.remove(track)
        for track in tracks:
            for sends in track.iter("Sends"):
                for holder in list(sends):
                    sends.remove(holder)
    sends_pre = root.find("LiveSet/SendsPre")
    if sends_pre is not None:
        for flag in list(sends_pre):
            sends_pre.remove(flag)


def _write_template(source: Path, path: Path):
    """Writes a set (Live's default set, or the template as Live saved it) as the template: only the first MIDI track,
    named 'Plugin' and selected, no return tracks and no locators."""
    root = read_set(source)
    tracks = root.find("LiveSet/Tracks")
    if tracks is None:
        raise LiveError(f"'{source}' has no tracks.")
    kept = next((track for track in tracks if track.tag == "MidiTrack"), None)
    if kept is None:
        raise LiveError(f"'{source}' has no MIDI track.")
    for track in list(tracks):
        if track is not kept and track.tag != "ReturnTrack":
            tracks.remove(track)
    _remove_return_tracks(root)
    set_track_name(kept, TEMPLATE_TRACK_NAME)
    # Live saves which track is selected; what is loaded from the browser goes onto it
    highlighted = root.find("LiveSet/HighlightedTrackIndex")
    if highlighted is not None:
        highlighted.set("Value", "0")
    locators = root.find("LiveSet/Locators/Locators")
    if locators is not None:
        for locator in list(locators):
            locators.remove(locator)
    write_set(path, root)


def _name_tracks(test_set: TestSet):
    """Names the tracks of a saved test set after their plugins, e.g. 'VST3 Portal', and reads its plugins again.

    This is done in the file because Live doesn't let the Accessibility API rename tracks: setting a track's title
    changes what Live shows, but not the track. Live has nothing to save at this point, and reads the file again the
    next time the set is opened."""
    root = read_set(test_set.path)
    tracks = get_tracks(root)
    positions = {plugin_format: _get_track_position(state) for plugin_format, state in test_set.plugins.items()}
    for plugin_format, position in positions.items():
        if position is not None:
            set_track_name(tracks[position], f"{plugin_format} {test_set.family.variants[plugin_format].name}")
    write_set(test_set.path, root)
    plugins = find_plugins(root)
    for plugin_format, position in positions.items():
        test_set.plugins[plugin_format] = next(
            (plugin for plugin in plugins if position is not None and _get_track_position(plugin) == position),
            test_set.plugins[plugin_format])


def _get_track_position(plugin: PluginState) -> Optional[int]:
    """Returns the position of the track (0 is the first) that a plugin read from a set is on, or None if it isn't on
    an audio or MIDI track (e.g. on the Main track)."""
    if plugin.element is None:
        return None
    track = get_track(plugin.element)
    try:
        return get_tracks(plugin.element.getroottree().getroot()).index(track)
    except ValueError:
        return None


def _is_template(path: Path) -> bool:
    """Whether a set is a template as the harness makes it now: a single MIDI track and no return tracks."""
    try:
        root = read_set(path)
    except Exception:
        return False
    tracks = root.find("LiveSet/Tracks")
    return tracks is not None and len(tracks) == 1 and tracks[0].tag == "MidiTrack" and \
        not root.get("Creator", "").endswith("d1")


def _read_json(path: Path) -> Dict:
    try:
        with open(path) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_json(path: Path, data: Dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        json.dump(data, f, indent=2)


def make_project_folder(folder: Path):
    """Makes a folder a Live project, so that Live saves the sets in it without asking for a project folder."""
    (folder / PROJECT_INFO_FOLDER).mkdir(parents=True, exist_ok=True)


def _find_rows(browser: Browser, name: str) -> List[Any]:
    """Returns the browser's results with a name (or, if there are none, with that name in another case)."""
    rows = browser.get_rows()
    return [row for row in rows if row.title == name] or [row for row in rows if row.title.lower() == name.lower()]


def _key(plugin: PluginState) -> Tuple[str, str, str]:
    return (plugin.track, str(plugin.format), plugin.device_id or plugin.name)


def _matches(plugin: PluginState, variant: PluginVariant) -> bool:
    """Whether a plugin in a set is a given format of a plugin."""
    if plugin.format != variant.format:
        return False
    if plugin.device_id is not None and plugin.device_id == variant.device_id:
        return True
    if variant.format == PluginFormat.VST2:
        return plugin.info.get("unique_id") == variant.ids
    if variant.format == PluginFormat.VST3:
        return plugin.info.get("uid") == tuple(variant.ids or ())
    codes = tuple(int.from_bytes(str(plugin.info.get(key, "")).encode("latin-1"), "big")
                  for key in ("component_type", "component_subtype", "component_manufacturer"))
    return codes == tuple(variant.ids or ())


def _find_default_set() -> Path:
    app = macos.find_app("com.ableton.live")
    if app is not None and app.bundleURL() is not None:
        bundle = Path(str(app.bundleURL().path()))
        candidate = bundle / "Contents/App-Resources/Builtin/Templates/DefaultLiveSet.als"
        if candidate.exists():
            return candidate
    if LIVE_DEFAULT_SET.exists():
        return LIVE_DEFAULT_SET
    raise LiveError("Could not find Live's default set (DefaultLiveSet.als) to make the template from.")
