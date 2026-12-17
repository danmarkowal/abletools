"""Tests for the parts of the harness that don't need Live: the analysis of plugin states, the patches it writes, the
containers plugin states come in and the pause/stop control files.

Run with: python -m unittest discover tests
"""
import os
import plistlib
import struct
import tempfile
import types
import unittest
import zlib


from pathlib import Path
from typing import Any, Dict


from abletools.api.plugin import PluginFormat
from abletools.plugins import state_formats
from abletools.harness.analysis import compare, make_converter, relate, split_vst2_wrapper
from abletools.harness.live_set import PluginState
from abletools.harness.patchgen import plan_patch


UNIQUE_ID = 1347572812


def make_state(plugin_format: PluginFormat, streams: Dict[str, bytes]) -> PluginState:
    return PluginState(plugin_format, "Test Plugin", "1-Test", 0, streams=streams, info={"unique_id": UNIQUE_ID})


def vst2(data: bytes) -> PluginState:
    return make_state(PluginFormat.VST2, {"buffer": data})


def vst3(processor: bytes, controller: bytes = b"") -> PluginState:
    return make_state(PluginFormat.VST3, {"processor": processor, "controller": controller})


def load_patch(code: str) -> Any:
    module = types.ModuleType("generated_patch")
    exec(compile(code, "generated_patch", "exec"), module.__dict__)
    return next(value() for name, value in module.__dict__.items()
                if isinstance(value, type) and name.endswith("Patch") and name != "PluginPatch")


class RelateTest(unittest.TestCase):
    def setUp(self):
        self.payload = os.urandom(3000)

    def test_identical(self):
        relation = relate(self.payload, self.payload, "processor")
        self.assertTrue(relation.is_identity)

    def test_header_with_size_is_added(self):
        # what Kilohearts' VST3 plugins do
        target = struct.pack("<II", 1, len(self.payload)) + self.payload
        relation = relate(self.payload, target, "processor")
        self.assertTrue(relation.exact)
        kinds = [(f.kind, f.format, f.measures) for f in relation.target_header.fields]
        self.assertEqual(kinds, [("constant", "", ""), ("size", "<I", "payload")])
        other = os.urandom(123)
        self.assertEqual(relation.apply(other), struct.pack("<II", 1, 123) + other)

    def test_header_with_sizes_is_stripped(self):
        source = struct.pack("<QQ", len(self.payload), len(self.payload)) + self.payload
        relation = relate(source, self.payload, "processor")
        self.assertTrue(relation.exact)
        self.assertEqual(relation.source_header.length, 16)
        with self.assertRaises(ValueError):
            # the sizes in the header don't match the data
            relation.apply(struct.pack("<QQ", 5, 5) + os.urandom(100))

    def test_size_of_following_bytes(self):
        target = b"VstW" + struct.pack(">iii", 8, 1, 0) + \
            state_formats.build_fx_bank_chunk(b"PRTL", 1, self.payload)
        relation = relate(self.payload, target, "processor")
        self.assertTrue(relation.exact)
        other = os.urandom(500)
        built = relation.apply(other)
        container = state_formats.parse_fx(built, 16)
        self.assertIsNotNone(container)
        self.assertEqual(container.chunk, other)

    def test_juce_private_data_is_optional(self):
        footer = bytes(8) + b"JUCEPrivateData" + b"\x00\x01\x01Bypass\x00\x01\x01\x03" + \
            struct.pack("<q", 29) + b"JUCEPrivateData"
        comparison = compare(vst2(self.payload), vst3(self.payload + footer))
        self.assertTrue(comparison.relation.only_adds_juce_private_data)
        self.assertEqual(plan_patch(comparison, "Test Plugin").outcome, "none")

    def test_states_that_differ_in_content_get_no_patch(self):
        # e.g. Serum: two compressed streams of which only the second is the same
        shared = os.urandom(3000)
        comparison = compare(vst2(os.urandom(3200) + shared), vst3(os.urandom(3400) + shared))
        self.assertFalse(comparison.relation.is_plausible)
        self.assertEqual(plan_patch(comparison, "Test Plugin").outcome, "unknown")

    def test_nothing_in_common(self):
        comparison = compare(vst2(os.urandom(2000)), vst3(os.urandom(2000)))
        self.assertEqual(comparison.relations, [])
        self.assertEqual(plan_patch(comparison, "Test Plugin").outcome, "unknown")


class TextInWrapperTest(unittest.TestCase):
    def test_variable_length_settings_get_no_fixed_patch(self):
        # like FabFilter: the VST2 data ends with a block holding the preset name, which VST3 keeps elsewhere
        shared = os.urandom(1400)
        source = shared + b"FQ3p\x03\x00\x00\x00\x0f\x00\x00\x00Default Setting\xff\xff\xff\xff"
        target = shared + b"FFpr\x01\x00\x00\x00\x00\x00\x00"
        plan = plan_patch(compare(vst2(source), vst3(target)), "Test Plugin")
        self.assertEqual(plan.outcome, "unknown")
        self.assertIn("Default Setting", plan.reason)


class JudgeTest(unittest.TestCase):
    def juce_state(self, attributes: str) -> bytes:
        text = f'<?xml version="1.0" encoding="UTF-8"?> <Reverb {attributes}/>'.encode() + b"\x00"
        return b"VC2!" + struct.pack("<I", len(text)) + text

    def test_xml_settings_are_compared_one_by_one(self):
        from abletools.harness.verify import SourceState, _judge
        source = SourceState(b"", "test")
        default = self.juce_state('pluginVersion="2.0" mix="1.0" size="0.5" width="805"')
        given = self.juce_state('pluginVersion="1.6" mix="0.0" size="0.5" width="735" OldName="1"')
        # a newer version rewrote the state: new version number, no OldName, but the user's settings are there
        kept = self.juce_state('pluginVersion="2.0" mix="0.0" size="0.5" width="735" NewName="0"')
        self.assertEqual(_judge(source, given, kept, default).outcome, "kept")
        self.assertEqual(_judge(source, given, default, default).outcome, "reset")
        self.assertEqual(_judge(source, default, default, default).outcome, "inconclusive")

    def test_binary_settings_are_compared_by_position(self):
        from abletools.harness.verify import SourceState, _judge
        source = SourceState(b"", "test")
        default = struct.pack("<8f", *[0.5] * 8)
        given = struct.pack("<8f", 0.1, 0.5, 0.9, 0.5, 0.5, 0.2, 0.5, 0.5)
        # nearly the default state, so comparing the bytes as a whole can't tell the difference
        self.assertEqual(_judge(source, given, given, default).outcome, "kept")
        self.assertEqual(_judge(source, given, default, default).outcome, "reset")

    def test_parts_may_be_saved_under_another_name(self):
        from abletools.harness.verify import SourceState, _judge_parts
        source = SourceState(b"", "test")
        default, state = os.urandom(300), os.urandom(300)
        # like Xpand!2's VST3 version: given a processor state, it saves it as its controller state
        verdict = _judge_parts(source, {"processor": state, "controller": b""},
                               {"processor": b"", "controller": state}, {"processor": b"", "controller": default})
        self.assertEqual(verdict.outcome, "kept")

    def test_bytes_are_compared_otherwise(self):
        from abletools.harness.verify import SourceState, _judge
        source = SourceState(b"", "test")
        default, given = os.urandom(500), os.urandom(500)
        self.assertEqual(_judge(source, given, given, default).outcome, "kept")
        self.assertEqual(_judge(source, given, default, default).outcome, "reset")


class Vst2WrapperTest(unittest.TestCase):
    def test_split(self):
        component, controller = os.urandom(300), os.urandom(200)
        data = struct.pack("<qq", 300, 200) + component + controller
        self.assertEqual(split_vst2_wrapper(data), (component, controller))
        self.assertIsNone(split_vst2_wrapper(data + b"x"))

    def test_patch_fills_both_streams(self):
        component, controller = os.urandom(300), os.urandom(200)
        data = struct.pack("<qq", 300, 200) + component + controller
        comparison = compare(vst2(data), vst3(b"", controller))
        self.assertEqual(comparison.split, "vst2wrapper")
        plan = plan_patch(comparison, "Test Plugin")
        self.assertEqual(plan.outcome, "patch")
        patch = load_patch(plan.code)
        self.assertEqual(bytes.fromhex(patch.apply(data.hex(), {})), component)
        self.assertEqual(bytes.fromhex(patch.apply_controller(data.hex(), {})), controller)


class PatchGenerationTest(unittest.TestCase):
    def test_generated_patch_converts_other_states(self):
        payload = os.urandom(1000)
        comparison = compare(vst2(payload), vst3(struct.pack("<II", 1, len(payload)) + payload))
        plan = plan_patch(comparison, "Test Plugin")
        self.assertEqual(plan.outcome, "patch")
        self.assertTrue(plan.path.name.endswith("test_plugin_patch.py"))
        patch = load_patch(plan.code)
        self.assertEqual(patch.name, "Test Plugin Patch")
        self.assertTrue(patch.should_apply({"vst2_plugin_id": UNIQUE_ID}))
        self.assertFalse(patch.should_apply({"vst2_plugin_id": 1}))
        other = os.urandom(77)
        self.assertEqual(bytes.fromhex(patch.apply(other.hex(), {})), struct.pack("<II", 1, 77) + other)
        self.assertIsNone(patch.apply_controller(other.hex(), {}))

    def test_generated_patch_checks_sizes(self):
        payload = os.urandom(1000)
        comparison = compare(vst2(struct.pack(">I", len(payload)) + payload), vst3(payload))
        patch = load_patch(plan_patch(comparison, "Test Plugin").code)
        other = os.urandom(50)
        self.assertEqual(bytes.fromhex(patch.apply((struct.pack(">I", 50) + other).hex(), {})), other)
        with self.assertRaises(ValueError):
            patch.apply((struct.pack(">I", 49) + other).hex(), {})

    def test_identical_states_need_no_patch(self):
        payload = os.urandom(1000)
        self.assertEqual(plan_patch(compare(vst2(payload), vst3(payload)), "Test Plugin").outcome, "none")


class AudioUnitTest(unittest.TestCase):
    def test_juce_plugin_state(self):
        payload = os.urandom(2000)
        class_info = {"type": 1635083896, "subtype": UNIQUE_ID, "manufacturer": 1333097584, "version": 0,
                      "name": "Untitled", "data": b"\x00" * 16, "jucePluginState": payload}
        au = make_state(PluginFormat.AU, {"buffer": plistlib.dumps(class_info)})
        comparison = compare(vst2(payload), au)
        self.assertEqual(comparison.relation.target_stream, "au:jucePluginState")
        self.assertTrue(comparison.relation.is_identity)

        other = os.urandom(300)
        converted = state_formats.parse_class_info(make_converter(comparison)(other)["buffer"])
        self.assertEqual(converted["jucePluginState"], other)
        # everything else is kept, so that the Audio Unit accepts the ClassInfo
        self.assertEqual(converted["subtype"], UNIQUE_ID)
        self.assertEqual(converted["data"], class_info["data"])

    def test_chunk_in_vstdata(self):
        payload = os.urandom(2000)
        vstdata = state_formats.build_fx_bank_chunk(b"XfDE", 1, payload)
        au = make_state(PluginFormat.AU, {"buffer": plistlib.dumps({"type": 1, "vstdata": vstdata})})
        comparison = compare(vst2(payload), au)
        self.assertEqual(comparison.relation.target_stream, "au:vstdata:chunk")
        other = os.urandom(400)
        converted = state_formats.parse_class_info(make_converter(comparison)(other)["buffer"])
        self.assertEqual(state_formats.parse_fx(converted["vstdata"]).chunk, other)


class StateFormatsTest(unittest.TestCase):
    def test_fx_program_round_trip(self):
        data = state_formats.build_fx_program(b"XfDE", 1, "Init 1", [1.0, 0.0, 0.5])
        container = state_formats.parse_fx(data)
        self.assertEqual(container.kind, state_formats.FX_PROGRAM)
        self.assertEqual(container.name, "Init 1")
        self.assertEqual(container.params, [1.0, 0.0, 0.5])
        self.assertEqual(container.size, len(data))

    def test_fx_program_chunk_round_trip(self):
        chunk = os.urandom(100)
        container = state_formats.parse_fx(state_formats.build_fx_program_chunk(b"ABCD", 2, "Prog", chunk))
        self.assertEqual((container.kind, container.chunk, container.name), (state_formats.FX_PROGRAM_CHUNK, chunk, "Prog"))

    def test_zlib_streams(self):
        first, second = zlib.compress(b"a" * 5000), zlib.compress(b"b" * 3000)
        data = first + second + struct.pack("<I", len(first))
        streams = state_formats.find_zlib_streams(data)
        self.assertEqual(streams, [(0, len(first), 5000), (len(first), len(second), 3000)])
        self.assertEqual(state_formats.find_zlib_streams(os.urandom(100)), [])

    def test_class_info_round_trip(self):
        class_info = {"type": 1, "vstdata": b"\x01\x02", "name": "x"}
        self.assertEqual(state_formats.parse_class_info(state_formats.build_class_info(class_info)), class_info)
        self.assertIsNone(state_formats.parse_class_info(b"not a plist"))


class ControllerTest(unittest.TestCase):
    def test_stop_and_resume(self):
        from abletools.harness.control import Controller, HarnessStopped
        with tempfile.TemporaryDirectory() as folder:
            controller = Controller(Path(folder), auto_pause=False, show_panel=False)
            controller.start("test")
            controller.step("working")
            state = controller.read_control()
            state.stop = True
            controller.write_control(state)
            with self.assertRaises(HarnessStopped):
                controller.step("more work")
            # the next command starts afresh
            controller.start("next")
            controller.step("working again")


if __name__ == "__main__":
    unittest.main()


DEFAULT_SET = Path("/Applications/Ableton Live 12 Suite.app/Contents/App-Resources/Builtin/Templates/DefaultLiveSet.als")


class FamilyPatchTest(unittest.TestCase):
    def make_member(self, name: str, unique_id: int, vendor: str, wrap) -> Any:
        from abletools.harness.patchgen import Member
        payload = os.urandom(300 + unique_id % 50)
        source = make_state(PluginFormat.VST2, {"buffer": payload})
        source.info["unique_id"] = unique_id
        target = make_state(PluginFormat.VST3, {"processor": wrap(payload, unique_id), "controller": b""})
        target.info["unique_id"] = unique_id
        return Member(name, vendor, compare(source, target))

    def test_plugins_laid_out_the_same_way_share_a_patch(self):
        from abletools.harness.patchgen import plan_patches
        header = lambda payload, unique_id: struct.pack("<II", 1, len(payload)) + payload
        fxb = lambda payload, unique_id: b"VstW" + struct.pack(">iii", 8, 1, 0) + \
            state_formats.build_fx_bank_chunk(struct.pack(">I", unique_id), 1, payload)
        members = [self.make_member("A Gain", 1801546611, "Acme", header),
                   self.make_member("A Haas", 1801545057, "Acme", header),
                   self.make_member("V Room", 1383429485, "Verb Co", fxb),
                   self.make_member("V Delay", 1684824441, "Verb Co", fxb)]
        plans = plan_patches(members)
        self.assertEqual(sorted(tuple(plan.members) for plan in plans), [("A Gain", "A Haas"), ("V Room", "V Delay")])
        for plan in plans:
            patch = load_patch(plan.code)
            for member in members:
                if member.name not in plan.members:
                    continue
                metadata = {"vst2_plugin_id": member.unique_id, "plugin_vendor": member.vendor}
                self.assertTrue(patch.should_apply(metadata))
                converted = bytes.fromhex(patch.apply(member.comparison.source.streams["buffer"].hex(), metadata))
                self.assertEqual(converted, member.comparison.target.streams["processor"])
            self.assertFalse(patch.should_apply({"vst2_plugin_id": 1, "plugin_vendor": "Someone else"}))

    def test_a_vendor_with_plugins_laid_out_differently_gets_patches_by_id(self):
        from abletools.harness.patchgen import plan_patches
        header = lambda payload, unique_id: struct.pack("<II", 1, len(payload)) + payload
        other = lambda payload, unique_id: struct.pack(">I", len(payload)) + payload
        members = [self.make_member("A Gain", 1801546611, "Acme", header),
                   self.make_member("A Haas", 1801545057, "Acme", header),
                   self.make_member("A Synth", 1801545000, "Acme", other)]
        shared = next(plan for plan in plan_patches(members) if len(plan.members) == 2)
        patch = load_patch(shared.code)
        self.assertTrue(patch.should_apply({"vst2_plugin_id": 1801546611, "plugin_vendor": "Acme"}))
        self.assertFalse(patch.should_apply({"vst2_plugin_id": 1801545000, "plugin_vendor": "Acme"}))

    def test_skeleton(self):
        from abletools.harness.patchgen import scaffold_patch
        patch = load_patch(scaffold_patch("Acme", [("A Gain", 1801546611)], vendor="Acme", controller=True))
        self.assertTrue(patch.should_apply({"plugin_vendor": "acme"}))
        self.assertEqual(patch.apply("0102", {}), "0102")
        self.assertIsNone(patch.apply_controller("0102", {}))


class LiveSetTest(unittest.TestCase):
    @unittest.skipUnless(DEFAULT_SET.exists(), "needs Ableton Live 12 Suite")
    def test_copied_tracks_get_new_ids(self):
        from abletools.harness.live_set import _is_pointee, copy_track, get_tracks, read_set
        root = read_set(DEFAULT_SET)
        next_id = int(root.find("LiveSet/NextPointeeId").get("Value"))
        copy = copy_track(root, get_tracks(root)[0])
        ids = [element.get("Id") for element in root.iter() if _is_pointee(element)]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertGreater(int(root.find("LiveSet/NextPointeeId").get("Value")), next_id)
        track_ids = [track.get("Id") for track in root.find("LiveSet/Tracks")]
        self.assertEqual(len(track_ids), len(set(track_ids)))
        self.assertIn(copy, get_tracks(root))

    @unittest.skipUnless(DEFAULT_SET.exists(), "needs Ableton Live 12 Suite")
    def test_copied_midi_tracks_get_new_controller_target_ids(self):
        # Live calls a set corrupt ("non-unique Pointee IDs") if a MIDI track's ControllerTargets.N ids repeat
        from abletools.harness.live_set import copy_track, read_set
        root = read_set(DEFAULT_SET)
        midi_track = root.find("LiveSet/Tracks/MidiTrack")
        copy_track(root, midi_track)
        ids = [element.get("Id") for element in root.iter()
               if isinstance(element.tag, str) and element.tag.startswith("ControllerTargets.")]
        self.assertGreater(len(ids), 0)
        self.assertEqual(len(ids), len(set(ids)))

    @unittest.skipUnless(DEFAULT_SET.exists(), "needs Ableton Live 12 Suite")
    def test_copied_tracks_lose_sends_to_missing_return_tracks(self):
        # Live calls a set corrupt if a track has more sends than the set has return tracks
        from abletools.harness.live_set import copy_track, read_set
        from abletools.harness.session import _write_template
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "Template.als"
            _write_template(DEFAULT_SET, path)
            root = read_set(path)
        source = read_set(DEFAULT_SET).find("LiveSet/Tracks/MidiTrack")
        self.assertGreater(len(source.find("DeviceChain/Mixer/Sends")), 0)
        copy = copy_track(root, source)
        self.assertEqual(len(copy.find("DeviceChain/Mixer/Sends")), 0)

    @unittest.skipUnless(DEFAULT_SET.exists(), "needs Ableton Live 12 Suite")
    def test_template_has_a_single_midi_track(self):
        from abletools.harness.live_set import read_set
        from abletools.harness.session import _write_template
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "Template.als"
            _write_template(DEFAULT_SET, path)
            root = read_set(path)
            self.assertEqual([track.tag for track in root.find("LiveSet/Tracks")], ["MidiTrack"])
            self.assertEqual(len(root.find("LiveSet/SendsPre")), 0)
            self.assertEqual(len(list(root.find("LiveSet/Tracks")[0].iter("TrackSendHolder"))), 0)
            # the track is named and selected (Live can't select tracks through the Accessibility API)
            self.assertEqual(root.find("LiveSet/Tracks/MidiTrack/Name/UserName").get("Value"), "Plugin")
            self.assertEqual(root.find("LiveSet/HighlightedTrackIndex").get("Value"), "0")

    def test_template_drops_the_change_made_to_save_it(self):
        from lxml import etree
        from abletools.harness.live_set import read_set, write_set
        from abletools.harness.session import _write_template
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "Template.als"
            _write_template(DEFAULT_SET, path)
            # what Live's template looks like after save(force=True): a locator, maybe another track
            root = read_set(path)
            etree.SubElement(root.find("LiveSet/Locators/Locators"), "Locator", Id="0")
            root.find("LiveSet/Tracks").append(etree.fromstring(etree.tostring(root.find("LiveSet/Tracks/MidiTrack"))))
            root.find("LiveSet/HighlightedTrackIndex").set("Value", "1")
            write_set(path, root)
            _write_template(path, path)
            root = read_set(path)
            self.assertEqual(len(root.find("LiveSet/Tracks")), 1)
            self.assertEqual(len(root.find("LiveSet/Locators/Locators")), 0)
            self.assertEqual(root.find("LiveSet/HighlightedTrackIndex").get("Value"), "0")

    def test_tracks_are_named_after_their_plugins(self):
        import shutil
        from types import SimpleNamespace
        from abletools.harness.live_set import find_plugins, get_tracks, read_set, set_track_name, write_set
        from abletools.harness.session import TestSet, _name_tracks
        source = Path(__file__).parent.parent / "test-projects" / "khs_haas" / "khs_haas.als"
        if not source.exists():
            self.skipTest("no test set")
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "set.als"
            shutil.copyfile(source, path)
            root = read_set(path)
            for i, track in enumerate(get_tracks(root)):
                set_track_name(track, f"{i + 1}-MIDI")
            write_set(path, root)
            plugins = find_plugins(read_set(path))
            family = SimpleNamespace(variants={plugin.format: SimpleNamespace(name=plugin.name) for plugin in plugins})
            test_set = TestSet(path, family, {plugin.format: plugin for plugin in plugins})
            _name_tracks(test_set)
            expected = [f"{plugin.format} {plugin.name}" for plugin in plugins]
            self.assertEqual([track.find("Name/EffectiveName").get("Value")
                              for track in get_tracks(read_set(path))], expected)
            self.assertEqual([state.track for state in test_set.plugins.values()], expected)

    def test_track_position(self):
        from abletools.harness.live_set import find_plugins, get_tracks, read_set
        from abletools.harness.session import _get_track_position
        sets = sorted(Path(__file__).parent.parent.glob("test-projects/[!.]*/*.als"))
        if not sets:
            self.skipTest("no test sets")
        for path in sets:
            root = read_set(path)
            names = [track.find("Name/EffectiveName").get("Value") for track in get_tracks(root)]
            for plugin in find_plugins(root):
                self.assertEqual(_get_track_position(plugin), names.index(plugin.track), f"{plugin.label} in {path}")


class VerifyCacheTest(unittest.TestCase):
    def test_state_index(self):
        import gzip
        from abletools.harness.verify import _find_sets_with
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "a.als").write_bytes(gzip.compress(b'<VstPluginInfo><UniqueId Value="42"/></VstPluginInfo>'))
            (root / "b.als").write_bytes(gzip.compress(b'<UniqueId Value="7"/>'))
            index = root / "index.json"
            self.assertEqual([path.name for path in _find_sets_with(root, 42, index)], ["a.als"])
            self.assertTrue(index.exists())
            # the index is used next time: a file that didn't change isn't read again
            (root / "b.als").touch()
            self.assertEqual(_find_sets_with(root, 7, index), [root / "b.als"])

    def test_case_key(self):
        from abletools.harness.verify import _case_key
        target = make_state(PluginFormat.VST3, {})
        target.device_id = "device:vst3:audiofx:x"
        self.assertEqual(_case_key(target, {"processor": b"1", "controller": b""}),
                         _case_key(target, {"controller": b"", "processor": b"1"}))
        self.assertNotEqual(_case_key(target, {"processor": b"1"}), _case_key(target, {"processor": b"2"}))


class ExploreTest(unittest.TestCase):
    def test_decode(self):
        import io as io_module
        import zipfile as zipfile_module
        from abletools.harness.explore import decode_lines
        buffer = io_module.BytesIO()
        with zipfile_module.ZipFile(buffer, "w") as archive:
            archive.writestr("state.json", '{"model": {"delay": "0.1"}}')
        lines = decode_lines(struct.pack("<II", 1, 10) + buffer.getvalue())
        self.assertIn("ZIP archive at offset 8", lines[0])
        self.assertTrue(any('"delay": "0.1"' in line for line in lines))
        class_info = plistlib.dumps({"vstdata": state_formats.build_fx_program(b"XfDE", 1, "Init", [1.0, 0.5])})
        self.assertTrue(any("FxCk" in line for line in decode_lines(class_info)))

    def test_diff(self):
        from abletools.harness.explore import diff_lines
        payload = os.urandom(500)
        lines = diff_lines(vst2(payload), vst3(struct.pack("<II", 1, len(payload)) + payload))
        self.assertTrue(any("source 0-499 = target 8-507" in line for line in lines))
        self.assertTrue(any("LE = source size" in line for line in lines))
