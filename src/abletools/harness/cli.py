"""The 'abletools harness' command: controls Ableton Live to make test sets with a plugin in several formats, compares
how Live saved each format, and makes converter patches from that."""
import json
import logging
import os
import re
import sys
import time


from argparse import SUPPRESS, ArgumentParser, Namespace
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple


from abletools.api.plugin import PluginFormat
from abletools.utils.cli_utils import Subparsers, add_command, path_type


# test sets are kept in the project folder (and ignored by git) when running from a checkout of abletools
REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_WORKSPACE = REPO_ROOT / "test-projects" if (REPO_ROOT /
                                                    "setup.py").exists() else Path.cwd() / "test-projects"
SELECTION_FILE = "selection.json"
REPORT_FILE = "report.json"

FORMAT_NAMES = {"vst2": PluginFormat.VST2, "vst": PluginFormat.VST2,
                "vst3": PluginFormat.VST3, "au": PluginFormat.AU}


def add_commands(subparsers: Subparsers):
    parser = add_command(
        subparsers, "harness", lambda args: parser.print_help(),
        help="Control Ableton Live to compare plugin formats and make converter patches (macOS).",
        description="Controls a running Ableton Live with its menus and keyboard shortcuts to make test sets with the "
                    "same plugin in several formats (VST2, VST3, AU), compares how Live saved each one, and makes patches "
                    "for the converter from the differences. While it uses Live, a small panel shows what it is doing; "
                    "moving the mouse or pressing a key pauses it.",
        examples=["abletools harness check --prompt",
                  "abletools harness plugins --interactive",
                  "abletools harness run Portal --write",
                  "abletools harness compare test-projects/portal"])
    actions = parser.add_subparsers(
        title="actions", dest="action", metavar="<action>")

    check = add_command(actions, "check", _check,
                        help="Check that the harness can control Live.",
                        description="Checks the permissions the harness needs, whether Live is running and whether "
                                    "Live lists Audio Units.")
    check.add_argument("--prompt", action="store_true",
                       help="Ask macOS for the permissions that are missing.")

    plugins = add_command(actions, "plugins", _plugins,
                          help="List the VST2 plugins and their other formats, and choose which to make patches for.",
                          description="Lists every installed VST2 plugin with its VST3 and AU versions, whether a patch "
                                      "converts it already and what the harness found out about it. With --interactive, "
                                      "tick the plugins to make patches for; 'abletools harness run' then uses them.")
    plugins.add_argument("-i", "--interactive", action="store_true",
                         help="Choose the plugins in an interactive tree view.")
    _add_workspace(plugins)

    create = add_command(actions, "create", _create,
                         help="Make test sets with plugins in each of their formats.",
                         description="Makes a test set for each plugin in the workspace, with one MIDI track per "
                                     "format (named e.g. 'VST3 Portal') and nothing else, by searching Live's browser and "
                                     "loading each format. Existing test sets are used as they are; only missing formats "
                                     "are added.")
    create.add_argument("plugins", nargs="*",
                        help="Plugin names (or regexes). Defaults to the plugins chosen with 'plugins --interactive'.")
    _add_recreate_option(create)
    _add_vst2_from_option(create)
    _add_format_option(create)
    _add_live_options(create)

    inspect = add_command(actions, "inspect", _inspect,
                          help="Show the plugins in sets and how their data is laid out.",
                          description="Reads the sets in a folder (or one set) and shows each plugin's format, the size "
                                      "of its data and what is known about its structure.")
    inspect.add_argument("path", type=path_type, help="A set (.als) or a folder of sets.")
    inspect.add_argument("--hex", type=int, default=0, metavar="BYTES",
                         help="Also show this many bytes of each stream as a hex dump.")
    inspect.add_argument("-n", "--name", type=re.compile, metavar="REGEX",
                         help="Only show plugins whose names match.")
    inspect.add_argument("-d", "--decode", action="store_true",
                         help="Also decode each stream: property lists, .fxp/.fxb files, ZIP archives, zlib, XML, JSON.")

    diff = add_command(actions, "diff", _diff,
                       help="Line up a plugin's data in two formats: what they share and what is around it.",
                       description="Shows, for each plugin in a set, the blocks its VST2 data shares with its VST3 or AU "
                                   "data, and hex dumps of the bytes before, between and after them in both, with how "
                                   "the integers in them read (e.g. 'LE = source size').",
                       examples=["abletools harness diff test-projects/khs_haas",
                                 "abletools harness diff test-projects/portal --target au --bytes 256"])
    diff.add_argument("path", type=path_type, help="A set (.als) or a folder of sets.")
    diff.add_argument("--target", choices=["vst3", "au"], help="Only compare with this format.")
    diff.add_argument("-n", "--name", type=re.compile, metavar="REGEX", help="Only show plugins whose names match.")
    diff.add_argument("--bytes", type=int, default=96, help="How many bytes of each region to show (default: 96).")

    states = add_command(actions, "states", _states,
                         help="List the VST2 states of a plugin in your sets, e.g. to see what changes between them.",
                         description="Finds the different VST2 states of a plugin in a folder of your sets (not backups) "
                                     "and shows their sizes and structure. Your sets are only read.",
                         examples=["abletools harness states \"kHs Haas\" --from ~/Music/Projects --decode"])
    states.add_argument("plugin", help="The name of the VST2 plugin (as in 'harness plugins').")
    states.add_argument("--from", dest="from_", type=path_type, required=True, metavar="DIR",
                        help="A folder of your sets.")
    states.add_argument("--count", type=int, default=5, help="How many different states to show (default: 5).")
    states.add_argument("-d", "--decode", action="store_true", help="Decode each state.")
    states.add_argument("--hex", type=int, default=0, metavar="BYTES", help="Show the start of each state.")
    _add_workspace(states)

    new_patch = add_command(actions, "new-patch", _new_patch,
                            help="Write the skeleton of a patch for one or more plugins, to fill in by hand.",
                            description="Writes a patch file that applies to the given plugins (by their VST2 unique "
                                        "ids) or, with --vendor, to all plugins of their vendor, with apply() left to "
                                        "fill in.",
                            examples=["abletools harness new-patch \"Pro-Q 3\" --controller",
                                      "abletools harness new-patch \"kHs Haas\" \"kHs Gain\" --vendor"])
    new_patch.add_argument("plugins", nargs="+", help="The names of the VST2 plugins the patch is for.")
    new_patch.add_argument("--vendor", action="store_true",
                           help="Apply the patch to every plugin of the plugins' vendor.")
    new_patch.add_argument("--controller", action="store_true",
                           help="Also add apply_controller(), for plugins that need a VST3 controller state.")
    new_patch.add_argument("--name", help="The name of the patch (default: the plugin's or vendor's name).")
    new_patch.add_argument("-o", "--output", help="Where to write it (default: the built-in patches folder).")
    new_patch.add_argument("--force", action="store_true", help="Replace the file if it exists.")
    new_patch.add_argument("--patch-dir", type=Path, default=None, help=SUPPRESS)

    compare_parser = add_command(actions, "compare", _compare,
                                 help="Compare the states of the same plugin in different formats.",
                                 description="Compares the VST2 state of each plugin in a set with its VST3 and AU states, "
                                             "and explains the differences: headers, footers, sizes and wrappers.")
    compare_parser.add_argument("path", type=path_type, help="A set (.als) or a folder of sets.")
    compare_parser.add_argument("--hex", type=int, default=0, metavar="BYTES",
                                help="Also show the start of each state as a hex dump.")

    patch = add_command(actions, "patch", _patch,
                        help="Make converter patches from test sets.",
                        description="Works out from the test sets in a folder (or one set) whether each plugin needs a "
                                    "VST2 to VST3 patch, and shows it or writes it to the patches folder.")
    patch.add_argument("path", type=path_type, help="A set (.als) or a folder of sets.")
    _add_patch_options(patch)

    run = add_command(actions, "run", _run,
                      help="Make test sets, compare them and make patches, for each plugin.",
                      description="For each plugin: makes a test set with the plugin in each of its formats (or uses the "
                                  "existing one), compares the states and, with --states-from, checks in Live whether "
                                  "each plugin reads converted states (all checks in one set). Plugins whose data is laid "
                                  "out the same way share one drafted patch. Plugins that already have a patch, or that "
                                  "don't need one (e.g. Serum), are left out unless named or --include-patched. For "
                                  "plugins that need more than a drafted patch, use the plugin-patch skill in Claude Code.")
    run.add_argument("plugins", nargs="*",
                     help="Plugin names (or regexes). Defaults to the plugins chosen with 'plugins --interactive'.")
    run.add_argument("--include-patched", action="store_true",
                     help="Also make test sets for plugins that already have patches.")
    run.add_argument("-s", "--states-from", type=path_type, metavar="DIR",
                     help="A folder of your sets to take VST2 states from, to check in Live whether each plugin reads "
                          "converted states. With this, a patch is only written if the plugin can't read the VST2 data "
                          "as it is and reads the patched data.")
    run.add_argument("--count", type=int, default=2,
                     help="How many different VST2 states to check with --states-from (default: 2).")
    _add_recreate_option(run)
    _add_format_option(run)
    _add_patch_options(run)
    _add_live_options(run)

    verify_parser = add_command(actions, "verify", _verify,
                                help="Check in Live that a plugin reads converted VST2 data.",
                                description="Converts VST2 states of a plugin taken from your sets (with its patch, or as the "
                                            "comparison of its test set says), puts them into the VST3 or AU plugin of a "
                                            "copy of its test set, lets Live open and save the copy, and checks whether the "
                                            "plugin kept the state or went back to its default state.",
                                examples=["abletools harness verify \"kHs Haas\" \"kHs Gain\" --patch "
                                          "src/abletools/plugins/patches/khs_patch.py --states-from ~/Music/Projects",
                                          "abletools harness verify Portal --states-from ~/Music/Projects",
                                          "abletools harness verify Portal --target au --states-from ~/Music/Projects",
                                          "abletools harness verify Serum --identity --states-from ~/Music/Projects"])
    verify_parser.add_argument("plugins", nargs="+",
                               help="The names of the VST2 plugins (as in 'harness plugins'), e.g. several plugins that "
                                    "share a patch.")
    verify_parser.add_argument("--patch", metavar="FILE",
                               help="Convert with the patch in this file (e.g. one you are writing).")
    verify_parser.add_argument("--target", choices=["vst3", "au"], default="vst3",
                               help="The format to convert to (default: vst3).")
    verify_parser.add_argument("-s", "--states-from", type=path_type, metavar="DIR",
                               help="A folder of your sets to take VST2 states of the plugin from.")
    verify_parser.add_argument("--count", type=int, default=2,
                               help="How many different VST2 states to check (default: 2).")
    verify_parser.add_argument("--identity", action="store_true",
                               help="Give the VST3 plugin the VST2 data as it is, to see whether it needs a patch at all.")
    verify_parser.add_argument("--recheck", action="store_true",
                               help="Check again in Live even if the same check was done before.")
    verify_parser.add_argument("--converter", action="store_true",
                               help="Check the converter itself ('abletools convert'): convert a copy of the VST2 "
                                    "plugin's track with the converter's code (which replaces the whole device for "
                                    "Audio Units), instead of putting converted data into the target plugin's track. "
                                    "With --target au, plugins that have a VST3 version are converted to their Audio "
                                    "Units too.")
    verify_parser.add_argument("--no-default-state", action="store_true",
                               help="With --converter --target au: make the Audio Unit's state without the default "
                                    "state Live saved for it (as for Audio Units Live hasn't loaded yet).")
    _add_vst2_from_option(verify_parser)
    _add_live_options(verify_parser)

    panel = add_command(actions, "panel", _panel,
                        help="Open the control panel.",
                        description="Opens the panel that shows what the harness is doing and lets you pause or stop it.")
    del panel

    _add_live_commands(actions)


def _add_live_commands(actions: Subparsers):
    live = add_command(actions, "live", lambda args: None,
                       help="Single steps in Live, e.g. open, save, add a track or load a plugin.",
                       description="Runs single steps in Live. Useful to try things out or to fix things up by hand.")
    steps = live.add_subparsers(title="steps", dest="step", metavar="<step>")
    live.set_defaults(func=lambda args: live.print_help())

    def step(name: str, help: str):
        parser = add_command(steps, name, _live_step, help=help)
        parser.set_defaults(step=name)
        _add_live_options(parser)
        return parser

    step("status", "Show Live's windows and the set the harness opened.")
    step("menus", "List Live's menus and their items.")
    menu = step("menu", "Run a menu command, e.g. File 'Save Live Set'.")
    menu.add_argument("path", nargs="+", help="The menu titles, e.g. Create 'Insert MIDI Track'.")
    open_parser = step("open", "Open a set.")
    open_parser.add_argument("set", type=path_type, help="The set to open.")
    save = step("save", "Save the set the harness opened.")
    save.add_argument("--force", action="store_true",
                      help="Save even if Live sees no changes (a locator is added so that it does).")
    save_as = step("save-as", "Save the open set under a new name in a folder.")
    save_as.add_argument("folder", help="The folder to save in.")
    save_as.add_argument("name", help="The name of the set.")
    new = step("new", "Make a new test set from the template and open it.")
    new.add_argument("set", help="Where to save the new set, e.g. test-projects/try/try.als.")
    track = step("add-track", "Insert a MIDI or audio track after the selected track.")
    track.add_argument("kind", choices=["midi", "audio"])
    search = step("search", "Search Live's browser.")
    search.add_argument("query")
    result = step("load-result", "Load a result of the last search onto the selected track (1 = the first).")
    result.add_argument("index", type=int)
    load = step("load", "Insert a MIDI track and load a plugin in a format onto it, checking that the right one loaded.")
    load.add_argument("plugin", help="The name of the VST2 plugin (as in 'harness plugins').")
    load.add_argument("format", choices=sorted(FORMAT_NAMES))
    load.add_argument("--query", help="What to search for. Defaults to the plugin's name in that format.")
    key = step("key", "Press a key in Live, e.g. cmd+f, down or return.")
    key.add_argument("combo")
    type_parser = step("type", "Type text in Live.")
    type_parser.add_argument("text")
    shot = step("screenshot", "Save a screenshot of Live's window.")
    shot.add_argument("path", nargs="?", help="Where to save it. Defaults to the workspace.")
    shot.add_argument("--screen", action="store_true", help="Capture the whole screen.")
    step("close-plugin-windows", "Close the windows plugins opened.")
    step("undo", "Undo the last change in Live.")
    ax = step("ax", "Show what the Accessibility API can see of Live's windows (for debugging).")
    ax.add_argument("--depth", type=int, default=3)


def _add_workspace(parser: ArgumentParser):
    parser.add_argument("-w", "--workspace", type=Path, default=DEFAULT_WORKSPACE,
                        help=f"The folder test sets are saved in (default: {_short(DEFAULT_WORKSPACE)}).")


def _add_recreate_option(parser: ArgumentParser):
    parser.add_argument("--recreate", action="store_true",
                        help="Make the test sets again even if they exist (only needed if something went wrong; plugin "
                             "updates are noticed by themselves).")
    if parser.prog.endswith(" run"):
        parser.add_argument("--recheck", action="store_true",
                            help="Check conversions in Live again even if the same checks were done before.")


def _add_vst2_from_option(parser: ArgumentParser):
    parser.add_argument("--vst2-from", type=path_type, metavar="SET",
                        help="A set with the VST2 plugin in it, for plugins whose VST2 version isn't installed (e.g. "
                             "Intel-only plugins on Apple silicon). Its state is compared with the other formats.")


def _add_format_option(parser: ArgumentParser):
    parser.add_argument("-f", "--formats", default="vst2,vst3,au",
                        help="The formats to load, separated by commas (default: vst2,vst3,au).")


def _add_patch_options(parser: ArgumentParser):
    parser.add_argument("--write", action="store_true",
                        help="Write the patches (otherwise they are only shown).")
    parser.add_argument("--force", action="store_true",
                        help="Replace patches that exist already.")
    parser.add_argument("--patch-dir", type=Path, default=None,
                        help="Where to write patches (default: the built-in patches folder).")


def _add_live_options(parser: ArgumentParser):
    _add_workspace(parser)
    parser.add_argument("--no-auto-pause", action="store_true",
                        help="Don't pause when you use the mouse or keyboard.")
    parser.add_argument("--no-panel", action="store_true", help="Don't open the control panel.")
    parser.add_argument("--discard-changes", action="store_true",
                        help="Let the harness throw away unsaved changes to the set that is open in Live.")


# --- commands that don't use Live ---

def _check(args: Namespace):
    from abletools.harness import macos
    from abletools.harness.live import LIVE_BUNDLE_ID
    from abletools.plugins.live_db import LivePluginDB

    permissions = macos.check_permissions(prompt=args.prompt)
    host = macos.get_host_app_name()
    ok = True
    print(f"Permissions of '{host}' (the app that runs the harness):")
    print(f"  Accessibility:                  {'yes' if permissions.accessibility else 'NO'}")
    print(f"  Screen & System Audio Recording: {'yes' if permissions.screen_recording else 'NO (only needed for screenshots)'}")
    if not permissions.accessibility:
        ok = False
        print(f"  -> Allow '{host}' in System Settings > Privacy & Security > Accessibility"
              f"{'' if args.prompt else ' (or run this with --prompt)'}.")

    app = macos.find_app(LIVE_BUNDLE_ID)
    if app is None:
        ok = False
        print("Live: not running")
    else:
        version = app.bundleURL().path() if app.bundleURL() is not None else "?"
        print(f"Live: running ({Path(str(version)).stem}, pid {app.processIdentifier()})")

    db = LivePluginDB()
    db.open_connection()
    try:
        audio_units = db.has_format("au")
    finally:
        db.close_connection()
    tags = _get_format_tags() if app is not None and permissions.accessibility else None
    if tags is not None:
        print(f"Plugin formats in Live's browser: {', '.join(tags) or 'none'}")
        if not any(tag.startswith("AU") for tag in tags):
            print("  -> To use Audio Units, turn them on in Live's Settings > Plug-Ins.")
    else:
        print(f"Audio Units in Live's plugin database: {'yes' if audio_units else 'no'}")
    print(f"Workspace: {DEFAULT_WORKSPACE}")
    if not ok:
        sys.exit(1)


def _get_format_tags() -> Optional[List[str]]:
    """Returns the plugin formats Live's browser can filter by, e.g. ['AUv2', 'VST2', 'VST3'], without changing what
    the browser shows (other than briefly)."""
    from abletools.harness.control import Controller
    from abletools.harness.live import Browser, BrowserState, LiveApp
    try:
        live = LiveApp(Controller(auto_pause=False, show_panel=False))
        browser = Browser.find(live)
        if browser is None:
            return None
        state = BrowserState(browser)
        browser.select_label("Plug-Ins")
        tags = list(browser._format_boxes())
        state.restore(browser)
        return tags
    except Exception as e:
        logging.debug(f"Could not read the browser's format tags: {e}")
        return None


def _plugins(args: Namespace):
    from abletools.harness.catalog import PluginFamily
    from abletools.utils import tree_browser
    from abletools.utils.tree import TreeItem, print_tree
    from abletools.utils.tui_utils import Style

    families = _load_catalog()
    selection = _read_selection(args.workspace)
    if selection is None:
        selection = [family.name for family in families if _is_todo(family, args.workspace)]

    items: List[Tuple[PluginFamily, TreeItem]] = []
    for family in families:
        status, style, note = _describe_family(family, args.workspace)
        item = TreeItem(family.name, status, style, note, flagged=_is_todo(family, args.workspace),
                        checked=family.name in selection if args.interactive else None,
                        details=lambda family=family: _family_details(family, args.workspace))
        items.append((family, item))
    root = TreeItem(f"VST2 plugins ({len(families)})", children=[item for _, item in items], expanded=True,
                    flagged=True)

    if args.interactive and tree_browser.can_browse():
        def save(_: TreeItem):
            _write_selection(args.workspace, [family.name for family, item in items if item.checked])
        tree_browser.browse_tree(root, "Tick the plugins to make patches for (saved as you go), then run "
                                 "'abletools harness run'", filter_name="to do only", on_check=save)
        chosen = _read_selection(args.workspace) or []
        print(f"{len(chosen)} plugins chosen: {', '.join(chosen) if chosen else 'none'}.")
        return
    print_tree(root)


def _inspect(args: Namespace):
    from abletools.plugins import state_formats
    from abletools.harness.analysis import hexdump
    from abletools.harness.live_set import read_plugins

    for path in _find_sets(Path(args.path)):
        plugins = [plugin for plugin in read_plugins(path)
                   if args.name is None or args.name.search(plugin.name)]
        if not plugins:
            continue
        print(f"{_short(path)}")
        for plugin in plugins:
            streams = ", ".join(f"{name} {len(data)} bytes" for name, data in plugin.streams.items())
            print(f"  {plugin.name} ({plugin.format}) on '{plugin.track}': {streams}")
            info = {key: value for key, value in plugin.info.items() if value is not None}
            print(f"    {info}")
            for name, data in plugin.streams.items():
                if not data:
                    continue
                for note in state_formats.describe(data):
                    print(f"    {name}: {note}")
                if args.decode:
                    from abletools.harness.explore import decode_lines
                    print(f"    {name}, decoded:")
                    for line in decode_lines(data):
                        print(f"      {line}")
                if args.hex:
                    for line in hexdump(data, 0, args.hex):
                        print(f"      {line}")


def _compare(args: Namespace):
    from abletools.harness.analysis import compare, hexdump
    from abletools.harness.live_set import read_plugins

    for path in _find_sets(Path(args.path)):
        groups = _group_formats(read_plugins(path))
        if not groups:
            continue
        print(f"{_short(path)}")
        for name, plugins in groups.items():
            source = plugins.get(PluginFormat.VST2)
            for target_format in (PluginFormat.VST3, PluginFormat.AU):
                target = plugins.get(target_format)
                if source is None or target is None:
                    continue
                comparison = compare(source, target)
                print(f"  {name}: VST2 ({source.get_size()} bytes) -> {target_format} "
                      f"({', '.join(f'{k} {len(v)} bytes' for k, v in target.streams.items())})")
                for line in comparison.describe() or ["nothing in common"]:
                    print(f"    {line}")
                if args.hex:
                    for label, state in (("VST2", source), (str(target_format), target)):
                        for stream, data in state.streams.items():
                            if data:
                                print(f"    {label} {stream}:")
                                for line in hexdump(data, 0, args.hex):
                                    print(f"      {line}")


def _patch(args: Namespace):
    from abletools.harness.analysis import compare
    from abletools.harness.live_set import read_plugins
    from abletools.harness.patchgen import PATCHES_DIR, Member, plan_patches

    members = []
    for path in _find_sets(Path(args.path)):
        for name, plugins in _group_formats(read_plugins(path)).items():
            source, target = plugins.get(PluginFormat.VST2), plugins.get(PluginFormat.VST3)
            if source is not None and target is not None:
                members.append(Member(name, _get_vendor(name), compare(source, target), path))
    for plan in plan_patches(members, args.patch_dir or PATCHES_DIR):
        _show_plan(", ".join(plan.members), plan, args)


def _diff(args: Namespace):
    from abletools.harness.explore import diff_lines
    from abletools.harness.live_set import read_plugins

    targets = [FORMAT_NAMES[args.target]] if args.target else [PluginFormat.VST3, PluginFormat.AU]
    for path in _find_sets(Path(args.path)):
        for name, plugins in _group_formats(read_plugins(path)).items():
            if args.name is not None and not args.name.search(name):
                continue
            source = plugins.get(PluginFormat.VST2)
            for target_format in targets:
                target = plugins.get(target_format)
                if source is None or target is None:
                    continue
                print(f"{_short(path)}: {name}")
                for line in diff_lines(source, target, args.bytes):
                    print(f"  {line}")
                print()


def _states(args: Namespace):
    from abletools.plugins import state_formats
    from abletools.harness.analysis import hexdump
    from abletools.harness.explore import decode_lines
    from abletools.harness.verify import INDEX_FILE, find_vst2_states

    family = _find_family(args.plugin)
    states = find_vst2_states(Path(args.from_), family.vst2.ids, args.count, index_path=args.workspace / INDEX_FILE)
    print(f"{len(states)} different VST2 states of {family.name} in {_short(Path(args.from_))}:")
    for state in states:
        notes = "; ".join(state_formats.describe(state.data)) or "no known structure"
        print(f"  {len(state.data)} bytes, {state.origin}: {notes}")
        if args.decode:
            for line in decode_lines(state.data, 1200):
                print(f"      {line}")
        if args.hex:
            for line in hexdump(state.data, 0, args.hex):
                print(f"      {line}")


def _new_patch(args: Namespace):
    from abletools.harness.catalog import slugify
    from abletools.harness.patchgen import PATCHES_DIR, scaffold_patch

    families = [_find_family(name) for name in args.plugins]
    vendor = families[0].vendor if args.vendor else None
    if args.vendor and any(family.vendor != vendor for family in families):
        raise SystemExit("--vendor needs plugins of the same vendor.")
    name = args.name or (vendor if vendor else families[0].name if len(families) == 1 else
                         " + ".join(family.name for family in families))
    path = Path(args.output) if args.output else (args.patch_dir or PATCHES_DIR) / f"{slugify(name)}_patch.py"
    if path.exists() and not args.force:
        raise SystemExit(f"'{path}' exists already. Use --force to replace it.")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(scaffold_patch(name, [(family.name, family.vst2.ids) for family in families], vendor,
                                   controller=args.controller))
    print(f"Wrote the skeleton of '{name} Patch' to {_short(path)}. Fill in apply() (and apply_controller()), then "
          f"check it with: abletools harness verify {' '.join(repr(f.name) for f in families)} --patch {_short(path)}")


def _panel(args: Namespace):
    from abletools.harness.control import ensure_panel, get_state_dir
    ensure_panel(get_state_dir())
    print("The harness panel is open.")


# --- commands that use Live ---

def _create(args: Namespace):
    formats = _parse_formats(args.formats)

    def work(harness: Any, families: List[Any]):
        for family in families:
            test_set = harness.make_test_set(family, [f for f in formats if f in family.variants],
                                             recreate=args.recreate)
            _print_test_set(test_set)
    _with_harness(args, "create", work, _choose_families(args, include_patched=True))


def _run(args: Namespace):
    from abletools.harness.analysis import compare
    from abletools.harness.control import HarnessStopped
    from abletools.harness.analysis import make_converter
    from abletools.harness.patchgen import PATCHES_DIR, Member, check_patchable, plan_patches
    from abletools.harness.verify import Case, verify_cases

    formats = _parse_formats(args.formats)
    families = _choose_families(args, include_patched=args.include_patched)

    def work(harness: Any, chosen: List[Any]):
        # 1. the test sets (existing ones are used as they are)
        entries: List[Dict[str, Any]] = []
        summary: Dict[str, List[str]] = {}
        for i, family in enumerate(chosen, 1):
            logging.info(f"[{i}/{len(chosen)}] {family.name}")
            try:
                test_set = harness.make_test_set(family, [f for f in formats if f in family.variants],
                                                 recreate=args.recreate)
            except HarnessStopped:
                raise
            except Exception as e:
                logging.error(f"Could not make a test set for {family.name}: {e}")
                summary[family.name] = [f"failed ({e})"]
                continue
            _print_test_set(test_set)
            entry: Dict[str, Any] = {"family": family, "test_set": test_set,
                                     "source": test_set.plugins.get(PluginFormat.VST2)}
            for target_format in (PluginFormat.VST3, PluginFormat.AU):
                target = test_set.plugins.get(target_format)
                if entry["source"] is not None and target is not None:
                    entry[target_format] = compare(entry["source"], target)
            entries.append(entry)

        # 2. check the conversions in Live, all in one set (checks that were done before aren't done again)
        cases: List[Tuple[Dict[str, Any], str, Any]] = []
        for entry in entries:
            source, family, test_set = entry["source"], entry["family"], entry["test_set"]
            sources = _find_sources(args, source) if source is not None else []
            if not sources:
                continue
            if PluginFormat.VST3 in entry:
                identity = lambda data: {"processor": data, "controller": b""}
                cases += [(entry, "identity", Case("VST3 identity", test_set.path, PluginFormat.VST3, identity, state))
                          for state in sources]
                try:
                    converter, how = _choose_converter(family, source, test_set.plugins[PluginFormat.VST3], False)
                    entry["patch_with"] = how
                    cases += [(entry, "patch", Case("VST3 patch", test_set.path, PluginFormat.VST3, converter, state))
                              for state in sources]
                except SystemExit:
                    pass
            if PluginFormat.AU in entry and entry[PluginFormat.AU].can_convert:
                converter = make_converter(entry[PluginFormat.AU])
                cases += [(entry, "au", Case("AU", test_set.path, PluginFormat.AU, converter, state))
                          for state in sources]
        if cases:
            verdicts = verify_cases(harness, [case for _, _, case in cases], recheck=args.recheck)
            for (entry, kind, _), verdict in zip(cases, verdicts):
                entry.setdefault(f"verdicts_{kind}", []).append(verdict)

        # 3. work out what needs a patch; plugins laid out the same way share one
        members: List[Any] = []
        for entry in entries:
            family, test_set = entry["family"], entry["test_set"]
            lines = summary.setdefault(family.name, [])
            report: Dict[str, Any] = {"plugin": family.name, "vendor": family.vendor, "set": str(test_set.path),
                                      "updated": time.strftime("%Y-%m-%d %H:%M:%S")}
            comparison = entry.get(PluginFormat.VST3)
            if comparison is not None:
                report["to_vst3"] = comparison.describe()
                identity = entry.get("verdicts_identity", [])
                patched = entry.get("verdicts_patch", [])
                report["verify_vst3_identity"] = [verdict.describe() for verdict in identity]
                report["verify_vst3"] = [verdict.describe() for verdict in patched]
                draft = check_patchable(comparison)
                if identity and all(verdict.is_success for verdict in identity):
                    outcome = "no patch needed (checked in Live)"
                elif any(verdict.outcome == "inconclusive" for verdict in identity + patched):
                    outcome = "couldn't tell (your VST2 states are too much like the default state)"
                elif family.patches and patched and all(verdict.is_success for verdict in patched):
                    outcome = f"{', '.join(family.patches)} works (checked in Live)"
                elif draft is not None:
                    outcome = {"none": "no patch needed", "unknown": "needs a hand-written patch"}[draft.outcome]
                    if identity and draft.outcome == "none":
                        outcome = "needs a hand-written patch (the VST3 plugin doesn't read the VST2 data as it is)"
                elif patched and not all(verdict.is_success for verdict in patched):
                    outcome = "needs a hand-written patch (the drafted patch doesn't work)"
                elif family.patches and not patched:
                    outcome = f"needs a patch, which {', '.join(family.patches)} should be (not checked in Live: " \
                              f"no VST2 states{' in your sets' if args.states_from else ''})"
                else:
                    checked = bool(patched)
                    outcome = "needs a patch" + (" (the draft works in Live)" if checked else " (not checked in Live)")
                    if not family.patches and (checked or not args.states_from):
                        members.append(Member(family.name, family.vendor, comparison, test_set.path))
                report["vst3"] = outcome
                lines.append(f"VST3: {outcome}")
            au = entry.get(PluginFormat.AU)
            if au is not None:
                report["to_au"] = au.describe()
                checked = entry.get("verdicts_au", [])
                report["verify_au"] = [verdict.describe() for verdict in checked]
                outcome = ("converts (checked in Live)" if checked and all(v.is_success for v in checked) else
                           "doesn't keep the converted data" if checked else
                           "convertible (not checked in Live)" if au.can_convert else "unclear")
                report["au"] = outcome
                lines.append(f"AU: {outcome}")
            _write_report(test_set.path.parent, report)

        for plan in plan_patches(members, args.patch_dir or PATCHES_DIR, None):
            _show_plan(", ".join(plan.members), plan, args)

        print("\nSummary:")
        for name, lines in summary.items():
            print(f"  {name}: {'; '.join(lines) or 'test set made'}")
    _with_harness(args, "run", work, families)


def _verify(args: Namespace):
    from abletools.harness.live_set import read_plugins
    from abletools.harness.verify import INDEX_FILE, Case, SourceState, find_vst2_states, verify_cases

    target_format = FORMAT_NAMES[args.target]
    cases: List[Any] = []
    labels: List[Tuple[str, str]] = []
    patch = _load_patch_file(Path(args.patch)) if args.patch else None
    for name in args.plugins:
        family = _find_family(name, args.vst2_from)
        test_set = args.workspace / family.slug / f"{family.slug}.als"
        if not test_set.exists():
            raise SystemExit(f"There is no test set for {family.name} yet. Run: abletools harness create "
                             f"\"{family.name}\"")
        plugins = {plugin.format: plugin for plugin in read_plugins(test_set)}
        source, target = plugins.get(PluginFormat.VST2), plugins.get(target_format)
        if args.vst2_from:
            source = next((plugin for plugin in read_plugins(Path(args.vst2_from)) if plugin.format == PluginFormat.VST2
                           and plugin.info.get("unique_id") == family.vst2.ids), source)
        if source is None or target is None:
            raise SystemExit(f"The test set of {family.name} needs a VST2 and a {target_format} plugin.")

        device_converter = None
        if args.converter:
            converter, how = None, "the converter" + (" without Live's default state" if args.no_default_state else "")
            device_converter = _make_device_converter(target_format, patch, args.no_default_state)
        elif patch is not None:
            converter, how = _patch_converter(patch, family, source, target_format), f"'{patch.name}'"
        else:
            converter, how = _choose_converter(family, source, target, args.identity)
        sources: List[Any] = []
        if args.states_from:
            sources = find_vst2_states(Path(args.states_from), source.info["unique_id"], args.count,
                                       exclude=[source.streams.get("buffer", b"")],
                                       index_path=args.workspace / INDEX_FILE)
            logging.info(f"Found {len(sources)} VST2 states of {family.name} in '{args.states_from}'.")
        if not sources:
            origin = f"'{source.track}' in {Path(args.vst2_from).name}" if args.vst2_from else "the default VST2 state"
            if not args.vst2_from:
                logging.warning(f"No VST2 states of {family.name} other than the default one, so the check can't tell "
                                "whether the plugin read the data. Use --states-from with a folder of your sets.")
            sources = [SourceState(source.streams.get("buffer", b""), origin)]
        label = f"{target_format} " + ("converter" if args.converter else "identity" if args.identity else
                                       "patch" if patch else "check")
        vst2_set = Path(args.vst2_from) if args.vst2_from else None
        cases += [Case(label, test_set, target_format, converter, state, device_converter, vst2_set,
                       source.info.get("unique_id")) for state in sources]
        labels += [(family.name, how)] * len(sources)

    def work(harness: Any, _: List[Any]):
        verdicts = verify_cases(harness, cases, recheck=args.recheck)
        shown = None
        for (name, how), verdict in zip(labels, verdicts):
            if shown != name:
                print(f"{name} -> {target_format} ({how}):")
                shown = name
            print(f"  {verdict.describe()}")
        print("\nAll kept." if all(verdict.is_success for verdict in verdicts) else
              "\nNot all kept: see above.")
    _with_harness(args, "verify", work, [])


def _make_device_converter(target_format: PluginFormat, patch: Any, no_default_state: bool) -> Any:
    """Returns a function that converts a VST2 plugin in a set the way 'abletools convert' does (in 'all' mode, with
    the built-in patches or the given one), for verify --converter."""
    from abletools.plugins.au_converter import convert_to_au, get_plugin_device
    from abletools.plugins.conversion import ConversionMode, ConversionOptions, convert_plugin, plan_audio_unit, \
        plan_plugin
    from abletools.plugins.live_db import LivePluginDB
    from abletools.plugins.patch_registry import PatchRegistry

    if patch is not None:
        registry = PatchRegistry([patch])
    else:
        registry = PatchRegistry()
        registry.load_default_patches()
    options = ConversionOptions(ConversionMode.ALL)

    def convert(vst2_info: Any):
        db = LivePluginDB()
        db.open_connection()
        try:
            plan = plan_plugin(vst2_info, db, options)
        finally:
            db.close_connection()
        if target_format == PluginFormat.AU and plan.vst3_name is not None:
            # convert to the Audio Unit even though there is a VST3 version
            plan.vst3_name, plan.au, plan.au_error = None, None, None
            plan_audio_unit(plan, vst2_info)
        if plan.get_target(options) != target_format and not (target_format == PluginFormat.AU and no_default_state):
            raise SystemExit(f"The converter wouldn't convert {plan.name} to {target_format}: "
                             f"{plan.get_error(options) or 'no matching plugin'}.")
        if target_format == PluginFormat.AU and no_default_state:
            if plan.au is None:
                raise SystemExit(f"The converter found no Audio Unit for {plan.name}.")
            device = get_plugin_device(vst2_info)
            device.getparent().replace(device, convert_to_au(vst2_info, plan.au, use_default_state=False))
            return
        convert_plugin(vst2_info, plan, options, registry)
    return convert


def _load_patch_file(path: Path) -> Any:
    """Loads the patch defined in a Python file, e.g. one that is being written."""
    import importlib.util
    from abletools.api.patch import PluginPatch
    spec = importlib.util.spec_from_file_location(path.stem, path)
    if spec is None or spec.loader is None:
        raise SystemExit(f"Can't load '{path}'.")
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except Exception as e:
        raise SystemExit(f"Can't load '{path}': {e}")
    patches = [value() for value in vars(module).values() if isinstance(value, type) and issubclass(value, PluginPatch)
               and value is not PluginPatch and value.__module__ == module.__name__]
    if len(patches) != 1:
        raise SystemExit(f"'{path}' should define one patch, but defines {len(patches)}.")
    return patches[0]


def _patch_converter(patch: Any, family: Any, source: Any, target_format: PluginFormat) -> Any:
    if target_format != PluginFormat.VST3:
        raise SystemExit("Patches convert to VST3 for now; leave out --patch to check an AU conversion.")
    metadata = {**family.get_vst2_metadata(), "vst2_plugin_id": source.info.get("unique_id")}
    if not patch.should_apply(metadata):
        raise SystemExit(f"'{patch.name}' doesn't apply to {family.name} (should_apply() is False for {metadata}).")

    def convert(data: bytes) -> Dict[str, bytes]:
        controller = patch.apply_controller(data.hex(), metadata)
        return {"processor": bytes.fromhex(patch.apply(data.hex(), metadata)),
                "controller": bytes.fromhex(controller) if controller else b""}
    return convert


def _choose_converter(family: Any, source: Any, target: Any, identity: bool) -> Tuple[Any, str]:
    """Returns the function that converts VST2 data for a check, and what it is: the VST2 data as it is, the patch
    that converts the plugin already, the patch the harness drafts, or (for AU) the comparison of the test set."""
    from abletools.harness.analysis import compare, make_converter
    from abletools.harness.patchgen import plan_patch
    from abletools.plugins.patch_registry import PatchRegistry

    if target.format == PluginFormat.VST3:
        if identity:
            return (lambda data: {"processor": data, "controller": b""}), "the VST2 data as it is"
        registry = PatchRegistry()
        registry.load_default_patches()
        metadata = {**family.get_vst2_metadata(), "vst2_plugin_id": source.info.get("unique_id")}
        patch = registry.find_patch(metadata)
        how = f"'{patch.name}'" if patch is not None else "the patch the harness drafted"
        if patch is None:
            plan = plan_patch(compare(source, target), family.name, vendor=family.vendor)
            if plan.outcome == "none":
                return (lambda data: {"processor": data, "controller": b""}), "the VST2 data as it is (no patch needed)"
            if plan.outcome != "patch" or plan.code is None:
                raise SystemExit(f"The harness can't draft a patch for {family.name}: {plan.reason}")
            namespace: Dict[str, Any] = {}
            exec(compile(plan.code, f"<patch for {family.name}>", "exec"), namespace)
            patch = next(value() for name, value in namespace.items()
                         if isinstance(value, type) and name.endswith("Patch") and name != "PluginPatch")
        return _patch_converter(patch, family, source, PluginFormat.VST3), how

    comparison = compare(source, target)
    if not comparison.can_convert:
        raise SystemExit(f"The harness can't tell how to convert {family.name} to {target.format}: "
                         f"{' '.join(comparison.notes)}")
    return make_converter(comparison), f"the comparison of the test set ({'; '.join(comparison.describe())})"


def _find_sources(args: Namespace, source: Any) -> List[Any]:
    """Finds VST2 states of a plugin in the folder given with --states-from, other than its default state."""
    from abletools.harness.verify import INDEX_FILE, find_vst2_states
    if not getattr(args, "states_from", None):
        return []
    cache = args.__dict__.setdefault("_sources", {})
    unique_id = source.info.get("unique_id")
    if unique_id not in cache:
        cache[unique_id] = find_vst2_states(Path(args.states_from), unique_id, args.count,
                                            exclude=[source.streams.get("buffer", b"")],
                                            index_path=args.workspace / INDEX_FILE)
        if not cache[unique_id]:
            logging.info(f"No VST2 states of {source.name} in '{args.states_from}', so conversions can't be checked.")
    return cache[unique_id]


def _live_step(args: Namespace):
    def work(harness: Any, _: List[Any]):
        _run_live_step(harness, args)
    _with_harness(args, f"live {args.step}", work, [], needs_accessibility=args.step != "screenshot")


def _run_live_step(harness: Any, args: Namespace):
    from abletools.harness.live_set import read_plugins

    live = harness.live
    step = args.step
    if step == "status":
        print(f"Live (pid {live.pid}), frontmost: {live.is_frontmost()}, title: '{live.get_title()}'")
        print(f"Set opened by the harness: {live.set_path or 'unknown'}")
        for line in live.describe_windows():
            print(f"  {line}")
        dialog = live.find_dialog()
        if dialog is not None:
            print(f"Dialog: {dialog.role} ({dialog.subrole}) '{dialog.title}'")
    elif step == "menus":
        for title, items in live.list_menus():
            print(title)
            for item, enabled in items:
                print(f"  {item}{'' if enabled else '  (disabled)'}")
    elif step == "menu":
        live.menu(*args.path)
    elif step == "open":
        harness.open_set(Path(args.set))
    elif step == "save":
        print(f"Saved '{live.save(force=args.force)}'.")
    elif step == "save-as":
        print(f"Saved '{live.save_as(Path(args.folder), args.name)}'.")
    elif step == "new":
        print(f"Opened the new set '{harness.new_set(Path(args.set))}'.")
    elif step == "add-track":
        index = live.insert_track(args.kind)
        print(f"Inserted track {index + 1}: {', '.join(live.get_track_names())}")
    elif step == "search":
        live.search_browser(args.query)
    elif step == "load-result":
        live.load_search_result(args.index - 1)
    elif step == "load":
        family = _find_family(args.plugin)
        plugin_format = FORMAT_NAMES[args.format]
        variant = family.variants.get(plugin_format)
        if variant is None:
            raise SystemExit(f"{family.name} isn't installed as {plugin_format}.")
        state = harness.add_plugin(variant, query=args.query)
        print(f"Loaded {state.label}: {', '.join(f'{k} {len(v)} bytes' for k, v in state.streams.items())}")
    elif step == "key":
        parts = args.combo.lower().split("+")
        live.key(parts[-1], *parts[:-1])
    elif step == "type":
        live.type_text(args.text)
    elif step == "screenshot":
        path = Path(args.path) if args.path else args.workspace / "screenshots" / \
            f"live-{time.strftime('%Y%m%d-%H%M%S')}.png"
        print(live.screenshot(path, whole_screen=args.screen))
    elif step == "close-plugin-windows":
        print(f"Closed {live.close_plugin_windows()} windows.")
    elif step == "undo":
        live.undo()
    elif step == "ax":
        for window in live.get_windows():
            for line in window.describe(max_depth=args.depth):
                print(line)
        menu_bar = live.ax.get_element("AXMenuBar")
        print("Menu bar:", [item.title for item in menu_bar.get_children()] if menu_bar is not None else "none")
    if step in ("save", "save-as", "new", "open") and live.set_path is not None:
        for plugin in read_plugins(live.set_path):
            print(f"  {plugin.label}: {', '.join(f'{k} {len(v)} bytes' for k, v in plugin.streams.items())}")


def _with_harness(args: Namespace, command: str, work: Any, families: List[Any], needs_accessibility: bool = True):
    """Sets up the controller, Live and the harness, runs some work, and reports how it ended."""
    from abletools.harness import macos
    from abletools.harness.control import Controller, HarnessStopped
    from abletools.harness.live import LiveApp, LiveError
    from abletools.harness.session import Harness

    permissions = macos.check_permissions()
    if needs_accessibility and not permissions.accessibility:
        logging.error(f"The harness needs '{macos.get_host_app_name()}' to be allowed in System Settings > Privacy & "
                      "Security > Accessibility. Run 'abletools harness check --prompt'.")
        sys.exit(1)

    controller = Controller(auto_pause=not args.no_auto_pause, show_panel=not args.no_panel)
    try:
        live = LiveApp(controller)
    except LiveError as e:
        logging.error(e)
        sys.exit(1)
    controller.on_resume = live.activate
    _restore_live_state(live)
    harness = Harness(live, args.workspace.resolve(), args.discard_changes)

    controller.start(command)
    outcome, message = "done", "Finished."
    try:
        work(harness, families)
    except HarnessStopped:
        outcome, message = "stopped", "Stopped by you."
        logging.warning("Stopped.")
    except (LiveError, macos.AutomationError) as e:
        outcome, message = "error", str(e)
        logging.error(e)
        sys.exit(1)
    finally:
        _save_live_state(live)
        controller.finish(outcome, message)


# --- helpers ---

_catalog: List[Any] = []


def _load_catalog() -> List[Any]:
    """Returns the installed VST2 plugins with their other formats (read once per command)."""
    from abletools.harness.catalog import build_catalog
    if _catalog:
        return _catalog
    from abletools.plugins.live_db import LivePluginDB
    from abletools.plugins.patch_registry import PatchRegistry

    registry = PatchRegistry()
    registry.load_default_patches()
    db = LivePluginDB()
    db.open_connection()
    try:
        _catalog.extend(build_catalog(db, registry.get_patches()))
        return _catalog
    finally:
        db.close_connection()


def _find_family(name: str, vst2_from: Optional[str] = None) -> Any:
    families = _load_catalog()
    exact = [family for family in families if family.name.lower() == name.lower()]
    if exact:
        return exact[0]
    if vst2_from:
        return _family_from_set(name, Path(vst2_from))
    pattern = re.compile(name, re.IGNORECASE)
    matches = [family for family in families if pattern.search(family.name)]
    if len(matches) != 1:
        raise SystemExit(f"'{name}' matches {len(matches)} plugins"
                         f"{': ' + ', '.join(f.name for f in matches) if matches else ''}.")
    return matches[0]


def _find_sets(path: Path) -> List[Path]:
    """Returns the sets in a folder, leaving out the harness's own template and verification sets."""
    from abletools.harness.live_set import find_set_files
    return find_set_files(path, skip=("Backup", "verify", ".template"))


def _get_vendor(name: str) -> str:
    """Returns the vendor of an installed VST2 plugin (by any of its names), or '' if it isn't installed."""
    from abletools.harness.catalog import normalize_name
    for family in _load_catalog():
        if any(normalize_name(variant.name, variant.vendor) == normalize_name(name, variant.vendor)
               for variant in family.variants.values()):
            return family.vendor
    return ""


def _choose_families(args: Namespace, include_patched: bool) -> List[Any]:
    """Returns the plugins named on the command line, or the ones chosen with 'plugins --interactive'."""
    families = _load_catalog()
    if args.plugins:
        chosen: List[Any] = []
        for name in args.plugins:
            exact = [family for family in families if family.name.lower() == name.lower()]
            if not exact and getattr(args, "vst2_from", None):
                exact = [_family_from_set(name, Path(args.vst2_from))]
            pattern = re.compile(name, re.IGNORECASE)
            matches = exact or [family for family in families if pattern.search(family.name)]
            if not matches:
                raise SystemExit(f"No installed VST2 plugin matches '{name}'. See 'abletools harness plugins'.")
            # plugins that are named exactly are made even if they have patches or don't need them
            if not exact:
                matches = [family for family in matches if include_patched or
                           (not family.patches and family.compatible_reason is None)]
            chosen += [family for family in matches if family not in chosen]
        return chosen

    selection = _read_selection(args.workspace)
    if selection is None:
        raise SystemExit("Name the plugins, or choose them first with 'abletools harness plugins --interactive'.")
    chosen = [family for family in families if family.name in selection]
    skipped = [family for family in chosen if (family.patches or family.compatible_reason) and not include_patched]
    for family in skipped:
        logging.info(f"Leaving out {family.name}: "
                     f"{'it has a patch already' if family.patches else family.compatible_reason}")
    return [family for family in chosen if family not in skipped]


def _family_from_set(name: str, path: Path) -> Any:
    """Makes the family of a VST2 plugin that isn't installed from a set it is used in."""
    from abletools.harness.catalog import family_from_state
    from abletools.harness.live_set import read_plugins
    from abletools.plugins.live_db import LivePluginDB
    from abletools.plugins.patch_registry import PatchRegistry

    states = [plugin for plugin in read_plugins(path)
              if plugin.format == PluginFormat.VST2 and plugin.name.lower() == name.lower()]
    if not states:
        raise SystemExit(f"'{path.name}' has no VST2 plugin named '{name}'.")
    registry = PatchRegistry()
    registry.load_default_patches()
    db = LivePluginDB()
    db.open_connection()
    try:
        return family_from_state(states[0], db, registry.get_patches())
    finally:
        db.close_connection()


def _is_todo(family: Any, workspace: Path) -> bool:
    """Whether the harness should look at a plugin: it has another format, needs a patch and wasn't done yet."""
    loadable = [f for f in family.get_formats() if f != PluginFormat.VST2]
    return bool(loadable) and not family.patches and family.compatible_reason is None and \
        _read_report(workspace, family) is None


def _describe_family(family: Any, workspace: Path) -> Tuple[str, Any, str]:
    from abletools.utils.tui_utils import Style
    formats = []
    for plugin_format in PluginFormat:
        variant = family.variants.get(plugin_format)
        if variant is not None:
            formats.append(str(plugin_format))
    note = " · ".join(formats)
    report = _read_report(workspace, family)
    if family.patches:
        return "patched", Style.DIM, f"{note} · {', '.join(family.patches)}"
    if family.compatible_reason is not None:
        return "no patch needed", Style.DIM, note
    if report is not None:
        outcome = report.get("patch", {}).get("outcome", "tested")
        return {"patch": "needs patch", "none": "no patch needed", "unknown": "unclear"}.get(outcome, outcome), \
            Style.CYAN, note
    if not [f for f in family.get_formats() if f != PluginFormat.VST2]:
        return "VST2 only", Style.DIM, note
    return "to do", Style.DEFAULT, note


def _family_details(family: Any, workspace: Path) -> List[Tuple[str, Any]]:
    from abletools.utils.tui_utils import Style
    lines: List[Tuple[str, Any]] = [(f"{family.name} by {family.vendor or 'unknown'}", Style.BOLD), ("", Style.DEFAULT)]
    for plugin_format, variant in family.variants.items():
        lines.append((f"{plugin_format}: {variant.name} {variant.version}".rstrip(), Style.DEFAULT))
        lines.append((f"    {variant.device_id}", Style.DIM))
        if not variant.in_live:
            lines.append(("    Installed, but not in Live's plugin database (yet): Audio Units have to be turned on in "
                          "Live's Settings > Plug-Ins.", Style.DIM))
    if family.patches:
        lines += [("", Style.DEFAULT), (f"Converted by: {', '.join(family.patches)}", Style.DEFAULT)]
    if family.compatible_reason:
        lines += [("", Style.DEFAULT), (family.compatible_reason, Style.DEFAULT)]
    report = _read_report(workspace, family)
    if report is not None:
        lines += [("", Style.DEFAULT), (f"Tested {report.get('created', '')}: {_short(Path(report.get('set', '')))}",
                                        Style.BOLD)]
        for key in ("to_vst3", "to_au"):
            if key in report:
                lines.append((f"VST2 -> {key[3:].upper()}:", Style.DEFAULT))
                lines += [(f"    {line}", Style.DIM) for line in report[key]]
    return lines


def _group_formats(plugins: List[Any]) -> Dict[str, Dict[PluginFormat, Any]]:
    """Groups the plugins of a set by plugin, so that each group has at most one plugin per format.

    In a test set every plugin is the same plugin. Otherwise plugins are grouped by their normalized names.
    """
    from abletools.harness.catalog import normalize_name
    formats = {plugin.format for plugin in plugins}
    names = {normalize_name(plugin.name, "") for plugin in plugins}
    if len(plugins) == len(formats) and len(plugins) > 1:
        # one plugin per format: a test set, even if the names differ between formats (e.g. FabFilter's)
        return {plugins[0].name: {plugin.format: plugin for plugin in plugins}}
    groups: Dict[str, Dict[PluginFormat, Any]] = {}
    for name in sorted(names):
        group = [plugin for plugin in plugins if normalize_name(plugin.name, "") == name]
        groups[group[0].name] = {}
        for plugin in group:
            groups[group[0].name].setdefault(plugin.format, plugin)
    return {name: group for name, group in groups.items() if len(group) > 1}


def _show_plan(name: str, plan: Any, args: Namespace):
    from abletools.harness.patchgen import write_patch
    print(f"{name}: {plan.outcome}")
    for line in plan.reason.splitlines():
        print(f"  {line}")
    if plan.outcome != "patch":
        return
    existing = sorted({patch for member in plan.members for family in _load_catalog()
                       if family.name == member for patch in family.patches})
    if existing:
        print(f"  Already converted by {', '.join(existing)}, so this draft isn't written (two patches for one plugin "
              "would make the converter fail). Compare it with the existing patch instead.")
        return
    if not args.write:
        print(f"  Patch ({_short(plan.path)}, not written; use --write):")
        for line in plan.code.splitlines():
            print(f"    {line}")
        return
    try:
        path = write_patch(plan, args.force)
        print(f"  Wrote {_short(path)}.")
    except FileExistsError as e:
        logging.warning(e)


def _print_test_set(test_set: Any):
    print(f"{test_set.family.name}: {_short(test_set.path)}")
    for plugin_format, state in test_set.plugins.items():
        print(f"  {plugin_format}: {', '.join(f'{k} {len(v)} bytes' for k, v in state.streams.items())}")
    for plugin_format, reason in test_set.failed.items():
        print(f"  {plugin_format}: not added ({reason})")


def _parse_formats(text: str) -> List[PluginFormat]:
    formats: List[PluginFormat] = []
    for name in text.lower().split(","):
        name = name.strip()
        if name not in FORMAT_NAMES:
            raise SystemExit(f"Unknown format '{name}'. Use vst2, vst3 or au.")
        if FORMAT_NAMES[name] not in formats:
            formats.append(FORMAT_NAMES[name])
    return formats


def _read_selection(workspace: Path) -> Optional[List[str]]:
    try:
        with open(workspace / SELECTION_FILE) as f:
            return list(json.load(f))
    except (OSError, ValueError):
        return None


def _write_selection(workspace: Path, names: Sequence[str]):
    workspace.mkdir(parents=True, exist_ok=True)
    with open(workspace / SELECTION_FILE, "w") as f:
        json.dump(list(names), f, indent=2)


def _read_report(workspace: Path, family: Any) -> Optional[Dict[str, Any]]:
    try:
        with open(workspace / family.slug / REPORT_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _write_report(folder: Path, report: Dict[str, Any]):
    with open(folder / REPORT_FILE, "w") as f:
        json.dump(report, f, indent=2)


def _restore_live_state(live: Any):
    """Remembers which set the harness opened in Live between commands, as Live doesn't tell."""
    from abletools.harness.control import _read_json, get_state_dir
    state = _read_json(get_state_dir() / "live.json")
    if state.get("pid") == live.pid and state.get("set_path"):
        path = Path(state["set_path"])
        from abletools.harness.live import _title_matches
        if path.exists() and _title_matches(live.get_title(), path):
            live.set_path = path


def _save_live_state(live: Any):
    from abletools.harness.control import _write_json, get_state_dir
    _write_json(get_state_dir() / "live.json",
                {"pid": live.pid, "set_path": str(live.set_path) if live.set_path else None})


def _short(path: Optional[Path]) -> str:
    if path is None:
        return ""
    text = str(path)
    home = str(Path.home())
    try:
        return os.path.relpath(text) if text.startswith(os.getcwd()) else text.replace(home, "~", 1)
    except ValueError:
        return text
