"""Tests for converting VST2 plugins to Audio Units, and for how the converter and plugin-usage show it."""
import struct
import unittest


from pathlib import Path
from unittest import mock




from abletools.api.plugin import PluginFormat
from abletools.plugins import audio_units, state_formats
from abletools.plugins.audio_units import AudioUnit, AudioUnitError, Vst2State, find_matching_au, make_class_info
from abletools.plugins.conversion import ConversionMode, ConversionOptions, PluginPlan, PluginStatus


TEST_PROJECTS = Path(__file__).parent.parent / "test-projects"


def _unit(name: str = "Plugin", vendor: str = "Vendor", subtype: int = 1234, path: str = "") -> AudioUnit:
    return AudioUnit(name, vendor, audio_units.code_to_int("aufx"), subtype, audio_units.code_to_int("Vndr"),
                     "audiofx", path)


def _class_info(**keys) -> dict:
    return {"type": audio_units.code_to_int("aufx"), "subtype": 1234, "manufacturer": audio_units.code_to_int("Vndr"),
            "version": 0, "name": "Default", **keys}


class MatchingTest(unittest.TestCase):
    def test_matches_by_subtype_then_by_name(self):
        units = [_unit("Dimension Expander", "Xfer Records", subtype=1),
                 _unit("LFOTool", "Xfer Records", subtype=1483105871)]
        self.assertEqual(find_matching_au(1483105871, "Something else", None, "", None, units).name, "LFOTool")
        # Live's VST2 name has no space, the Audio Unit's has one
        self.assertEqual(find_matching_au(99, "DimensionExpander", "Xfer Records", "audiofx", None, units).name,
                         "Dimension Expander")
        self.assertIsNone(find_matching_au(99, "DimensionExpander", "Other Vendor", "", None, units))
        self.assertIsNone(find_matching_au(99, "DimensionExpander", None, "instr", None, units))


class ClassInfoTest(unittest.TestCase):
    def test_juce_state_without_live_default_state(self):
        state = Vst2State(b"juce state", 1234)
        with mock.patch.object(audio_units, "get_default_state", return_value=None), \
                mock.patch.object(audio_units, "_find_state_key_in_code", return_value=audio_units.JUCE_KEY):
            class_info = state_formats.parse_class_info(make_class_info(_unit(), state))
        self.assertEqual(class_info["jucePluginState"], b"juce state")
        self.assertEqual((class_info["subtype"], class_info["version"]), (1234, 0))

    def test_default_state_is_kept_apart_from_the_state(self):
        default = _class_info(data=b"params", jucePluginState=b"default", version=0)
        with mock.patch.object(audio_units, "get_default_state", return_value=default):
            class_info = state_formats.parse_class_info(make_class_info(_unit(), Vst2State(b"new", 1234)))
        self.assertEqual((class_info["jucePluginState"], class_info["data"]), (b"new", b"params"))
        self.assertEqual(default["jucePluginState"], b"default")

    def test_vstdata_chunk(self):
        template = state_formats.build_fx_program_chunk(b"XffO", 1, " ", b"default chunk", 70)
        default = _class_info(vstdata=template, version=1, ProgramNumber=0)
        state = Vst2State(b"chunk", 1483105871, 1, b"FBCh")
        with mock.patch.object(audio_units, "get_default_state", return_value=default):
            class_info = state_formats.parse_class_info(make_class_info(_unit(), state))
        container = state_formats.parse_fx(class_info["vstdata"])
        self.assertEqual((container.kind, container.chunk, container.plugin_id), (b"FPCh", b"chunk", b"XffO"))
        self.assertEqual(class_info["version"], 1)

    def test_vstdata_parameters(self):
        template = state_formats.build_fx_program(b"XfDE", 1, "Init 1", [0.0, 0.0, 0.0])
        default = _class_info(vstdata=template, version=1, ProgramNumber=0)
        programs = b"".join(name.encode().ljust(28, b"\0") + struct.pack("<3f", *values)
                            for name, values in (("One", (1.0, 0.5, 0.0)), ("Two", (0.25, 0.0, 1.0))))
        state = Vst2State(programs, 1483097157, 1, b"FxBk", program_number=1, program_count=2, parameter_count=3)
        with mock.patch.object(audio_units, "get_default_state", return_value=default):
            class_info = state_formats.parse_class_info(make_class_info(_unit(), state))
        container = state_formats.parse_fx(class_info["vstdata"])
        self.assertEqual((container.kind, container.name, container.params), (b"FxCk", "Two", [0.25, 0.0, 1.0]))
        self.assertEqual((class_info["name"], class_info["ProgramNumber"]), ("Two", 1))

    def test_refuses_what_it_cant_convert(self):
        chunk_template = _class_info(vstdata=state_formats.build_fx_program_chunk(b"XffO", 1, " ", b"x"))
        cases = [
            # the Audio Unit expects a chunk, but the VST2 plugin saved parameter values
            (chunk_template, None, Vst2State(bytes(40), 1, chunk_type=b"FxBk", parameter_count=3)),
            # the VST3 SDK's Audio Unit wrapper
            (_class_info(**{"Processor State": b"x"}), None, Vst2State(b"x", 1)),
            # without Live's default state, only JUCE and FabFilter states can be made
            (None, audio_units.VSTDATA_KEY, Vst2State(b"x", 1)),
            (None, None, Vst2State(b"x", 1)),
        ]
        for default, key, state in cases:
            with mock.patch.object(audio_units, "get_default_state", return_value=default), \
                    mock.patch.object(audio_units, "_find_state_key_in_code", return_value=key):
                with self.assertRaises(AudioUnitError):
                    make_class_info(_unit(), state)


class AuDeviceTest(unittest.TestCase):
    def test_vst2_device_becomes_an_au_device(self):
        from abletools.plugins.au_converter import convert_to_au
        from abletools.plugins.conversion import read_project_xml
        source = TEST_PROJECTS / "lfotool" / "lfotool.als"
        if not source.exists():
            self.skipTest("no test set")
        root = read_project_xml(source)
        vst2_info = root.find(".//VstPluginInfo")
        live_au = root.find(".//AuPluginDevice")
        unit = _unit("LFOTool", "Xfer Records", subtype=1483105871)
        default = _class_info(vstdata=state_formats.build_fx_program_chunk(b"XffO", 1, " ", b"x", 70), version=1)
        with mock.patch.object(audio_units, "get_default_state", return_value=default):
            device = convert_to_au(vst2_info, unit)
        self.assertEqual(device.tag, "AuPluginDevice")
        self.assertEqual([child.tag for child in device], [child.tag for child in live_au])
        info = device.find("PluginDesc/AuPluginInfo")
        self.assertEqual([child.tag for child in info], [child.tag for child in live_au.find("PluginDesc/AuPluginInfo")])
        self.assertEqual([child.tag for child in info.find("Preset/AuPreset")],
                         [child.tag for child in live_au.find("PluginDesc/AuPluginInfo/Preset/AuPreset")])
        self.assertEqual(device.find(".//BranchDeviceId").get("Value"), unit.device_id)
        self.assertIn("plugin-au2", device.find(".//LocalFiltersJson").get("Value"))
        class_info = state_formats.parse_class_info(bytes.fromhex("".join(info.find("Preset/AuPreset/Buffer").text.split())))
        self.assertEqual(state_formats.parse_fx(class_info["vstdata"]).chunk,
                         bytes.fromhex("".join(vst2_info.find("Preset/VstPreset/Buffer").text.split())))
        # the set itself isn't changed
        self.assertIsNotNone(root.find(".//PluginDevice/PluginDesc/VstPluginInfo"))


class PlanTest(unittest.TestCase):
    def test_audio_units_are_used_without_vst3_versions(self):
        all_mode = ConversionOptions(ConversionMode.ALL)
        no_au = ConversionOptions(ConversionMode.ALL, allow_au=False)
        to_au = PluginPlan("DimensionExpander", au=_unit("Dimension Expander"))
        self.assertEqual((to_au.get_status(all_mode), to_au.get_target(all_mode)), (PluginStatus.CONVERT, PluginFormat.AU))
        self.assertEqual(to_au.get_target_name(all_mode), "Dimension Expander")
        self.assertEqual(to_au.get_status(no_au), PluginStatus.NO_REPLACEMENT)
        # a VST3 version always wins
        both = PluginPlan("X", vst3_name="X", au=_unit("X"))
        self.assertEqual(both.get_target(all_mode), PluginFormat.VST3)
        # an Audio Unit its state can't be converted for
        broken = PluginPlan("Y", au=_unit("Y"), au_error="nope")
        self.assertEqual(broken.get_status(all_mode), PluginStatus.ERROR)
        self.assertIn("nope", broken.get_error(all_mode))
        installed = PluginPlan("Y", installed=True, au=_unit("Y"), au_error="nope")
        self.assertEqual(installed.get_status(all_mode), PluginStatus.KEPT)
        self.assertEqual(installed.get_status(ConversionOptions()), PluginStatus.INSTALLED)


class InventoryTest(unittest.TestCase):
    def test_plugins_with_audio_units_are_convertible(self):
        from abletools.plugins.inventory import InventoryStatus, PluginUse, ProjectPlugins, take_inventory
        projects = [ProjectPlugins("/a.als", [PluginUse("DimensionExpander", PluginFormat.VST2, au_name="Dimension Expander"),
                                              PluginUse("Old Synth", PluginFormat.VST2)]),
                    ProjectPlugins("/b.als", [PluginUse("Dimension Expander", PluginFormat.AU, installed=True)])]
        inventory = take_inventory(projects, True)
        plugins = {plugin.name: plugin for plugin in inventory.plugins}
        self.assertEqual(plugins["Dimension Expander"].status, InventoryStatus.CONVERTIBLE)
        self.assertEqual(plugins["Dimension Expander"].converts_to, PluginFormat.AU)
        self.assertEqual(plugins["Dimension Expander"].get_all_projects(), {"/a.als", "/b.als"})
        self.assertEqual(plugins["Old Synth"].status, InventoryStatus.NEEDS_VERSION)


if __name__ == "__main__":
    unittest.main()
