# Abletools

CLI tools for Ableton Live.

## Installation

```bash
git clone https://github.com/danmarkowal/abletools.git
cd abletools
pip3 install -e .
```

## Converting VST2 plugins

```bash
abletools plugin-usage ~/Music/Projects --interactive   # which plugins your sets use, and what to install
abletools convert ~/Music/Projects --interactive        # see what converting each set would do, and convert it
abletools convert "My Song.als"                         # convert one set
```

In the interactive views (`convert`, `plugin-usage` and `sample-usage` with `--interactive`), press `L` to open the
selected project (or the project the selected plugin or sample is in) in Live, and `o` to show it in Finder or Explorer.

`abletools convert` replaces the VST2 plugins in a set with their VST3 versions and saves the result next to it as
`<name> (Converted <date>).als`; the original is never changed. In the default `necessary` mode only VST2 plugins that
aren't installed are converted, `--mode all` converts every VST2 plugin that has a newer version.

On macOS, VST2 plugins without a VST3 version are converted to their **Audio Units** instead, e.g. Xfer's
LFOTool and Dimension Expander, whose VST2 versions don't run on Apple silicon. The settings are put into the Audio
Unit's state the way it reads them; this works for Audio Units built with JUCE (e.g. Valhalla, Output) and FabFilter's,
and for VST2 plugins wrapped as Audio Units (e.g. Xfer's) once Live has loaded the Audio Unit at least once (Live then
keeps its default state, which the converter needs). The converter says when an Audio Unit can't be used. Use
`--no-au` to only convert to VST3 (in the interactive browser, press `a`). Live 12 doesn't list Audio Units in its
plugin database, so they are found among the installed components (`/Library/Audio/Plug-Ins/Components` and
`~/Library/Audio/Plug-Ins/Components`); turn them on in Live's *Settings › Plug-Ins* to load them.

## Making patches for your plugins

`abletools convert` replaces the VST2 plugins in your sets with their VST3 versions. Some plugins save their settings a
little differently in each format, so the converter needs a *patch* to translate their data
(`src/abletools/plugins/patches/`). If a plugin loses its settings when it is converted, it needs one.

Working out what a patch has to do means comparing the raw data a plugin saves in each format and reasoning about it,
which is what [Claude Code](https://claude.com/claude-code) is good at. This repository comes with a Claude Code skill
that walks it through the whole process, using the harness below to control Ableton Live.

### With Claude Code (recommended)

1. Install abletools with the harness (macOS only), and open Ableton Live 12:

   ```bash
   git clone https://github.com/danmarkowal/abletools.git
   cd abletools
   pip3 install -e '.[harness]'
   ```

2. Start Claude Code in the `abletools` folder (`claude`) and ask for a patch, e.g.:

   ```
   /plugin-patch Make a patch for ValhallaDelay. My Live projects are in ~/Music/Projects.
   ```

   or for all plugins of a vendor (`/plugin-patch all my Kilohearts plugins`). You can also just describe the problem
   ("FabFilter Pro-C 2 loses its settings when I convert my sets").

Claude then checks that the harness can control Live (macOS will ask you to allow the app that runs your terminal under
*System Settings › Privacy & Security › Accessibility*), makes test sets with the plugin in each format, compares the
data, checks whether the plugin needs a patch at all, writes one if it does, and proves in Live that the converted
plugin keeps its settings. Tell it where your Live projects are: it uses VST2 states from them (only reading them) to
check that real settings survive, not just the default ones. Plugins whose data is laid out the same way, like most
plugins of one vendor, get a single patch.

While Live is being controlled, a small panel shows what is going on. Using the mouse or keyboard pauses it; click
*Resume* or *Stop* in the panel. Your own sets are never changed: everything the harness makes is in `test-projects/`
(ignored by git). Test sets and checks are reused, so Live is only used when something new has to be loaded.

If the patch works for you, please consider opening a pull request with it so that others can convert that plugin too.

### By hand

The skill's instructions are in [.claude/skills/plugin-patch/SKILL.md](.claude/skills/plugin-patch/SKILL.md); the same
steps work without Claude Code:

```bash
abletools harness check --prompt                                   # permissions and Live
abletools harness plugins --interactive                            # installed plugins; tick the ones to look at
abletools harness run "kHs Gain" "kHs Haas" --states-from ~/Music/Projects   # test sets, comparison, checks in Live
abletools harness diff test-projects/khs_gain                      # what the formats share and what's around it
abletools harness inspect test-projects/khs_gain --decode          # the data decoded (plists, .fxp, ZIP, XML, ...)
abletools harness states "kHs Gain" --from ~/Music/Projects        # real VST2 states: what changes between them
abletools harness new-patch "kHs Gain" "kHs Haas" --vendor         # a patch skeleton to fill in
abletools harness verify "kHs Gain" "kHs Haas" --patch src/abletools/plugins/patches/kilohearts_patch.py \
    --states-from ~/Music/Projects                                 # does the plugin keep converted states?
```

## Plugin patch harness (macOS)

`abletools harness` controls a running Ableton Live 12 to make test sets with the same plugin in several formats
(VST2, VST3, AU), shows how Live saved each one, drafts patches where the formats only differ by fixed headers and
footers, and checks in Live whether plugins keep converted states.

It drives Live through the macOS Accessibility API (Live 12 exposes its browser, tracks, menus and dialogs to it) and
keys posted straight to Live's process, so it doesn't matter where Live's window is or whether it is fullscreen. Every
step is checked by saving the set and reading it back.

### Setup

```bash
pip3 install -e '.[harness]'
abletools harness check --prompt
```

`check --prompt` asks macOS for the permissions the harness needs: the app that runs your terminal (e.g. Terminal or
Visual Studio Code) has to be allowed under *System Settings › Privacy & Security › Accessibility*, and under
*Screen & System Audio Recording* for screenshots. To work with Audio Units, turn them on in Live's
*Settings › Plug-Ins*.

### Test sets

A plugin's test set (`test-projects/<plugin>/<plugin>.als`) has one MIDI track per format, named after the format and
the plugin (e.g. *VST3 Portal*), and nothing else. Test sets are made once and then reused: Live is only used to make a
missing test set or to add the formats one is missing, and a plugin update is noticed and the set made again. Checks in
Live (`run --states-from`, `verify`) are batched: all of them go into one set in `test-projects/verify/`, which Live
opens once, and a check that was done before is answered from the set Live saved then. `--recreate` and `--recheck`
force Live to do them again, which is only needed if something went wrong.

### Taking back control

While the harness uses Live, a small panel floats above all windows (also over a fullscreen Live) and shows what it is
doing. Pressing a key, clicking, scrolling or moving the pointer pauses the harness; click *Resume* or *Stop* in the
panel. The harness never throws away unsaved changes to your own sets: if Live asks whether to save them, it cancels and
stops (unless you pass `--discard-changes`).

### Other commands

```bash
# compare all plugins in a folder of test sets, and draft patches (one per group of plugins laid out the same way)
abletools harness compare test-projects
abletools harness patch test-projects --write

# Audio Units: check whether an AU reads converted VST2 data
abletools harness verify "ValhallaRoom" --target au --states-from ~/Music/Projects

# check the converter itself: convert copies of the VST2 tracks with 'abletools convert's code (for Audio Units, the
# whole device is replaced), let Live open them and see whether the plugins kept their settings
abletools harness verify LFOTool "FabFilter Pro-Q 3" --target au --converter --states-from ~/Music/Projects

# VST2 plugins that aren't installed (e.g. Intel-only plugins on Apple silicon): take the VST2 state from a set
abletools harness create DimensionExpander --vst2-from "My Song.als"
abletools harness verify DimensionExpander --target au --vst2-from "My Song.als"
```

Single steps in Live (open, save, add a track, load a plugin, screenshot, ...) are available as
`abletools harness live <step>`.
