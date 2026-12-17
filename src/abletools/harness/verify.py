"""Checks in Live whether a plugin accepts converted data.

Comparing the default states of a plugin's formats shows how they are laid out, but not whether the plugin reads data
that was converted from VST2. So the converted data is put into a copy of the plugin's track from its test set, Live
opens the set with those tracks (one per check, all checks in one set) and saves it again, and the data the plugin
saved is compared with what it was given:
    - kept: the plugin saved (almost) what it was given, so it read it.
    - reset: the plugin saved its default state, so it couldn't read what it was given.
VST2 states that differ from the default state are needed for this, as a plugin that couldn't read its data and one
that read a default state both end up in the default state. They are taken from the user's own sets.
"""
import difflib
import gzip
import hashlib
import io
import json
import logging
import re
import time
import zipfile
import zlib


from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple


from lxml import etree


from abletools.api.plugin import PluginFormat
from abletools.plugins import state_formats
from abletools.harness.analysis import similarity
from abletools.harness.live_set import PluginState, copy_track, find_plugins, find_set_files, get_track, get_tracks, \
    read_set, remove_track, set_stream, set_track_name, write_set
from abletools.harness.session import Harness


# how much of what the plugin was given has to be in the state it saved for it to have kept it
KEPT_SHARE = 0.8


@dataclass
class SourceState:
    """A VST2 state to convert, and where it came from."""
    data: bytes = field()
    origin: str = field()


@dataclass
class Verdict:
    source: SourceState = field()
    # 'kept', 'read' (it saved its state in another format, with settings that aren't the default ones), 'reset',
    # 'changed' (neither) or 'inconclusive' (the source is the same as the default state)
    outcome: str = field()
    # how alike the saved state is to what the plugin was given, and to its default state
    kept_similarity: float = field(default=0.0)
    default_similarity: float = field(default=0.0)
    path: Optional[Path] = field(default=None)
    # whether the plugin saved its state in another format than it was given (see 'read')
    format_changed: bool = field(default=False)
    # for 'read': the settings the plugin saved that aren't its default ones
    moved: List[str] = field(default_factory=lambda: [])

    @property
    def is_success(self) -> bool:
        return self.outcome in ("kept", "read")

    def describe(self) -> str:
        if self.format_changed:
            what = (f"{len(self.moved)} settings aren't the default ones, e.g. {', '.join(self.moved[:3])}"
                    if self.moved else "it saved its default settings")
            return f"{self.outcome}: {self.source.origin} (it saved its state in another format; {what})"
        return (f"{self.outcome}: {self.source.origin} (kept {self.kept_similarity:.0%} of what it was given, "
                f"{self.default_similarity:.0%} like its default state)")


# turns VST2 data into the streams of the target format, e.g. {'processor': ..., 'controller': ...}
type Converter = Callable[[bytes], Dict[str, bytes]]
# turns a VST2 plugin (its <VstPluginInfo>) into the plugin it is converted to, in its set, as the converter does
type DeviceConverter = Callable[[etree._Element], None]

VERIFY_FOLDER = "verify"
CACHE_FILE = ".verify-cache.json"
INDEX_FILE = ".states-index.json"
UNIQUE_ID_PATTERN = re.compile(rb'<UniqueId Value="(-?\d+)"')


@dataclass
class Case:
    """One check: a VST2 state, converted for the plugin in a test set."""
    # what is checked, e.g. 'VST3 identity' or 'AU'; also the name of the track in the set that is checked
    label: str = field()
    test_set: Path = field()
    target_format: PluginFormat = field()
    convert: Optional[Converter] = field()
    source: SourceState = field()
    # to check the converter itself: the checked track is then a copy of the VST2 plugin's track with the VST2 state,
    # converted by this (whole devices, e.g. into an <AuPluginDevice>), instead of a copy of the target plugin's track
    # with converted data
    convert_device: Optional[DeviceConverter] = field(default=None)
    # where the VST2 plugin is taken from for convert_device if the test set has no VST2 plugin (e.g. because the VST2
    # version isn't installed): only its device is used, in a copy of the target plugin's track
    vst2_set: Optional[Path] = field(default=None)
    # the unique id of the VST2 plugin to take from vst2_set
    vst2_unique_id: Optional[int] = field(default=None)

    def get_given(self) -> Dict[str, bytes]:
        """Returns the streams the target plugin is given: the converted VST2 state."""
        if self.convert_device is not None:
            root = read_set(self.test_set)
            return _get_plugin_on(root, _add_converted_track(root, self)).streams
        assert self.convert is not None
        return self.convert(self.source.data)


def find_vst2_states(folder: Path, unique_id: int, limit: int = 3, exclude: Optional[List[bytes]] = None,
                     index_path: Optional[Path] = None) -> List[SourceState]:
    """Finds different VST2 states of a plugin in the sets in a folder (not backups), newest sets first.

    :param index_path: Where to keep track of which sets use which VST2 plugins, so that the sets don't all have to be
        read again next time (only the ones that changed).
    """
    found: List[SourceState] = []
    seen = set(exclude or [])
    for path in _find_sets_with(folder, unique_id, index_path):
        try:
            plugins = find_plugins(read_set(path))
        except Exception as e:
            logging.debug(f"Could not read '{path}': {e}")
            continue
        for plugin in plugins:
            data = plugin.streams.get("buffer", b"")
            if plugin.format != PluginFormat.VST2 or plugin.info.get("unique_id") != unique_id or not data:
                continue
            if data in seen:
                continue
            seen.add(data)
            found.append(SourceState(data, f"'{plugin.track}' in {path.name}"))
            if len(found) >= limit:
                return found
    return found


def _find_sets_with(folder: Path, unique_id: int, index_path: Optional[Path]) -> List[Path]:
    """Returns the sets in a folder that use a VST2 plugin, newest first."""
    index = _read_json(index_path) if index_path is not None else {}
    files = find_set_files(folder)
    changed = False
    for path in files:
        key = str(path)
        mtime = path.stat().st_mtime
        if index.get(key, {}).get("mtime") == mtime:
            continue
        try:
            raw = path.read_bytes()
            try:
                raw = gzip.decompress(raw)
            except (OSError, EOFError):
                pass
            ids = sorted({int(value) for value in UNIQUE_ID_PATTERN.findall(raw)})
        except OSError:
            ids = []
        index[key] = {"mtime": mtime, "ids": ids}
        changed = True
    if index_path is not None and changed:
        _write_json(index_path, index)
    matches = [path for path in files if unique_id in index.get(str(path), {}).get("ids", [])]
    return sorted(matches, key=lambda path: index[str(path)]["mtime"], reverse=True)


def verify(harness: Harness, test_set_path: Path, target_format: PluginFormat, convert: Converter,
           sources: List[SourceState], name: str = "verify", recheck: bool = False) -> List[Verdict]:
    """Checks whether the target plugin of a test set keeps converted VST2 states (see verify_cases)."""
    cases = [Case(f"{name} {i}", test_set_path, target_format, convert, source) for i, source in enumerate(sources, 1)]
    return verify_cases(harness, cases, recheck)


def verify_cases(harness: Harness, cases: List[Case], recheck: bool = False) -> List[Verdict]:
    """Checks whether plugins keep the converted VST2 states they are given.

    All the checks that weren't done before go into one set, as copies of the target plugins' tracks from their test
    sets, so that Live only opens (and loads the plugins) once. Checks that were done before are judged again from the
    set Live saved then, without Live, unless recheck=True.
    """
    workspace = harness.workspace
    cache_path = workspace / CACHE_FILE
    cache = _read_json(cache_path)
    defaults: Dict[Path, Dict[PluginFormat, Any]] = {}
    verdicts: Dict[int, Verdict] = {}
    todo: List[Tuple[int, Case, Dict[str, bytes], str]] = []

    for i, case in enumerate(cases):
        if case.test_set not in defaults:
            defaults[case.test_set] = {plugin.format: plugin for plugin in find_plugins(read_set(case.test_set))}
        target = defaults[case.test_set].get(case.target_format)
        if target is None:
            raise ValueError(f"'{case.test_set.name}' has no {case.target_format} plugin.")
        given = case.get_given()
        key = _case_key(target, given) + (":converter" if case.convert_device is not None else "")
        saved = None if recheck else _read_cached(workspace, cache.get(key), case.target_format)
        if saved is not None:
            verdicts[i] = _judge_parts(case.source, _payload(given, case.target_format),
                                       _payload(saved.streams, case.target_format),
                                       _payload(target.streams, case.target_format))
            verdicts[i].path = workspace / cache[key]["set"]
            logging.info(f"{target.name} ({case.target_format}, {case.label}) {verdicts[i].describe()} "
                         "[checked before]")
        else:
            todo.append((i, case, given, key))

    if todo:
        path = _write_batch(workspace, todo, defaults)
        harness.controller.step(f"Checking {len(todo)} converted states in Live")
        harness.open_set(path)
        harness.live.save(force=True)
        saved_plugins = {plugin.track: plugin for plugin in find_plugins(read_set(path))}
        for i, case, given, key in todo:
            target = defaults[case.test_set][case.target_format]
            saved = saved_plugins.get(_track_name(i, case))
            if saved is None:
                raise ValueError(f"The plugin on track '{_track_name(i, case)}' of '{path.name}' is missing.")
            verdicts[i] = _judge_parts(case.source, _payload(given, case.target_format),
                                       _payload(saved.streams, case.target_format),
                                       _payload(target.streams, case.target_format))
            verdicts[i].path = path
            cache[key] = {"set": str(path.relative_to(workspace)), "track": _track_name(i, case)}
            logging.info(f"{target.name} ({case.target_format}, {case.label}) {verdicts[i].describe()}")
        _write_json(cache_path, cache)
    return [verdicts[i] for i in range(len(cases))]


def _write_batch(workspace: Path, todo: List[Tuple[int, "Case", Dict[str, bytes], str]],
                 defaults: Dict[Path, Dict[PluginFormat, Any]]) -> Path:
    """Writes a set with a track for each check: a copy of the target plugin's track with the converted state."""
    from abletools.harness.session import make_project_folder
    folder = workspace / VERIFY_FOLDER
    make_project_folder(folder)
    names = sorted({case.test_set.stem for _, case, _, _ in todo})
    path = folder / f"{time.strftime('%Y-%m-%d %H-%M-%S')} {', '.join(names)[:60]}.als"

    root = read_set(todo[0][1].test_set)
    originals = get_tracks(root)
    sources = {test_set: read_set(test_set) for test_set in {case.test_set for _, case, _, _ in todo}}
    for i, case, given, _ in todo:
        if case.convert_device is not None:
            set_track_name(_add_converted_track(root, case), _track_name(i, case))
            continue
        source_root = sources[case.test_set]
        target = next(plugin for plugin in find_plugins(source_root) if plugin.format == case.target_format)
        track = copy_track(root, get_track(target.element))
        set_track_name(track, _track_name(i, case))
        plugin = _get_plugin_on(root, track)
        for stream, data in given.items():
            set_stream(plugin, stream, data)
    # only the tracks that are checked are kept, so that Live only loads those plugins
    for track in originals:
        remove_track(root, track)
    write_set(path, root)
    return path


def _add_converted_track(root: etree._Element, case: Case) -> etree._Element:
    """Adds a copy of the VST2 plugin's track to a set, gives the plugin the case's VST2 state and converts it with the
    case's device converter. Returns the track."""
    assert case.convert_device is not None
    test_root = read_set(case.test_set)
    vst2 = next((plugin for plugin in find_plugins(test_root) if plugin.format == PluginFormat.VST2), None)
    if vst2 is not None:
        track = copy_track(root, get_track(vst2.element))
    else:
        # the VST2 plugin's device from another set (read only), in a copy of the target plugin's track
        other = next((plugin for plugin in find_plugins(read_set(case.vst2_set)) if plugin.format == PluginFormat.VST2
                      and plugin.info.get("unique_id") in (case.vst2_unique_id, None)),
                     None) if case.vst2_set is not None else None
        target = next((plugin for plugin in find_plugins(test_root) if plugin.format == case.target_format), None)
        if other is None or target is None:
            raise ValueError(f"No VST2 plugin to convert for '{case.test_set.name}'.")
        container = get_track(target.element)
        target_device = target.element.getparent().getparent()
        target_device.getparent().replace(target_device, deepcopy(other.element.getparent().getparent()))
        track = copy_track(root, container)
    plugin = _get_plugin_on(root, track)
    if plugin.format != PluginFormat.VST2:
        raise ValueError(f"The copied track of '{case.test_set.name}' has no VST2 plugin.")
    set_stream(plugin, "buffer", case.source.data)
    case.convert_device(plugin.element)
    return track


def _get_plugin_on(root: etree._Element, track: etree._Element) -> PluginState:
    plugin = next((plugin for plugin in find_plugins(root) if get_track(plugin.element) is track), None)
    if plugin is None:
        raise ValueError("The track has no plugin.")
    return plugin


def _track_name(index: int, case: "Case") -> str:
    return f"{index + 1} {case.label} {case.test_set.stem}"


def _case_key(target: Any, given: Dict[str, bytes]) -> str:
    """Identifies a check by the plugin and the exact data it is given."""
    digest = hashlib.sha1()
    digest.update(f"{target.format}|{target.device_id}|".encode())
    for stream in sorted(given):
        digest.update(stream.encode() + b"=" + hashlib.sha1(given[stream]).digest())
    return digest.hexdigest()


def _read_cached(workspace: Path, entry: Optional[Dict[str, str]], target_format: PluginFormat) -> Optional[Any]:
    """Returns the plugin that Live saved for a check that was done before, if its set is still there."""
    if not entry:
        return None
    path = workspace / entry.get("set", "")
    if not path.is_file():
        return None
    try:
        plugins = find_plugins(read_set(path))
    except Exception:
        return None
    return next((plugin for plugin in plugins if plugin.track == entry.get("track")
                 and plugin.format == target_format), None)


def _read_json(path: Optional[Path]) -> Dict[str, Any]:
    if path is None:
        return {}
    try:
        with open(path) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_json(path: Path, data: Dict[str, Any]):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        json.dump(data, f, indent=1)


def _payload(streams: Dict[str, bytes], target_format: PluginFormat) -> Dict[str, bytes]:
    """Returns the parts of a state that hold the plugin's settings: the VST3 processor and controller states, or the
    data values of an Audio Unit's ClassInfo other than Apple's parameter values ('data'), which the Audio Unit makes
    again from its settings."""
    if target_format != PluginFormat.AU:
        return {name: streams.get(name, b"") for name in ("processor", "controller", "buffer") if name in streams}
    class_info = state_formats.parse_class_info(streams.get("buffer", b""))
    if class_info is None:
        return {"buffer": streams.get("buffer", b"")}
    parts = {key: value for key, value in class_info.items() if isinstance(value, bytes) and key != "data"}
    if not any(parts.values()) and isinstance(class_info.get("data"), bytes):
        return {"data": class_info["data"]}
    return parts


def _judge_parts(source: SourceState, given: Dict[str, bytes], saved: Dict[str, bytes],
                 default: Dict[str, bytes]) -> Verdict:
    """Judges each part of a state the plugin was given (e.g. its processor and controller states) on its own: plugins
    fill in parts that they were given empty, e.g. from the other part."""
    verdicts: List[Verdict] = []
    for key, data in given.items():
        if not data:
            continue
        # plugins may save a part under another name than they were given it (e.g. Xpand!2's VST3 version is given
        # its processor state and saves it as its controller state), so compare with the saved part most like it
        filled = [name for name, value in saved.items() if value]
        target = key if saved.get(key) or not filled else max(filled, key=lambda name: _ratio(saved[name], data))
        verdicts.append(_judge(source, data, saved.get(target, b""), default.get(target, b"")))
    if not verdicts:
        return Verdict(source, "inconclusive", 1.0, 1.0)
    decided = [verdict for verdict in verdicts if verdict.outcome != "inconclusive"]
    if not decided:
        return verdicts[0]
    failed = [verdict for verdict in decided if not verdict.is_success]
    return failed[0] if failed else min(decided, key=lambda verdict: verdict.kept_similarity)


def _judge(source: SourceState, given: bytes, saved: bytes, default: bytes) -> Verdict:
    """Works out whether the plugin kept what it was given.

    For states that are XML (e.g. most JUCE plugins'), the settings are compared one by one: of the settings in which
    what the plugin was given differs from its default state, how many it saved as it was given. Plugins rewrite their
    state when they save it (newer versions add or rename settings), so the bytes alone aren't a good measure.
    Otherwise the bytes are compared.
    """
    given_settings, saved_settings, default_settings = (_read_settings(data) for data in (given, saved, default))
    if given_settings is None and saved_settings is not None and default_settings is not None and saved != given:
        # the plugin saved its state in another format than it was given (e.g. a newer version's), so what it was
        # given can't be compared with what it saved; but if its settings aren't the default ones, it read something
        moved = [key for key, value in saved_settings.items()
                 if "version" not in key.lower() and not _same(value, default_settings.get(key))]
        share = len(moved) / max(len(saved_settings), 1)
        return Verdict(source, "read" if moved else "reset", 0.0, 1.0 - share, format_changed=True, moved=moved)
    if given_settings is not None and saved_settings is not None and default_settings is not None:
        # settings that a newer version renamed or dropped, and version numbers, aren't settings the user chose
        common = [key for key in given_settings if key in default_settings and key in saved_settings
                  and "version" not in key.lower()]
        changed = [key for key in common if not _same(given_settings[key], default_settings[key])]
        if not changed:
            return Verdict(source, "inconclusive", 1.0, 1.0)
        kept = sum(1 for key in changed if _same(saved_settings.get(key), given_settings[key])) / len(changed)
        reset = sum(1 for key in changed if _same(saved_settings.get(key), default_settings.get(key))) / len(changed)
    else:
        given, saved, default = (_unpack(data) for data in (given, saved, default))
        if given == default:
            return Verdict(source, "inconclusive", 1.0, 1.0)
        kept, reset = _compare_positions(given, saved, default)
        if max(kept, reset) < 0.5:
            # the data isn't laid out the same way in all three (e.g. it got longer), so compare it as a whole
            kept, reset = _ratio(saved, given), _ratio(saved, default)
    if saved == given or (kept >= KEPT_SHARE and kept > reset):
        outcome = "kept"
    elif saved == default or reset >= kept:
        outcome = "reset"
    else:
        outcome = "changed"
    return Verdict(source, outcome, kept, reset)


def _read_settings(data: bytes) -> Optional[Dict[str, str]]:
    """Reads the settings in a state, if it is (or contains) XML or JSON, e.g. JUCE's binary XML or a ZIP archive with a
    JSON file in it (as Kilohearts plugins save). Returns None for other data."""
    archive = _read_zip(data)
    if archive is not None:
        settings: Dict[str, str] = {}
        for name, content in archive.items():
            found = _read_settings(content)
            if found is not None:
                settings.update({f"{name}:{key}": value for key, value in found.items()})
        return settings or None
    text_start = data.lstrip()[:1]
    if text_start in (b"{", b"["):
        try:
            return _flatten_json(json.loads(data.split(b"\x00")[0].decode("utf-8")))
        except (ValueError, UnicodeDecodeError):
            pass
    return _read_xml_settings(data)


def _read_zip(data: bytes) -> Optional[Dict[str, bytes]]:
    offset = data.find(b"PK\x03\x04", 0, 64)
    if offset == -1:
        return None
    try:
        with zipfile.ZipFile(io.BytesIO(data[offset:])) as archive:
            return {name: archive.read(name) for name in archive.namelist()}
    except (zipfile.BadZipFile, OSError, ValueError):
        return None


def _flatten_json(value: Any, path: str = "") -> Dict[str, str]:
    if isinstance(value, dict):
        flat: Dict[str, str] = {}
        for key, item in value.items():
            flat.update(_flatten_json(item, f"{path}/{key}"))
        return flat
    if isinstance(value, list):
        flat = {}
        for i, item in enumerate(value):
            flat.update(_flatten_json(item, f"{path}[{i}]"))
        return flat
    return {path: str(value)}


def _unpack(data: bytes) -> bytes:
    """Decompresses data that is made of zlib streams (e.g. Serum's), so that the settings are compared rather than
    their compressed bytes."""
    streams = state_formats.find_zlib_streams(data)
    if not streams:
        return data
    output = data[:streams[0][0]]
    for offset, size, _ in streams:
        output += zlib.decompress(data[offset:offset + size])
    return output + data[streams[-1][0] + streams[-1][1]:]


def _read_xml_settings(data: bytes) -> Optional[Dict[str, str]]:
    """Reads the attributes of every element of XML in some data (e.g. JUCE's binary XML), keyed by their paths."""
    start = data.find(b"<?xml")
    if start == -1:
        # XML without a declaration has to start near the beginning and be text, not just a '<' byte among numbers
        start = data.find(b"<", 0, 64)
        sample = data[start:start + 64] if start != -1 else b""
        if start == -1 or len(sample) < 8 or not sample[1:2].isalpha() or \
                sum(1 for byte in sample if 32 <= byte < 127 or byte in (9, 10, 13)) < 0.9 * len(sample):
            return None
    end = data.find(b"\x00", start)
    text = data[start:end if end != -1 else len(data)]
    try:
        root = etree.fromstring(text, parser=etree.XMLParser(recover=True, huge_tree=True))
    except etree.XMLSyntaxError:
        return None
    if root is None:
        return None
    settings: Dict[str, str] = {}
    for element in root.iter():
        if not isinstance(element.tag, str):
            continue
        path = root.getroottree().getpath(element)
        for key, value in element.attrib.items():
            settings[f"{path}@{key}"] = value
    return settings if settings else None


def _same(a: Optional[str], b: Optional[str]) -> bool:
    if a is None or b is None:
        return a == b
    if a == b:
        return True
    try:
        return abs(float(a) - float(b)) <= 1e-6 * max(1.0, abs(float(a)))
    except ValueError:
        return False


def _compare_positions(given: bytes, saved: bytes, default: bytes) -> tuple:
    """Of the bytes in which what the plugin was given differs from its default state, returns the share that the
    saved state has as given, and the share it has as in the default state. Most plugins without text states save
    their settings at fixed positions (e.g. one float per parameter), so this tells precisely what the plugin kept."""
    length = min(len(given), len(saved), len(default))
    positions = [i for i in range(length) if given[i] != default[i]]
    if not positions:
        return 0.0, 0.0
    kept = sum(1 for i in positions if saved[i] == given[i]) / len(positions)
    reset = sum(1 for i in positions if saved[i] == default[i]) / len(positions)
    return kept, reset


def _ratio(a: bytes, b: bytes) -> float:
    """How alike two pieces of data are, precisely for small data and roughly for big data."""
    if a == b:
        return 1.0
    if len(a) + len(b) > 400_000:
        return similarity(a, b)
    return difflib.SequenceMatcher(None, a, b, autojunk=False).ratio()
