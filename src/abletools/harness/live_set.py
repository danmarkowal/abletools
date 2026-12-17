"""Reads the plugins in a Live set and their saved states, and writes states back into a set.

Live keeps a plugin's state in different places depending on its format:
    - VST2: <PluginDevice>/PluginDesc/VstPluginInfo/Preset/VstPreset/Buffer
    - VST3: <PluginDevice>/PluginDesc/Vst3PluginInfo/Preset/Vst3Preset/ProcessorState and .../ControllerState
    - AU:   <AuPluginDevice>/PluginDesc/AuPluginInfo/Preset/AuPreset/Buffer (the Audio Unit's ClassInfo as a plist)

Each of these is called a stream here, so that states of all formats can be compared the same way.
"""
import os


from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence


from lxml import etree


from abletools.api.plugin import PluginFormat
from abletools.utils import project_utils
from abletools.utils.xml_converter import format_long_text_element


# the tags of the elements that are tracks, i.e. that have a name and a device chain
TRACK_TAGS = ("MidiTrack", "AudioTrack", "ReturnTrack",
              "GroupTrack", "MainTrack", "PreHearTrack")

# the names of the streams of each format, and the path of each stream below the plugin info element
STREAM_PATHS: Dict[PluginFormat, Dict[str, str]] = {
    PluginFormat.VST2: {"buffer": "Preset/VstPreset/Buffer"},
    PluginFormat.VST3: {"processor": "Preset/Vst3Preset/ProcessorState",
                        "controller": "Preset/Vst3Preset/ControllerState"},
    PluginFormat.AU: {"buffer": "Preset/AuPreset/Buffer"},
}

INFO_TAGS: Dict[PluginFormat, str] = {
    PluginFormat.VST2: "VstPluginInfo",
    PluginFormat.VST3: "Vst3PluginInfo",
    PluginFormat.AU: "AuPluginInfo",
}


@dataclass
class PluginState:
    """One plugin device in a Live set, with the state Live saved for it."""
    format: PluginFormat = field()
    # the name of the plugin, as Live shows it
    name: str = field()
    # the name of the track that the plugin is on
    track: str = field()
    # the position of the plugin among all plugins in the set, in document order
    index: int = field()
    # the id Live uses to find the plugin in its database, e.g. 'device:vst3:instr:<uuid>', if the set has one
    device_id: Optional[str] = field(default=None)
    # the saved data, by stream name (see STREAM_PATHS)
    streams: Dict[str, bytes] = field(default_factory=lambda: {})
    # what identifies the plugin and describes its data, e.g. the unique id and chunk type of a VST2 plugin
    info: Dict[str, Any] = field(default_factory=lambda: {})
    # the plugin info element (VstPluginInfo, Vst3PluginInfo or AuPluginInfo), so that the state can be changed
    element: Optional[etree._Element] = field(default=None, repr=False)

    @property
    def label(self) -> str:
        return f"{self.name} ({self.format}) on '{self.track}'"

    def get_size(self) -> int:
        return sum(len(data) for data in self.streams.values())

    def get_main_stream(self) -> str:
        """Returns the name of the stream that holds most of the data, e.g. 'controller' for VST3 plugins that only use that."""
        return max(self.streams, key=lambda name: len(self.streams[name]))


def read_set(path: Path) -> etree._Element:
    """Reads the XML of a Live set (.als), or of a set that was unpacked to XML."""
    return etree.fromstring(project_utils.read_project_file(path), parser=etree.XMLParser(huge_tree=True))


def write_set(path: Path, root: etree._Element):
    """Writes a Live set (.als) from its XML."""
    contents = etree.tostring(
        root, pretty_print=True, xml_declaration=True, encoding="UTF-8")
    project_utils.write_project_file(path, contents)


def find_plugins(root: etree._Element) -> List[PluginState]:
    """Returns every plugin device in a set, including the ones inside racks, in document order."""
    plugins: List[PluginState] = []
    for plugin_format, tag in INFO_TAGS.items():
        for info in root.iter(tag):
            plugins.append(_read_plugin(plugin_format, info))
    # iter() was called once per format, so put them back into document order
    order = {element: i for i, element in enumerate(root.iter(*INFO_TAGS.values()))}
    plugins.sort(key=lambda plugin: order[plugin.element])
    for i, plugin in enumerate(plugins):
        plugin.index = i
    return plugins


def read_plugins(path: Path) -> List[PluginState]:
    return find_plugins(read_set(path))


def find_set_files(path: Path, skip: Sequence[str] = ("Backup",)) -> List[Path]:
    """Returns the set files in a folder (including subfolders, but not backups), or the file itself if given a file.

    :param skip: The names of folders to leave out.
    """
    if path.is_file():
        return [path]
    found: List[Path] = []
    for folder, subfolders, files in os.walk(path):
        subfolders[:] = [name for name in subfolders if name not in skip]
        found += [Path(folder) / name for name in files
                  if name.endswith(project_utils.ABLETON_LIVE_PROJECT_SUFFIX)]
    return sorted(found)


def set_stream(plugin: PluginState, stream: str, data: bytes):
    """Replaces the data of one stream of a plugin, in its XML element too."""
    if plugin.element is None:
        raise ValueError(f"The XML of {plugin.label} is not available.")
    path = STREAM_PATHS[plugin.format].get(stream)
    if path is None:
        raise ValueError(
            f"{plugin.format} plugins don't have a '{stream}' stream.")
    element = plugin.element.find(path)
    if element is None:
        raise ValueError(f"{plugin.label} has no '{path}' element.")
    element.text = data.hex().upper() if len(data) > 0 else None
    format_long_text_element(element)
    plugin.streams[stream] = data


def get_track_name(element: etree._Element) -> str:
    """Returns the name of the track that an element is on."""
    track = next((ancestor for ancestor in element.iterancestors()
                  if ancestor.tag in TRACK_TAGS), None)
    if track is None:
        return "?"
    name = track.find("Name/EffectiveName")
    if name is None:
        name = track.find("Name/UserName")
    if name is not None and name.get("Value"):
        return name.get("Value", "")
    return track.tag.replace("Track", "")


def get_device(info: etree._Element) -> Optional[etree._Element]:
    """Returns the device element (PluginDevice or AuPluginDevice) of a plugin info element."""
    return next((ancestor for ancestor in info.iterancestors()
                 if ancestor.tag in ("PluginDevice", "AuPluginDevice")), None)


def _read_plugin(plugin_format: PluginFormat, info: etree._Element) -> PluginState:
    name_tag = "PlugName" if plugin_format == PluginFormat.VST2 else "Name"
    plugin = PluginState(plugin_format, _get_value(info, name_tag) or "?",
                         get_track_name(info), 0, element=info)

    device = get_device(info)
    if device is not None:
        device_id = device.find(
            "SourceContext/Value/BranchSourceContext/BranchDeviceId")
        if device_id is not None and device_id.get("Value"):
            plugin.device_id = device_id.get("Value")

    for stream, path in STREAM_PATHS[plugin_format].items():
        element = info.find(path)
        if element is not None:
            plugin.streams[stream] = _read_hex(element.text)

    if plugin_format == PluginFormat.VST2:
        preset = info.find("Preset/VstPreset")
        plugin.info = {
            "unique_id": _get_int(info, "UniqueId"),
            "path": _get_value(info, "Path"),
            "version": _get_value(info, "Version"),
            "vst_version": _get_value(info, "VstVersion"),
            "number_of_parameters": _get_int(info, "NumberOfParameters"),
            "number_of_programs": _get_int(info, "NumberOfPrograms"),
            "flags": _get_int(info, "Flags"),
        }
        if preset is not None:
            chunk_type = _get_int(preset, "Type")
            plugin.info.update({
                # e.g. 'FBCh' for a bank chunk, 'FxBk' for a bank of parameter values
                "chunk_type": fourcc(chunk_type) if chunk_type is not None else None,
                "program_number": _get_int(preset, "ProgramNumber"),
                "program_count": _get_int(preset, "ProgramCount"),
                "parameter_count": _get_int(preset, "ParameterCount"),
                "plugin_version": _get_int(preset, "PluginVersion"),
                "byte_order": _get_int(preset, "ByteOrder"),
            })
    elif plugin_format == PluginFormat.VST3:
        uid = info.find("Uid")
        if uid is not None:
            plugin.info["uid"] = tuple(_get_int(uid, f"Fields.{i}")
                                       for i in range(4))
        plugin.info["device_type"] = _get_int(info, "DeviceType")
    else:
        plugin.info = {
            "manufacturer": _get_value(info, "Manufacturer"),
            "component_type": _fourcc_value(info, "ComponentType"),
            "component_subtype": _fourcc_value(info, "ComponentSubType"),
            "component_manufacturer": _fourcc_value(info, "ComponentManufacturer"),
        }
    return plugin


def fourcc(value: int) -> str:
    """Turns a four character code stored as an integer, e.g. 1178747752, into its characters, e.g. 'FBCh'."""
    raw = (value & 0xFFFFFFFF).to_bytes(4, "big")
    if all(32 <= byte < 127 for byte in raw):
        return raw.decode("ascii")
    return f"0x{value & 0xFFFFFFFF:08X}"


def _fourcc_value(element: etree._Element, tag: str) -> Optional[str]:
    value = _get_int(element, tag)
    return fourcc(value) if value is not None else None


def _read_hex(text: Optional[str]) -> bytes:
    if text is None:
        return b""
    return bytes.fromhex("".join(text.split()))


def _get_value(element: etree._Element, tag: str) -> Optional[str]:
    found = element.find(tag)
    return found.get("Value") if found is not None else None


def _get_int(element: etree._Element, tag: str) -> Optional[int]:
    value = _get_value(element, tag)
    try:
        return int(value) if value is not None else None
    except ValueError:
        return None


# --- tracks ---

def get_tracks(root: etree._Element) -> List[etree._Element]:
    """Returns the audio and MIDI tracks of a set (not the return tracks)."""
    tracks = root.find("LiveSet/Tracks")
    return [track for track in tracks if track.tag in ("MidiTrack", "AudioTrack", "GroupTrack")] \
        if tracks is not None else []


def get_track(element: etree._Element) -> Optional[etree._Element]:
    """Returns the track that an element (e.g. a plugin) is on."""
    return next((ancestor for ancestor in element.iterancestors() if ancestor.tag in TRACK_TAGS), None)


def set_track_name(track: etree._Element, name: str):
    for tag in ("UserName", "EffectiveName"):
        element = track.find(f"Name/{tag}")
        if element is not None:
            element.set("Value", name)


def remove_track(root: etree._Element, track: etree._Element):
    parent = track.getparent()
    if parent is not None:
        parent.remove(track)


def duplicate_track(root: etree._Element, track: etree._Element) -> etree._Element:
    """Adds a copy of a track right after it and returns the copy."""
    return copy_track(root, track, after=track)


def copy_track(root: etree._Element, track: etree._Element, after: Optional[etree._Element] = None) -> etree._Element:
    """Adds a copy of a track (of this set or another one) to a set, after a track or after the last track.

    Live needs some ids to be unique in the whole set: those of tracks, and those of the things that can be automated,
    modulated or pointed to (AutomationTarget, ModulationTarget, Pointee, ...), which are counted up from the set's
    NextPointeeId. They are renumbered in the copy, and references to them inside the copy are updated. Sends to return
    tracks the set doesn't have are left out.
    """
    live_set = root.find("LiveSet")
    tracks = root.find("LiveSet/Tracks")
    if live_set is None or tracks is None:
        raise ValueError("The set has no tracks.")
    next_id_element = live_set.find("NextPointeeId")
    next_id = int(next_id_element.get("Value", "0")) if next_id_element is not None else 0
    used = [int(element.get("Id", "0")) for element in root.iter() if _is_pointee(element)]
    next_id = max([next_id] + [value + 1 for value in used])

    copy = deepcopy(track)
    renumbered: Dict[str, str] = {}
    for element in copy.iter():
        if _is_pointee(element):
            renumbered[element.get("Id", "")] = str(next_id)
            element.set("Id", str(next_id))
            next_id += 1
    # references to the renumbered ids, e.g. from automation envelopes
    for element in copy.iter("PointeeId"):
        if element.get("Value") in renumbered:
            element.set("Value", renumbered[element.get("Value", "")])
    if next_id_element is not None:
        next_id_element.set("Value", str(next_id))

    # a track has a send for each return track of its set: the ones this set has no return tracks for are dropped, as
    # Live calls the set corrupt otherwise
    returns = len([other for other in tracks if other.tag == "ReturnTrack"])
    sends = copy.find("DeviceChain/Mixer/Sends")
    if sends is not None:
        for holder in [holder for holder in sends if holder.tag == "TrackSendHolder"][returns:]:
            sends.remove(holder)

    track_ids = [int(other.get("Id", "0")) for other in tracks] + \
        [int(other.get("Id", "0")) for other in root.iter("ReturnTrack")]
    copy.set("Id", str(max(track_ids, default=0) + 1))
    if after is not None:
        after.addnext(copy)
    else:
        players = [other for other in tracks if other.tag != "ReturnTrack"]
        if players:
            players[-1].addnext(copy)
        else:
            tracks.insert(0, copy)
    return copy


def _is_pointee(element: etree._Element) -> bool:
    """Whether an element's Id is unique in the whole set (counted from NextPointeeId), rather than an index in a list:
    automation and modulation targets, pointees, and a MIDI track's ControllerTargets.0, .1, ..."""
    tag = element.tag
    return isinstance(tag, str) and element.get("Id") is not None and (
        tag.endswith("Target") or tag == "Pointee" or tag.startswith("ControllerTargets."))
