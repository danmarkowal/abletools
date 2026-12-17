# abletools

CLI tools for Ableton Live (Python 3.14, `pip install -e '.[harness]'`). Entry point: `abletools` (`src/abletools/cli.py`).

- `src/abletools/plugins/`: the VST2 to VST3 converter (`abletools convert`). Patches that translate a plugin's data
  are in `plugins/patches/` and are loaded automatically; their API is `src/abletools/api/patch.py`.
- `src/abletools/harness/`: `abletools harness`, which controls a running Ableton Live 12 on macOS (Accessibility API)
  to make test sets, show plugin data in each format and check conversions in Live.
- Tests: `python -m unittest discover tests`.

To make or fix a patch for a plugin, follow the **plugin-patch** skill (`.claude/skills/plugin-patch/SKILL.md`). In
short: never change the user's own sets, use Live as little as possible (test sets and checks are reused; don't pass
`--recreate`/`--recheck` without a reason), reason about the data with `harness diff`, `inspect --decode` and `states`
instead of one-off scripts, prefer one patch for plugins that share a layout, and only call a patch done once
`harness verify --patch` shows that real states survive.
