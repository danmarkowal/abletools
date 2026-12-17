"""Converts VST2 plugins in a Live set to their Audio Unit versions (macOS only).

Live keeps VST2 and VST3 plugins in a <PluginDevice>, but Audio Units in an <AuPluginDevice> with the same contents
apart from the plugin's description (<AuPluginInfo> instead of <VstPluginInfo>) and the device id Live's browser knows
it by. So the whole device is replaced. The VST2 state goes into the Audio Unit's ClassInfo (see audio_units.py).
"""
import copy


from typing import List, Optional


from lxml import etree


from abletools.plugins.audio_units import AudioUnit, Vst2State, make_class_info
from abletools.utils.xml_converter import XMLConversionError, copy_tags, find_not_null, format_long_text_element, \
    get_tagged_value, make_tagged_value


# the tags of a <VstPluginInfo> that an <AuPluginInfo> has too, before the component's description
SAME_INFO_TAGS: List[str] = ["WinPosX", "WinPosY", "NumAudioInputs", "NumAudioOutputs", "IsPlaceholderDevice"]
# the tags of a <VstPreset> that an <AuPreset> has too, before the state
SAME_PRESET_TAGS: List[str] = ["OverwriteProtectionNumber", "MpeEnabled", "MpeSettings", "ParameterSettings", "IsOn",
                               "PowerMacroControlIndex", "PowerMacroMappingRange", "IsFolded", "StoredAllParameters",
                               "DeviceLomId", "DeviceViewLomId", "IsOnLomId", "ParametersListWrapperLomId"]


def get_plugin_device(vst2_info: etree.Element) -> etree.Element:
    """Returns the <PluginDevice> that a <VstPluginInfo> describes."""
    desc = vst2_info.getparent()
    device = desc.getparent() if desc is not None else None
    if desc is None or desc.tag != "PluginDesc" or device is None or device.tag != "PluginDevice":
        raise XMLConversionError("The VST2 plugin isn't in a <PluginDevice>.")
    return device


def read_vst2_state(vst2_info: etree.Element) -> Vst2State:
    """Reads the state of a VST2 plugin and what Live says about it from its <VstPluginInfo>."""
    preset = find_not_null(vst2_info, "Preset/VstPreset")
    buffer = find_not_null(preset, "Buffer")
    data = bytes.fromhex("".join((buffer.text or "").split()))
    if len(data) == 0:
        raise XMLConversionError("The VST2 plugin's data is empty.")
    unique_id = get_tagged_value(vst2_info, "UniqueId", int)
    chunk_type = _get_int(preset, "Type")
    return Vst2State(
        data=data, unique_id=unique_id, plugin_version=_get_int(preset, "PluginVersion") or 1,
        chunk_type=(chunk_type & 0xFFFFFFFF).to_bytes(4, "big") if chunk_type is not None else None,
        program_number=_get_int(preset, "ProgramNumber") or 0,
        program_count=_get_int(preset, "ProgramCount") or 1,
        parameter_count=_get_int(preset, "ParameterCount") or 0)


def convert_to_au(vst2_info: etree.Element, unit: AudioUnit, use_default_state: bool = True) -> etree.Element:
    """Returns an <AuPluginDevice> for the Audio Unit version of the VST2 plugin that a <VstPluginInfo> describes, to
    replace its <PluginDevice> with. Nothing in the set is changed.

    :raises XMLConversionError: If the VST2 plugin's data is missing tags, e.g. in sets made by older Live versions.
    :raises AudioUnitError: If its state can't be converted for the Audio Unit.
    :param use_default_state: See audio_units.check_convertible.
    """
    device = get_plugin_device(vst2_info)
    buffer = make_class_info(unit, read_vst2_state(vst2_info), use_default_state)

    au_device = copy.deepcopy(device)
    au_device.tag = "AuPluginDevice"
    desc = find_not_null(au_device, "PluginDesc")
    old_info = find_not_null(desc, "VstPluginInfo")
    desc.replace(old_info, _make_au_info(old_info, unit, buffer))

    for context in au_device.iter("BranchSourceContext"):
        device_id = context.find("BranchDeviceId")
        if device_id is not None:
            device_id.set("Value", unit.device_id)
        filters = context.find("LocalFiltersJson")
        if filters is not None and filters.get("Value"):
            filters.set("Value", filters.get("Value", "").replace('"plugin-vst"', '"plugin-au2"'))
    return au_device


def _make_au_info(vst2_info: etree.Element, unit: AudioUnit, buffer: bytes) -> etree.Element:
    # <AuPluginInfo Id="0">
    au_info = etree.Element("AuPluginInfo")
    au_info.set("Id", vst2_info.get("Id", "0"))
    copy_tags(vst2_info, au_info, SAME_INFO_TAGS, strict=False)
    for tag, value in (("ComponentType", unit.type), ("ComponentSubType", unit.subtype),
                       ("ComponentManufacturer", unit.manufacturer), ("ComponentFlags", 0)):
        au_info.append(make_tagged_value(tag, str(value)))
    au_info.append(make_tagged_value("Name", unit.name))
    au_info.append(make_tagged_value("Manufacturer", unit.vendor))

    vst2_preset = find_not_null(vst2_info, "Preset/VstPreset")
    au_preset = etree.Element("AuPreset")
    au_preset.set("Id", vst2_preset.get("Id", "0"))
    copy_tags(vst2_preset, au_preset, SAME_PRESET_TAGS)
    state = etree.SubElement(au_preset, "Buffer")
    state.text = buffer.hex().upper()
    format_long_text_element(state)
    etree.SubElement(au_preset, "PresetRef")
    name = vst2_preset.find("Name")
    au_preset.append(make_tagged_value("Name", name.get("Value", "") if name is not None else ""))
    for tag, value in (("Manufacturer", unit.manufacturer), ("SubType", unit.subtype), ("Type", unit.type)):
        au_preset.append(make_tagged_value(tag, str(value)))

    preset = etree.SubElement(au_info, "Preset")
    preset.append(au_preset)
    au_info.append(make_tagged_value("IsUnusable", "false"))
    return au_info


def _get_int(element: etree.Element, tag: str) -> Optional[int]:
    found = element.find(tag)
    if found is None or found.get("Value") is None:
        return None
    try:
        return int(found.get("Value", ""))
    except ValueError:
        return None
