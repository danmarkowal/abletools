"""Finds the Audio Units installed on a Mac, and makes the state that Live saves for an Audio Unit from VST2 data.

Live 12's plugin database doesn't list Audio Units, so they are read from the installed components instead.

Live saves the state of an Audio Unit as the plugin's ClassInfo property list. Besides the keys every Audio Unit has
(type, subtype, manufacturer, version, name, and often 'data' with parameter values), it holds the plugin's own state
under a key that depends on what the plugin is built with. These are the ones whose VST2 states the Audio Units were
seen (in Live) to read:

- 'jucePluginState' (JUCE plugins, e.g. ValhallaRoom, Infiltrator, Portal): the VST2 chunk, as it is.
- 'FabFilterPluginState' (FabFilter): the VST2 chunk, as it is.
- 'vstdata' (VST2 plugins wrapped as Audio Units, e.g. Xfer's LFOTool and Dimension Expander): an .fxp file with the
  VST2 chunk ('FPCh'), or with the parameter values for plugins without chunks ('FxCk').

Plugins built with the VST3 SDK's Audio Unit wrapper keep 'Processor State' and 'Controller State' instead, but their
Audio Units weren't seen to read converted VST2 states (AIR Xpand!2 resets), so they aren't converted.

The other keys are taken from the default state Live saves for an Audio Unit the first time it loads it (in its
cache), so that they are what the plugin expects (e.g. Xfer's Audio Units use version 1 where others use 0). Without
it, only JUCE and FabFilter Audio Units can be converted, as their states are always laid out the same way.
"""
import functools
import mmap
import platform
import plistlib
import re
import struct


from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


from abletools.plugins import state_formats


AU_FOLDERS = [Path("/Library/Audio/Plug-Ins/Components"),
              Path.home() / "Library/Audio/Plug-Ins/Components"]
# where Live keeps the default state of each Audio Unit it has loaded, as '<vendor>/<name>/Default.aupreset'
LIVE_AU_PRESETS = Path.home() / "Library/Caches/Ableton/Presets/AudioUnits"

# Audio Unit types and the category Live gives them in device ids: instruments, effects, effects that take MIDI,
# MIDI effects
AU_CATEGORIES = {"aumu": "instr", "aufx": "audiofx", "aumf": "audiofx", "aumi": "midifx"}

# the keys an Audio Unit's ClassInfo keeps the plugin's own state in (see the module's docstring)
JUCE_KEY = "jucePluginState"
FABFILTER_KEY = "FabFilterPluginState"
VSTDATA_KEY = "vstdata"
VST3_WRAPPER_KEY = "Processor State"
STATE_KEYS = (JUCE_KEY, FABFILTER_KEY, VSTDATA_KEY, VST3_WRAPPER_KEY)
# the state keys whose layout is always the same, so that a ClassInfo can be made without Live's default state
BUILDABLE_KEYS = (JUCE_KEY, FABFILTER_KEY)


class AudioUnitError(Exception):
    pass


@dataclass(frozen=True)
class AudioUnit:
    name: str = field()
    vendor: str = field()
    # the component's four character codes as integers, e.g. 'aufx'
    type: int = field()
    subtype: int = field()
    manufacturer: int = field()
    # 'instr', 'audiofx' or 'midifx'
    category: str = field()
    # the .component bundle
    path: str = field(default="")
    version: str = field(default="")

    @property
    def device_id(self) -> str:
        """The id Live gives the plugin, e.g. 'device:au:audiofx:1481000274:1483105871:1635085670'."""
        return f"device:au:{self.category}:{self.manufacturer}:{self.subtype}:{self.type}"


@dataclass
class Vst2State:
    """The state of a VST2 plugin as Live saves it, and what Live says about it."""
    # the chunk, or for plugins without chunks, the programs as 28-byte names followed by little-endian float32
    # parameter values
    data: bytes = field()
    unique_id: int = field()
    plugin_version: int = field(default=1)
    # 'FBCh' or 'FPCh' if the data is a chunk, 'FxBk' or 'FxCk' if it is parameter values
    chunk_type: Optional[bytes] = field(default=None)
    program_number: int = field(default=0)
    program_count: int = field(default=1)
    parameter_count: int = field(default=0)

    @property
    def has_chunk(self) -> bool:
        return self.chunk_type not in (state_formats.FX_BANK, state_formats.FX_PROGRAM)


def list_audio_units() -> List[AudioUnit]:
    """Returns the Audio Units installed on this Mac (none on other systems)."""
    return list(_list_audio_units())


@functools.lru_cache(maxsize=1)
def _list_audio_units() -> Tuple[AudioUnit, ...]:
    if platform.system() != "Darwin":
        return ()
    units: Dict[str, AudioUnit] = {}
    for folder in AU_FOLDERS:
        if not folder.is_dir():
            continue
        for bundle in sorted(folder.glob("*.component")):
            for unit in read_component(bundle):
                units.setdefault(unit.device_id, unit)
    return tuple(units.values())


def find_audio_unit(au_type: int, subtype: int, manufacturer: int) -> Optional[AudioUnit]:
    """Returns the installed Audio Unit with these component codes, if there is one."""
    return next((unit for unit in _list_audio_units()
                 if (unit.type, unit.subtype, unit.manufacturer) == (au_type, subtype, manufacturer)), None)


def find_matching_au(unique_id: Optional[int], name: str, vendor: Optional[str] = None, category: str = "",
                     path: Optional[str] = None, audio_units: Optional[List[AudioUnit]] = None) -> Optional[AudioUnit]:
    """Finds the Audio Unit version of a VST2 plugin.

    Most vendors use the VST2 unique id as the Audio Unit's subtype. Otherwise the plugin is matched by its name (and
    its vendor, if known), e.g. 'DimensionExpander' and Xfer Records' 'Dimension Expander'.

    :param category: 'instr', 'audiofx' or 'midifx' (from the VST2 plugin's device id), or '' if unknown.
    :param path: Where the VST2 plugin is installed, whose file name is often the Audio Unit's.
    """
    units = audio_units if audio_units is not None else list_audio_units()
    candidates = [unit for unit in units if not category or unit.category == category]
    if unique_id is not None:
        for unit in candidates:
            if unit.subtype == unique_id:
                return unit

    vendor = vendor or ""
    wanted = {normalize_name(name, vendor)}
    if path:
        wanted.add(normalize_name(Path(path).stem, vendor))
    wanted.discard("")
    for unit in candidates:
        if vendor and normalize_name(unit.vendor, "") != normalize_name(vendor, ""):
            continue
        names = {normalize_name(unit.name, unit.vendor)}
        if unit.path:
            names.add(normalize_name(Path(unit.path).stem, unit.vendor))
        if names & wanted:
            return unit
    return None


def normalize_name(name: str, vendor: str) -> str:
    """Makes plugin names comparable across formats, e.g. 'FabFilter Pro-C 2' and 'Pro-C 2' both become 'proc2'."""
    name = name.lower()
    vendor = vendor.lower()
    if vendor and name.startswith(vendor):
        name = name[len(vendor):]
    name = re.sub(r"\b(x64|x86_64|au|vst3?|aax|64|stereo)\b", "", name)
    return re.sub(r"[^a-z0-9]", "", name)


# --- states ---

def get_default_state(unit: AudioUnit) -> Optional[Dict[str, Any]]:
    """Returns the default ClassInfo that Live saved for an Audio Unit when it first loaded it, if it has. Don't change
    it: it is shared."""
    return _read_default_state(str(LIVE_AU_PRESETS / unit.vendor / unit.name / "Default.aupreset"))


@functools.lru_cache(maxsize=256)
def _read_default_state(path: str) -> Optional[Dict[str, Any]]:
    try:
        return state_formats.parse_class_info(Path(path).read_bytes())
    except OSError:
        return None


def get_state_key(unit: AudioUnit, default_state: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """Returns the ClassInfo key that an Audio Unit keeps its own state in (one of STATE_KEYS), or None if it can't be
    told. Live's default state of the plugin tells; without it, the plugin's code is searched for the key's name."""
    if default_state is not None:
        for key in STATE_KEYS:
            if key in default_state:
                return key
        return None
    return _find_state_key_in_code(unit.path)


@functools.lru_cache(maxsize=256)
def _find_state_key_in_code(bundle: str) -> Optional[str]:
    if not bundle:
        return None
    folder = Path(bundle) / "Contents" / "MacOS"
    for binary in sorted(folder.glob("*")) if folder.is_dir() else []:
        try:
            with open(binary, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as data:
                # the VST3 SDK's Audio Unit wrapper mentions 'vstdata' too, so it is looked for first
                for key in (JUCE_KEY, FABFILTER_KEY, VST3_WRAPPER_KEY, VSTDATA_KEY):
                    if data.find(key.encode()) != -1:
                        return key
        except (OSError, ValueError):
            continue
    return None


def check_convertible(unit: AudioUnit, state: Optional[Vst2State] = None, use_default_state: bool = True) -> None:
    """Raises AudioUnitError if VST2 states can't be converted for an Audio Unit (or, if given, this state).

    :param use_default_state: Whether to use the default state Live saved for the Audio Unit, if there is one (only
        turned off to check that conversions work without it).
    """
    default_state = get_default_state(unit) if use_default_state else None
    key = get_state_key(unit, default_state)
    if key is None:
        if default_state is None:
            raise AudioUnitError(f"can't tell how its Audio Unit saves its settings: load '{unit.name}' (AU) in Live "
                                 "once, so that Live saves its default state, then try again")
        raise AudioUnitError("its Audio Unit saves its settings in a way abletools doesn't know")
    if key == VST3_WRAPPER_KEY:
        raise AudioUnitError("its Audio Unit is built with the VST3 SDK, whose Audio Units don't read VST2 states")
    if default_state is None and key not in BUILDABLE_KEYS:
        raise AudioUnitError(f"load '{unit.name}' (AU) in Live once, so that Live saves its default state, which "
                             "abletools needs to convert to it, then try again")
    if key == VSTDATA_KEY and default_state is not None:
        container = state_formats.parse_fx(default_state[VSTDATA_KEY])
        if container is None:
            raise AudioUnitError("its Audio Unit's 'vstdata' isn't an .fxp file")
        if state is not None:
            takes_chunk = container.kind in (state_formats.FX_PROGRAM_CHUNK, state_formats.FX_BANK_CHUNK)
            if takes_chunk != state.has_chunk:
                raise AudioUnitError("its Audio Unit expects " + ("a chunk" if takes_chunk else "parameter values") +
                                     " but the VST2 plugin saved " + ("a chunk" if state.has_chunk else
                                                                      "parameter values"))
            if not state.has_chunk and _read_programs(state) is None:
                raise AudioUnitError("the VST2 parameter values aren't laid out as expected")


def make_class_info(unit: AudioUnit, state: Vst2State, use_default_state: bool = True) -> bytes:
    """Makes the ClassInfo (as an XML property list) that the Audio Unit version of a VST2 plugin reads the VST2 state
    from. Raises AudioUnitError if it can't be made (see check_convertible)."""
    check_convertible(unit, state, use_default_state)
    default_state = get_default_state(unit) if use_default_state else None
    key = get_state_key(unit, default_state)
    if default_state is None:
        # only for JUCE and FabFilter (see BUILDABLE_KEYS): the keys Apple's Audio Unit code checks, and the state
        class_info: Dict[str, Any] = {"type": unit.type, "subtype": unit.subtype, "manufacturer": unit.manufacturer,
                                      "version": 0, "name": "Default"}
    else:
        class_info = dict(default_state)

    if key in (JUCE_KEY, FABFILTER_KEY):
        class_info[key] = state.data
    elif state.has_chunk:
        container = state_formats.parse_fx(class_info[VSTDATA_KEY])
        assert container is not None
        if container.kind == state_formats.FX_PROGRAM_CHUNK:
            class_info[VSTDATA_KEY] = state_formats.build_fx_program_chunk(
                _fx_id(state.unique_id), state.plugin_version, container.name, state.data, max(container.count, 1))
        else:
            class_info[VSTDATA_KEY] = state_formats.build_fx_bank_chunk(
                _fx_id(state.unique_id), state.plugin_version, state.data, max(container.count, 1),
                container.current_program, container.version)
    else:
        programs = _read_programs(state)
        assert programs is not None
        number = min(max(state.program_number, 0), len(programs) - 1)
        name, values = programs[number]
        class_info[VSTDATA_KEY] = state_formats.build_fx_program(_fx_id(state.unique_id), state.plugin_version, name,
                                                                 values)
        if "name" in class_info:
            class_info["name"] = name
        if "ProgramNumber" in class_info:
            class_info["ProgramNumber"] = number
    return state_formats.build_class_info(class_info)


def _read_programs(state: Vst2State) -> Optional[List[Tuple[str, List[float]]]]:
    return state_formats.read_parameter_bank(state.data, state.program_count, state.parameter_count)


def _fx_id(unique_id: int) -> bytes:
    return struct.pack(">i", unique_id) if unique_id < 0 else struct.pack(">I", unique_id & 0xFFFFFFFF)


# --- components ---

def read_component(bundle: Path) -> List[AudioUnit]:
    """Reads the Audio Units that a .component bundle contains from its Info.plist (or, for old components, from the
    'thng' resources in its resource file)."""
    try:
        with open(bundle / "Contents" / "Info.plist", "rb") as f:
            info = plistlib.load(f)
    except Exception:
        return []
    components = info.get("AudioComponents") or []
    if not components:
        for resources in sorted((bundle / "Contents" / "Resources").glob("*.rsrc")):
            components += _read_thng_resources(resources)
    units: List[AudioUnit] = []
    for component in components:
        try:
            au_type, subtype, manufacturer = (code_to_int(component[key])
                                              for key in ("type", "subtype", "manufacturer"))
        except (KeyError, ValueError):
            continue
        category = AU_CATEGORIES.get(str(component.get("type", "")), "")
        if not category:
            # e.g. the view components ('auvw') of old Audio Units, which aren't plugins
            continue
        # Audio Unit names are '<vendor>: <name>'
        full_name = str(component.get("name", bundle.stem))
        vendor, _, name = full_name.partition(": ")
        if not name:
            vendor, name = "", full_name
        units.append(AudioUnit(name.strip(), vendor.strip(), au_type, subtype, manufacturer, category, str(bundle),
                               str(component.get("version", ""))))
    return units


def _read_thng_resources(path: Path) -> List[Dict[str, Any]]:
    """Reads the component descriptions ('thng' resources) of an old Audio Unit from a classic resource file, in the
    format of the AudioComponents entries of newer components' Info.plist."""
    try:
        data = path.read_bytes()
        data_offset, map_offset = struct.unpack_from(">II", data, 0)
        type_list = map_offset + struct.unpack_from(">H", data, map_offset + 24)[0]
        resources: Dict[bytes, Dict[int, bytes]] = {}
        (type_count,) = struct.unpack_from(">H", data, type_list)
        for i in range(type_count + 1):
            kind, count, refs = struct.unpack_from(">4sHH", data, type_list + 2 + 8 * i)
            for j in range(count + 1):
                entry = type_list + refs + 12 * j
                resource_id = struct.unpack_from(">h", data, entry)[0]
                offset = data_offset + (struct.unpack_from(">I", data, entry + 4)[0] & 0xFFFFFF)
                (length,) = struct.unpack_from(">I", data, offset)
                resources.setdefault(kind, {})[resource_id] = data[offset + 4:offset + 4 + length]
    except (OSError, struct.error):
        return []

    components: List[Dict[str, Any]] = []
    for thng in resources.get(b"thng", {}).values():
        if len(thng) < 32:
            continue
        au_type, subtype, manufacturer = (thng[i:i + 4].decode("latin-1") for i in (0, 4, 8))
        # after the description (20 bytes) and the code's resource (6 bytes) comes the name's resource
        name_kind, name_id = struct.unpack_from(">4sh", thng, 26)
        raw = resources.get(name_kind, {}).get(name_id, b"")
        name = raw[1:1 + raw[0]].decode("mac_roman") if raw else path.stem
        components.append({"type": au_type, "subtype": subtype, "manufacturer": manufacturer, "name": name})
    return components


def code_to_int(code: Any) -> int:
    """Turns a four character code like 'aufx' into the integer Live uses for it."""
    if isinstance(code, int):
        return code
    raw = str(code).encode("latin-1")
    if len(raw) != 4:
        raise ValueError(f"'{code}' is not a four character code.")
    return int.from_bytes(raw, "big")
