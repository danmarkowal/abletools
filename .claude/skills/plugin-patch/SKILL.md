---
name: plugin-patch
description: Make (or fix) an abletools converter patch so that a plugin's VST2 data converts to its VST3 version without losing its settings, using the harness to control Ableton Live. Use when the user wants a patch for a plugin or a vendor's plugins, asks why a converted plugin lost its settings, or asks whether a plugin needs a patch at all.
---

# Making a converter patch

`abletools convert` swaps VST2 plugins in Live sets for their VST3 versions. Many plugins save their state slightly
differently in each format (a header, a size field, a second stream), and a **patch**
(`src/abletools/plugins/patches/*.py`) turns the VST2 data into what the VST3 version expects. Your job is to find out,
from real data, whether a plugin needs a patch and what it must do, write it, and prove in Live that it works.

The harness (`abletools harness ...`) does the mechanical parts: it makes test sets in Live with the plugin in each
format, shows their data side by side and decoded, and checks in Live whether the plugin keeps converted states. **The
reasoning about the bytes is yours.** Don't write one-off scripts to look at plugin data; the commands below show it.

## Rules

- **Never change the user's own sets.** `--states-from` / `--from` only read them. Everything the harness writes is in
  `test-projects/` (ignored by git).
- **Use Live as little as possible.** Every step that opens a set makes Live load plugins and takes over the user's
  computer. Test sets are reused and checks are cached automatically, so running a command again is cheap; never pass
  `--recreate` or `--recheck` unless something is actually wrong (e.g. a set is broken). Put everything you want to
  check into one `run` or `verify` call (it takes several plugins and checks them all in one set). Reason from the files
  already saved (`test-projects/<plugin>/<plugin>.als`, `test-projects/verify/*.als`) before asking Live for more.
- While the harness uses Live, a panel shows what it does, and touching the mouse or keyboard pauses it. If a command
  waits because it paused, tell the user to click Resume in the panel (or ask whether to stop).
- Only write patches that you have seen work in Live, and say so. If you can't make one work, say what you found.

## 1. Set up

```bash
abletools harness check          # permissions, Live running, which formats Live's browser lists
```

If permissions are missing, run `abletools harness check --prompt` and ask the user to allow the app that runs this
terminal under System Settings > Privacy & Security > Accessibility (and Screen & System Audio Recording). Live 12 must
be running. Ask the user where their Live projects are if you don't know (for real VST2 states, see step 3).

## 2. Find the plugin(s)

```bash
abletools harness plugins        # installed VST2 plugins, their VST3/AU versions, existing patches
```

Plugins that already have a patch, or that load VST2 data natively (e.g. Serum; see `NATIVELY_COMPATIBLE` in
`harness/catalog.py`), don't need one. **Think in families**: plugins of one vendor built on the same framework usually
save their state the same way (all Kilohearts plugins share `khs_patch.py`). When the user asks about one plugin, look
at whether its siblings share the layout, and when they ask about a vendor, pick 2-3 different plugins of it.

## 3. Survey

```bash
abletools harness run "<plugin>" ["<sibling>" ...] --states-from "<projects folder>"
```

For each plugin this makes (or reuses) a test set with one MIDI track per format, compares the formats, and checks in
Live, all in one set: does the VST3 version read the VST2 data **as it is** (then no patch is needed), does a drafted
patch work, does the AU read converted data. Plugins laid out the same way get one shared draft. Outcomes:

- `no patch needed (checked in Live)`: done; tell the user. Consider adding the plugin to `NATIVELY_COMPATIBLE`.
- `needs a patch (the draft works in Live)`: the draft is printed (and written with `--write`). Review it like your own
  code: does it hold for states other than the default one (step 4)? Then write it.
- `needs a hand-written patch`: go to step 4.
- `couldn't tell`: the user's VST2 states are too close to the default; ask for a set where the plugin's settings were
  changed, or verify with `--vst2-from <set>`.

VST2 states only prove something if they differ from the default state, which is why `--states-from` matters. Without
it the survey can only compare default states. For a plugin whose VST2 version isn't installed (e.g. Intel-only on Apple
silicon), add `--vst2-from "<a set that uses it>"`.

## 4. Look at the data and work out the conversion

```bash
abletools harness diff test-projects/<slug>                 # shared blocks + bytes around them, sizes read as integers
abletools harness inspect test-projects/<slug> --decode     # plists, .fxp/.fxb, ZIP, zlib, XML/JSON, decoded
abletools harness states "<plugin>" --from "<projects>" --decode   # real VST2 states: what changes between them?
```

Questions to answer:

1. Is the VST2 data inside the VST3 data byte for byte? Where, and what is around it?
2. Are the bytes around it constant, sizes (of the payload, or of what follows), or values specific to the plugin (its
   VST2 unique id, a version)? `diff` reads the integers for you (`LE = source size`).
3. Does anything change length between states (preset names, instance names, lists)? Compare several real states with
   `states`. A patch must never cut at fixed offsets through data that changes length; parse it instead.
4. Which VST3 stream does it belong in? `ProcessorState` (what `apply()` returns) or `ControllerState`
   (`apply_controller()`); some plugins split their VST2 data between the two.
5. Does the same layout hold for the plugin's siblings? Then one patch can cover them (match by vendor or by a set of
   unique ids, and take plugin-specific values from `metadata`).

### Patterns seen so far

| Plugins | VST2 data | VST3 data | Patch |
|---|---|---|---|
| JUCE plugins (Portal, soothe2) | the state | state + `JUCEPrivateData` footer (bypass) | none: JUCE reads it without the footer |
| JUCE plugins that replace VST2 (ValhallaRoom, Infiltrator) | the state | `VstW` header + `.fxb` (`CcnK`/`FBCh`, fxID = VST2 unique id) + JUCE footer | none: they read raw VST2 data too (checked) |
| Kilohearts | the state (new versions: a ZIP with `state.json`; old: a binary format) | `u32le 1` + `u32le size` + state | `khs_patch.py` (vendor-wide) |
| VST3 SDK's VST2 wrapper (AIR Xpand!2) | `i64le component size` + `i64le controller size` + both states | processor + controller states | split them (`xpand2_patch.py` puts both in the processor state, which also works) |
| FabFilter (Pro-Q 3) | `FFBS` parameters + `FQ3p` block (preset and instance names, varies in length) | processor: `FFBS` + `FFpr`; controller: `FQ3p` + `FFed` | none: the VST3 version reads raw VST2 data (checked) |
| Xfer Serum | two zlib streams + `u32le` size of the first | same layout, different content | none (natively compatible) |
| iZotope Ozone Imager 2 | 4-byte header + state | state | `imager_2_patch.py` |

Audio Units keep the VST2 state in their ClassInfo plist: `jucePluginState` (JUCE), `FabFilterPluginState`,
`vstdata` (an `.fxp`: `FPCh` with the chunk, or `FxCk` with the parameters for plugins without chunks, like
DimensionExpander), or `Processor State` + `Controller State` (VST3 SDK wrapper). Live saves VST2 plugins without
chunks as programs of a 28-byte name and little-endian float32 parameters. The converter converts VST2 plugins without
a VST3 version to their Audio Units (`src/abletools/plugins/audio_units.py` and `au_converter.py`; no patches): the
first three layouts are handled there, the VST3 SDK wrapper isn't (Xpand!2's AU resets). If an Audio Unit stores its
state another way, extend `audio_units.py` rather than writing a patch, and check it with
`verify <plugin> --target au --converter` (which converts with the converter's own code, whole device and all; add
`--no-default-state` to check Audio Units Live hasn't loaded yet).

## 5. Write the patch

```bash
abletools harness new-patch "<plugin>" ["<sibling>" ...] [--vendor] [--controller]
```

writes a skeleton in `src/abletools/plugins/patches/` (loaded by the converter automatically). Fill it in:

- `should_apply(metadata)`: match the VST2 unique id(s) (`metadata["vst2_plugin_id"]`), or the vendor
  (`metadata["plugin_vendor"]`) for a vendor-wide patch. Make sure no other patch matches the same plugins.
- `apply(hex_data, metadata)` returns the VST3 processor state as hex; `apply_controller(...)` returns the controller
  state (or `None`). The metadata keys are listed in `src/abletools/api/patch.py`.
- Check what you rely on (sizes, magic bytes) and raise `ValueError` if the data isn't laid out as expected: the
  converter then keeps the VST2 plugin instead of writing data the VST3 plugin can't read.
- Document in the docstring what the formats look like and which plugins and states you checked.

Existing patches (`khs_patch.py`, `xpand2_patch.py`, `imager_2_patch.py`) are good examples of the style.

## 6. Prove it works

```bash
abletools harness verify "<plugin>" ["<sibling>" ...] --patch src/abletools/plugins/patches/<file>.py \
    --states-from "<projects folder>"
```

All plugins and states go into one set that Live opens once. Verdicts per state:

- `kept`: the plugin saved what it was given (settings compared one by one for XML/JSON states).
- `read`: the plugin saved its state in another format (e.g. it upgraded an old one), with settings that aren't its
  defaults: it read the data.
- `reset`: it went back to its default state: the conversion is wrong.
- `changed`: neither: look at what it saved (the set is in `test-projects/verify/`). E.g. FabFilter plugins replace
  the preset and instance names in their state with the host's (the track name), so they come out as `changed` with
  every setting kept.
- `inconclusive`: the state was the default one, so the check proves nothing.

Then run the tests (`python -m unittest discover tests`) and tell the user what the patch does, which plugins and states
it was checked with, and what is still open.
