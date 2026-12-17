"""Lists the installed VST2 plugins together with their VST3 and Audio Unit versions, and which of them need patches.

The VST2 plugin of each family is what the harness converts from. Its VST3 version is found the same way the converter
finds it. Its Audio Unit is found by its subtype (most vendors use the VST2 unique id as the Audio Unit subtype), or
by its name and vendor. Live only lists Audio Units if they are turned on in its settings, so the Audio Units that are
installed on the system are listed too, to tell the user what turning them on would allow.
"""
import re


from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


from abletools.api.patch import PluginPatch
from abletools.api.plugin import PluginFormat
from abletools.harness.live_set import PluginState
from abletools.plugins import audio_units
from abletools.plugins.audio_units import normalize_name
from abletools.plugins.live_db import LivePluginDB


# plugins whose VST3 (and AU) versions load VST2 states as they are, so they don't need patches
NATIVELY_COMPATIBLE: Dict[str, str] = {
    "serum": "Serum's VST3 version loads VST2 states as they are.",
    "serumfx": "SerumFX's VST3 version loads VST2 states as they are.",
    "serum 2": "Serum 2 loads Serum states in all formats.",
    "serum 2 fx": "Serum 2 FX loads Serum FX states in all formats.",
}


@dataclass
class PluginVariant:
    """One format of a plugin."""
    format: PluginFormat = field()
    name: str = field()
    vendor: str = field()
    # the id Live uses for the plugin, e.g. 'device:vst:audiofx:1483097157?n=DimensionExpander'
    device_id: str = field()
    # 'instr', 'audiofx' or 'midifx'
    category: str = field()
    path: str = field(default="")
    version: str = field(default="")
    # whether Live lists this plugin, i.e. it can be loaded in Live (Audio Units can be installed but turned off)
    in_live: bool = field(default=True)
    # the VST2 unique id, the VST3 uid or the Audio Unit's (type, subtype, manufacturer) codes
    ids: Any = field(default=None)


@dataclass
class PluginFamily:
    """A VST2 plugin and its versions in the other formats."""
    variants: Dict[PluginFormat, PluginVariant] = field()
    # the names of the patches that already convert this plugin
    patches: List[str] = field(default_factory=lambda: [])
    # why the plugin doesn't need a patch, if it doesn't
    compatible_reason: Optional[str] = field(default=None)

    @property
    def vst2(self) -> PluginVariant:
        return self.variants[PluginFormat.VST2]

    @property
    def name(self) -> str:
        return self.vst2.name

    @property
    def vendor(self) -> str:
        return next((variant.vendor for variant in self.variants.values() if variant.vendor), "")

    @property
    def is_instrument(self) -> bool:
        return self.vst2.category == "instr"

    @property
    def slug(self) -> str:
        return slugify(self.name)

    def get_formats(self) -> List[PluginFormat]:
        """Returns the formats this plugin is installed in, in the order VST2, VST3, AU."""
        return [plugin_format for plugin_format in PluginFormat if plugin_format in self.variants]

    def get_vst2_metadata(self) -> Dict[str, Any]:
        """Returns the metadata the converter gives patches (see PluginPatch), as far as the plugin database tells."""
        metadata: Dict[str, Any] = {
            "vst2_plugin_name": self.vst2.name,
            "vst2_plugin_id": self.vst2.ids,
            "plugin_vendor": self.vendor,
        }
        vst3 = self.variants.get(PluginFormat.VST3)
        if vst3 is not None:
            metadata.update({"vst3_plugin_name": vst3.name,
                            "vst3_plugin_id": vst3.ids, "vst3_plugin_version": vst3.version})
        return metadata


def build_catalog(db: LivePluginDB, patches: List[PluginPatch]) -> List[PluginFamily]:
    """Returns a family for every installed VST2 plugin, sorted by name."""
    vst3_rows = db.list_plugins("vst3")
    au_variants = list_audio_units(db)
    families = [_complete_family(_make_variant(PluginFormat.VST2, row), db, vst3_rows, au_variants, patches)
                for row in db.list_plugins("vst")]
    families.sort(key=lambda family: family.name.lower())
    return families


def family_from_state(state: PluginState, db: LivePluginDB, patches: List[PluginPatch]) -> PluginFamily:
    """Makes a family for a VST2 plugin in a set that isn't installed (e.g. an Intel-only plugin on Apple silicon), so
    that its other formats can be found."""
    unique_id = state.info.get("unique_id")
    _, category, _ = parse_device_id(state.device_id or "")
    device_id = state.device_id or f"device:vst:{category}:{unique_id}?n={state.name}"
    vst2 = PluginVariant(PluginFormat.VST2, state.name, "", device_id, category, state.info.get("path") or "",
                         str(state.info.get("version") or ""), in_live=False, ids=unique_id)
    return _complete_family(vst2, db, db.list_plugins("vst3"), list_audio_units(db), patches)


def _complete_family(vst2: PluginVariant, db: LivePluginDB, vst3_rows: List[Tuple[str, str, str, str, str, str]],
                     au_variants: List[PluginVariant], patches: List[PluginPatch]) -> PluginFamily:
    """Finds the VST3 and AU versions of a VST2 plugin, and the patches that convert it."""
    family = PluginFamily({PluginFormat.VST2: vst2})
    vst3_metadata = db.find_matching_vst3(
        vst2_device_id=vst2.device_id, vst2_plugin_name=vst2.name, vst2_plugin_path=Path(vst2.path) if vst2.path else None)
    if vst3_metadata is not None:
        vst3_row = next((row for row in vst3_rows
                         if row[1] == vst3_metadata.name and row[2] == vst3_metadata.vendor
                         and (_get_category(row[0]) == vst2.category or not vst2.category)), None)
        if vst3_row is not None:
            family.variants[PluginFormat.VST3] = _make_variant(PluginFormat.VST3, vst3_row)

    au = find_matching_au(vst2, au_variants)
    if au is not None:
        family.variants[PluginFormat.AU] = au

    metadata = family.get_vst2_metadata()
    family.patches = [patch.name for patch in patches if _safe_should_apply(patch, metadata)]
    family.compatible_reason = NATIVELY_COMPATIBLE.get(family.name.lower())
    return family


def list_audio_units(db: Optional[LivePluginDB] = None) -> List[PluginVariant]:
    """Returns the Audio Units that Live lists, and the ones installed on the system that it doesn't (because Audio
    Units are turned off in Live's settings)."""
    variants: Dict[str, PluginVariant] = {}
    if db is not None:
        for row in db.list_plugins("au"):
            variant = _make_variant(PluginFormat.AU, row)
            variants[variant.device_id] = variant

    for unit in audio_units.list_audio_units():
        variants.setdefault(unit.device_id, PluginVariant(
            PluginFormat.AU, unit.name, unit.vendor, unit.device_id, unit.category, unit.path, unit.version, False,
            (unit.type, unit.subtype, unit.manufacturer)))
    return list(variants.values())


def find_matching_au(vst2: PluginVariant, audio_units: List[PluginVariant]) -> Optional[PluginVariant]:
    """Finds the Audio Unit version of a VST2 plugin."""
    candidates = [au for au in audio_units if au.category == vst2.category or vst2.category == ""]
    # most vendors use the same four character code for the VST2 unique id and the Audio Unit subtype
    for au in candidates:
        if au.ids is not None and au.ids[1] == vst2.ids:
            return au

    name = normalize_name(vst2.name, vst2.vendor)
    stem = normalize_name(Path(vst2.path).stem, vst2.vendor) if vst2.path else None
    for au in candidates:
        same_vendor = normalize_name(au.vendor, "") == normalize_name(vst2.vendor, "") or not vst2.vendor
        au_name = normalize_name(au.name, au.vendor)
        au_stem = normalize_name(Path(au.path).stem, au.vendor) if au.path else None
        if same_vendor and (au_name == name or (stem is not None and au_stem == stem)):
            return au
    return None


def slugify(name: str) -> str:
    """Turns a plugin name into something that can be used in file and class names, e.g. 'kHs Haas' -> 'khs_haas'."""
    slug = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
    return slug or "plugin"


def parse_device_id(device_id: str) -> Tuple[str, str, str]:
    """Splits a device id like 'device:vst3:instr:<uuid>' into ('vst3', 'instr', '<uuid>')."""
    parts = device_id.split(":", 3)
    if len(parts) < 4:
        return ("", "", "")
    return (parts[1], parts[2], parts[3])


def _make_variant(plugin_format: PluginFormat, row: Tuple[str, str, str, str, str, str]) -> PluginVariant:
    device_id, name, vendor, version, path, _ = row
    _, category, rest = parse_device_id(device_id)
    ids: Any = None
    if plugin_format == PluginFormat.VST2:
        try:
            ids = int(rest.split("?")[0])
        except ValueError:
            ids = None
    elif plugin_format == PluginFormat.VST3:
        from abletools.plugins.live_db import _uuid_to_uid
        try:
            ids = _uuid_to_uid(rest)
        except ValueError:
            ids = None
    else:
        # 'device:au:audiofx:<manufacturer>:<subtype>:<type>'
        try:
            manufacturer, subtype, au_type = (int(value) for value in rest.split(":"))
            ids = (au_type, subtype, manufacturer)
        except ValueError:
            ids = None
    return PluginVariant(plugin_format, name, vendor, device_id, category, path, version, True, ids)


def _get_category(device_id: str) -> str:
    return parse_device_id(device_id)[1]


def _safe_should_apply(patch: PluginPatch, metadata: Dict[str, Any]) -> bool:
    try:
        return bool(patch.should_apply(metadata))
    except Exception:
        return False
