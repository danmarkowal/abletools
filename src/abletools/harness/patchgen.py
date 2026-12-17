"""Writes draft VST2 to VST3 patches from what the analysis found out about plugins.

A generated patch is a plain Python file like the hand-written ones in abletools/plugins/patches: it strips the VST2
header and footer, checks the sizes stored in them, and puts the VST3 header and footer around what is left. If the
data doesn't have the sizes the patch expects, the patch raises an error, so the converter keeps the VST2 plugin
instead of writing data that the VST3 plugin can't read.

Plugins whose data is laid out the same way (e.g. all of a vendor's plugins) get one patch between them. Values in the
headers that differ between them, like the VST2 unique id inside an .fxb header, are taken from the plugin's metadata
when the patch runs.

These drafts only cover plugins whose formats differ by fixed headers and footers. Anything else needs reasoning about
the data, which is what the plugin-patch skill (.claude/skills/plugin-patch) walks Claude Code through.
"""
import json
import re
import struct
import time


from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple


from abletools.harness.analysis import Comparison, Layout, Relation
from abletools.harness.catalog import slugify
from abletools.harness.live_set import fourcc


PATCHES_DIR = Path(__file__).resolve().parent.parent / "plugins" / "patches"

# a part of a header or footer: ('const', bytes), ('size', format, measures) or ('uid', format) for the plugin's VST2
# unique id
type Part = Tuple[Any, ...]


@dataclass
class PatchPlan:
    """What the harness would do about the VST2 to VST3 conversion of a plugin (or of several that share a patch)."""
    # 'patch' if a patch is needed and can be made, 'none' if the VST3 version reads the VST2 data as it is,
    # 'unknown' if the analysis couldn't explain the VST3 data
    outcome: str = field()
    reason: str = field()
    # the source code of the patch, if one is needed
    code: Optional[str] = field(default=None)
    # where the patch would be saved
    path: Optional[Path] = field(default=None)
    # the plugins the patch is for
    members: List[str] = field(default_factory=lambda: [])


@dataclass
class Member:
    """A plugin that a patch is made for, with what the analysis found out about it."""
    name: str = field()
    vendor: str = field()
    comparison: Comparison = field()
    set_path: Optional[Path] = field(default=None)

    @property
    def unique_id(self) -> int:
        return int(self.comparison.source.info["unique_id"])


def check_patchable(comparison: Comparison) -> Optional[PatchPlan]:
    """Returns why a plugin doesn't need (or can't get) a generated patch, or None if it can get one."""
    if comparison.is_identity:
        return PatchPlan("none", "The VST3 state is the same as the VST2 state, so no patch is needed.")
    if not comparison.relations:
        return PatchPlan("unknown", "The VST2 and VST3 states have nothing in common: " +
                         " ".join(comparison.notes))
    for relation in comparison.relations:
        if relation.target_stream not in ("processor", "controller"):
            return PatchPlan("unknown", f"The VST2 data ends up in '{relation.target_stream}', which patches can't write.")
        if comparison.split is None and not relation.is_plausible:
            return PatchPlan("unknown", "The VST2 and VST3 states differ in content, not just in how they are wrapped "
                             "(e.g. the data is compressed, or the default settings differ), so a patch can't be "
                             "worked out from them. " + " ".join(relation.notes))
        texts = relation.get_texts() if comparison.split is None else []
        if texts:
            return PatchPlan("unknown", "The parts of the states around the shared data contain text ("
                             + ", ".join(repr(text) for text in texts[:3]) + "), so they are likely settings whose "
                             "length changes (e.g. a preset name) rather than a fixed header or footer. A patch with "
                             "fixed sizes would cut them wrongly, so this plugin needs a hand-written patch. "
                             + " ".join(comparison.notes))
    if len(comparison.relations) == 1 and comparison.relations[0].only_adds_juce_private_data:
        return PatchPlan("none", "The VST3 state is the VST2 state followed by JUCE's private data (e.g. the bypass "
                         "state), which JUCE plugins don't need to read their state, so no patch is needed.")
    if not comparison.is_exact and comparison.split is None:
        return PatchPlan("unknown", "The VST2 data explains only part of the VST3 data "
                         f"({comparison.relations[0].unexplained} bytes aren't explained), so the harness can't "
                         "tell how to convert it. Compare the states by hand.")
    return None


def plan_patch(comparison: Comparison, plugin_name: str, set_path: Optional[Path] = None,
               patches_dir: Path = PATCHES_DIR, vendor: str = "") -> PatchPlan:
    """Works out whether a plugin needs a patch, and writes the code for it."""
    blocked = check_patchable(comparison)
    if blocked is not None:
        blocked.members = [plugin_name]
        return blocked
    member = Member(plugin_name, vendor, comparison, set_path)
    code = generate_patch([member], plugin_name, ("ids", [member.unique_id]))
    return PatchPlan("patch", "\n".join(comparison.describe()), code,
                     patches_dir / f"{slugify(plugin_name)}_patch.py", [plugin_name])


def plan_patches(members: List[Member], patches_dir: Path = PATCHES_DIR,
                 vendor_plugins: Optional[Dict[str, List[str]]] = None) -> List[PatchPlan]:
    """Works out the patches for several plugins: plugins whose data is laid out the same way share a patch.

    :param vendor_plugins: The names of the installed plugins of each vendor (lower case). A shared patch applies to
        a whole vendor only if every plugin of that vendor that was compared is laid out the same way; otherwise it
        lists the plugins' unique ids.
    """
    plans: List[PatchPlan] = []
    patchable: List[Member] = []
    # the same plugin can be in several sets; it only counts once
    unique: Dict[Any, Member] = {}
    for member in members:
        unique.setdefault(member.comparison.source.info.get("unique_id") or member.name, member)
    members = list(unique.values())
    for member in members:
        blocked = check_patchable(member.comparison)
        if blocked is not None:
            blocked.members = [member.name]
            plans.append(blocked)
        else:
            patchable.append(member)

    groups: Dict[Tuple[str, Any], List[Member]] = {}
    for member in patchable:
        groups.setdefault((member.vendor.lower(), signature(member.comparison)), []).append(member)
    for (vendor, _), group in groups.items():
        if len(group) == 1:
            member = group[0]
            code = generate_patch(group, member.name, ("ids", [member.unique_id]))
            plans.append(PatchPlan("patch", "\n".join(member.comparison.describe()), code,
                                   patches_dir / f"{slugify(member.name)}_patch.py", [member.name]))
            continue
        # the whole vendor shares the patch if none of its compared plugins is laid out differently
        others = [other for other in members if other.vendor.lower() == vendor and other not in group]
        vendor_name = group[0].vendor
        if vendor and not others:
            name, matcher = vendor_name, ("vendor", vendor_name)
        else:
            name = f"{vendor_name or group[0].name} ({', '.join(member.name for member in group)})"
            matcher = ("ids", [member.unique_id for member in group])
        code = generate_patch(group, name, matcher)
        reason = (f"{len(group)} plugins are laid out the same way, so they share a patch: "
                  f"{', '.join(member.name for member in group)}.\n" + "\n".join(group[0].comparison.describe()))
        plans.append(PatchPlan("patch", reason, code, patches_dir / f"{slugify(vendor_name or group[0].name)}_patch.py",
                               [member.name for member in group]))
    return plans


def signature(comparison: Comparison) -> Tuple[Any, ...]:
    """Describes how a plugin's data is converted, without what is specific to the plugin, so that plugins that are
    converted the same way have the same signature."""
    unique_id = int(comparison.source.info.get("unique_id") or 0)
    relations = []
    for relation in comparison.relations:
        relations.append((relation.target_stream, relation.source_part,
                          _source_signature(relation.source_header), _source_signature(relation.source_footer),
                          tuple(get_parts(relation.target_header, unique_id)),
                          tuple(get_parts(relation.target_footer, unique_id))))
    return (comparison.split, tuple(relations))


def get_parts(layout: Layout, unique_id: int) -> List[Part]:
    """Splits a header or footer into constants, sizes and the plugin's VST2 unique id (where it appears)."""
    parts: List[Part] = []
    raw_id = {fmt: struct.pack(fmt, unique_id & 0xFFFFFFFF) for fmt in (">I", "<I")}
    for f in layout.fields:
        if f.kind == "size":
            parts.append(("size", f.format, f.measures))
            continue
        constant = f.raw
        while constant:
            found = [(constant.find(raw), fmt) for fmt, raw in raw_id.items() if raw in constant]
            if not found or unique_id == 0:
                parts.append(("const", constant))
                break
            offset, fmt = min(found)
            if offset > 0:
                parts.append(("const", constant[:offset]))
            parts.append(("uid", fmt))
            constant = constant[offset + 4:]
    return parts


def generate_patch(members: Sequence[Member], name: str, matcher: Tuple[str, Any]) -> str:
    """Writes the code of a patch for plugins that are converted the same way (see signature).

    :param matcher: ('vendor', <vendor>) to apply to all of a vendor's plugins, or ('ids', [<unique id>, ...]).
    """
    first = members[0]
    comparison = first.comparison
    relations = {relation.target_stream: relation for relation in comparison.relations}
    class_name = _class_name(name)

    lines: List[str] = []
    lines.append(f'"""Converts {name} from VST2 to VST3.')
    lines.append("")
    lines.append(f"Drafted by the abletools harness on {time.strftime('%Y-%m-%d')} from the states that Live saved for:")
    for member in members:
        origin = f" in '{member.set_path.name}'" if member.set_path is not None else ""
        vst2 = member.comparison.source
        lines.append(f"    {member.name}{origin}: VST2 {_describe_streams(vst2.streams)}"
                     f"{' (' + vst2.info['chunk_type'] + ')' if vst2.info.get('chunk_type') else ''}, "
                     f"VST3 {_describe_streams(member.comparison.target.streams)}")
    lines.append("")
    for line in comparison.describe():
        lines += _wrap_docstring(line)
    lines.append('"""')
    body = _generate_body(comparison, relations)
    typing_names = ["Any", "Dict"] + (["Optional"] if "controller" in relations else []) + \
        (["Tuple"] if comparison.split == "vst2wrapper" else [])
    if "struct." in "\n".join(body):
        lines.append("import struct")
    lines.append(f"from typing import {', '.join(typing_names)}")
    lines.append("")
    lines.append("from abletools.api.patch import PluginPatch")
    lines.append("")
    lines.append("")
    if matcher[0] == "vendor":
        lines.append(f"VENDOR = {json.dumps(matcher[1])}")
    else:
        lines.append("# the VST2 unique ids of the plugins this patch is for")
        lines.append("VST2_UNIQUE_IDS = {")
        for member in members:
            lines.append(f"    {member.unique_id},  # {member.name} ('{fourcc(member.unique_id)}')")
        lines.append("}")
    lines.append("")
    lines.append("")
    lines.append(f"class {class_name}(PluginPatch):")
    lines.append("    @property")
    lines.append("    def name(self) -> str:")
    lines.append(f"        return {json.dumps(name + ' Patch')}")
    lines.append("")
    lines.append("    def should_apply(self, metadata: Dict[str, Any]) -> bool:")
    if matcher[0] == "vendor":
        lines.append('        return metadata.get("plugin_vendor", "").lower() == VENDOR.lower()')
    else:
        lines.append('        return metadata.get("vst2_plugin_id") in VST2_UNIQUE_IDS')
    lines.append("")
    lines.append("    def apply(self, hex_data: str, metadata: Dict[str, Any]) -> str:")
    if "processor" in relations:
        lines.append("        return _make_processor_state(bytes.fromhex(hex_data), metadata).hex().upper()")
    else:
        lines.append("        # this plugin keeps its state in the controller state")
        lines.append('        return ""')
    if "controller" in relations:
        lines.append("")
        lines.append("    def apply_controller(self, hex_data: str, metadata: Dict[str, Any]) -> Optional[str]:")
        lines.append("        return _make_controller_state(bytes.fromhex(hex_data), metadata).hex().upper()")
    lines += body
    return "\n".join(lines) + "\n"


def write_patch(plan: PatchPlan, force: bool = False) -> Path:
    if plan.code is None or plan.path is None:
        raise ValueError("There is no patch to write.")
    if plan.path.exists() and not force:
        raise FileExistsError(f"'{plan.path}' exists already. Use --force to replace it.")
    plan.path.parent.mkdir(parents=True, exist_ok=True)
    plan.path.write_text(plan.code)
    return plan.path


def scaffold_patch(name: str, members: Sequence[Tuple[str, int]], vendor: Optional[str] = None,
                   controller: bool = False) -> str:
    """Writes the skeleton of a hand-written patch, to be filled in after looking at the plugins' data.

    :param members: The (name, VST2 unique id) of each plugin the patch is for.
    :param vendor: Apply the patch to all of this vendor's plugins instead of the listed ones.
    """
    lines = [f'"""Converts {name} from VST2 to VST3.', "",
             "How the states differ (fill in what you found, e.g. with 'abletools harness diff'):",
             "    VST2: ...", "    VST3: ...", '"""',
             "import struct", "from typing import Any, Dict, Optional", "",
             "from abletools.api.patch import PluginPatch", "", ""]
    if vendor:
        lines.append(f"VENDOR = {json.dumps(vendor)}")
        lines.append(f"# tested with: {', '.join(member for member, _ in members)}")
    else:
        lines.append("# the VST2 unique ids of the plugins this patch is for")
        lines.append("VST2_UNIQUE_IDS = {")
        for member, unique_id in members:
            lines.append(f"    {unique_id},  # {member} ('{fourcc(unique_id)}')")
        lines.append("}")
    lines += ["", "", f"class {_class_name(name)}(PluginPatch):",
              "    @property", "    def name(self) -> str:", f"        return {json.dumps(name + ' Patch')}", "",
              "    def should_apply(self, metadata: Dict[str, Any]) -> bool:"]
    lines.append('        return metadata.get("plugin_vendor", "").lower() == VENDOR.lower()' if vendor else
                 '        return metadata.get("vst2_plugin_id") in VST2_UNIQUE_IDS')
    lines += ["", "    def apply(self, hex_data: str, metadata: Dict[str, Any]) -> str:",
              "        data = bytes.fromhex(hex_data)",
              "        # TODO: turn the VST2 data into the VST3 processor state. Raise ValueError if the data isn't laid",
              "        # out as expected, so that the converter keeps the VST2 plugin instead of writing broken data.",
              "        return data.hex().upper()"]
    if controller:
        lines += ["", "    def apply_controller(self, hex_data: str, metadata: Dict[str, Any]) -> Optional[str]:",
                  "        # TODO: the VST3 controller state, or None to leave it empty",
                  "        return None"]
    lines += ["", "", "def _check_size(data: bytes, offset: int, fmt: str, expected: int):",
              '    """Raises ValueError if the integer at an offset isn\'t the expected size."""',
              "    (actual,) = struct.unpack_from(fmt, data, offset)",
              "    if actual != expected:",
              '        raise ValueError("Expected the size {} at offset {}, found {}.".format(expected, offset, actual))']
    return "\n".join(lines) + "\n"


def _source_signature(layout: Layout) -> Tuple[Any, ...]:
    # constants in the VST2 header are only stripped, so their values don't matter, only where the sizes are
    return tuple((f.kind, len(f.raw), f.format, f.measures) for f in layout.fields)


def _generate_body(comparison: Comparison, relations: Dict[str, Relation]) -> List[str]:
    """Generates the functions that make the VST3 states."""
    unique_id = int(comparison.source.info.get("unique_id") or 0)
    lines: List[str] = []
    if comparison.split == "vst2wrapper":
        lines += _generate_wrapper_split()
    for stream in ("processor", "controller"):
        relation = relations.get(stream)
        if relation is not None:
            lines += _generate_maker(stream, relation, comparison.split, unique_id)
    if any("_check_size(" in line for line in lines):
        lines += _generate_check_size()
    return lines


def _generate_maker(stream: str, relation: Relation, split: Optional[str], unique_id: int) -> List[str]:
    lines = ["", "", f"def _make_{stream}_state(data: bytes, metadata: Dict[str, Any]) -> bytes:"]
    if split == "vst2wrapper":
        index = 0 if relation.source_part == "component" else 1
        lines.append(f"    data = _split_vst2_wrapper(data)[{index}]")

    header, footer = relation.source_header, relation.source_footer
    if header.fields or footer.fields:
        lines.append(f"    # the VST2 data has a {header.length}-byte header and a {footer.length}-byte footer "
                     "that VST3 doesn't have:" if footer.fields else
                     f"    # the VST2 data starts with a {header.length}-byte header that VST3 doesn't have:")
        lines += [f"    #     header {line}" for line in header.describe()]
        lines += [f"    #     footer {line}" for line in footer.describe()]
        lines.append(f"    if len(data) < {header.length + footer.length}:")
        lines.append('        raise ValueError("The VST2 data is too short ({} bytes).".format(len(data)))')
        end = f"len(data) - {footer.length}" if footer.length else "len(data)"
        lines.append(f"    payload = data[{header.length}:{end}]")
        lines += _generate_checks(header, "0")
        lines += _generate_checks(footer, f"len(data) - {footer.length}")
    else:
        lines.append("    payload = data")

    target_header = get_parts(relation.target_header, unique_id)
    target_footer = get_parts(relation.target_footer, unique_id)
    if not (target_header or target_footer):
        if lines[-1] == "    payload = data":
            lines[-1] = "    return data"
        else:
            lines.append("    return payload")
        return lines
    if relation.target_header.fields:
        lines.append(f"    # the VST3 data starts with a {relation.target_header.length}-byte header:")
        lines += [f"    #     {line}" for line in relation.target_header.describe()]
    if relation.target_footer.fields:
        lines.append(f"    # the VST3 data ends with a {relation.target_footer.length}-byte footer:")
        lines += [f"    #     {line}" for line in relation.target_footer.describe()]
    if any(part[0] == "uid" for part in target_header + target_footer):
        lines.append("    # (the plugin's VST2 unique id appears in it too, so it is taken from the metadata)")
    extra = relation.target_header.length + relation.target_footer.length
    lines.append(f"    header = {_build_expression(target_header, extra, True)}")
    lines.append(f"    footer = {_build_expression(target_footer, extra, False)}")
    lines.append("    return header + payload + footer")
    return lines


def _generate_checks(layout: Layout, start: str) -> List[str]:
    lines: List[str] = []
    for f in layout.fields:
        if f.kind != "size":
            continue
        offset = f"{start} + {f.offset}" if start != "0" else str(f.offset)
        expected = "len(payload)" if f.measures == "payload" else f"len(data) - ({offset} + {len(f.raw)})"
        lines.append(f'    _check_size(data, {offset}, "{f.format}", {expected})')
    return lines


def _build_expression(parts: List[Part], extra: int, is_header: bool) -> str:
    """Returns a Python expression that builds the bytes of a VST3 header or footer."""
    if not parts:
        return 'b""'
    footer_length = sum(_part_length(part) for part in parts)
    expressions: List[str] = []
    offset = 0
    for part in parts:
        if part[0] == "const":
            expressions.append(f'bytes.fromhex("{part[1].hex()}")')
        elif part[0] == "uid":
            expressions.append(f'struct.pack("{part[1]}", metadata["vst2_plugin_id"] & 0xFFFFFFFF)')
        elif part[2] == "payload":
            expressions.append(f'struct.pack("{part[1]}", len(payload))')
        elif is_header:
            # the number of bytes after a field in the header depends on the size of the payload
            expressions.append(f'struct.pack("{part[1]}", len(payload) + {extra - (offset + _part_length(part))})')
        else:
            # the number of bytes after a field in the footer doesn't
            expressions.append(f'struct.pack("{part[1]}", {footer_length - (offset + _part_length(part))})')
        offset += _part_length(part)
    if len(expressions) == 1:
        return expressions[0]
    return "(" + "\n              + ".join(expressions) + ")"


def _part_length(part: Part) -> int:
    if part[0] == "const":
        return len(part[1])
    return struct.calcsize(part[1])


def _generate_wrapper_split() -> List[str]:
    return ["", "",
            "def _split_vst2_wrapper(data: bytes) -> Tuple[bytes, bytes]:",
            '    """Splits VST2 data saved by the VST3 SDK\'s VST2 wrapper into the processor (component) and controller',
            "    states. The wrapper writes the size of each state as a 64-bit little-endian integer, then the states.",
            '    """',
            "    if len(data) < 16:",
            '        raise ValueError("The VST2 data is too short ({} bytes).".format(len(data)))',
            '    component_size, controller_size = struct.unpack_from("<qq", data)',
            "    if component_size < 0 or controller_size < 0 or 16 + component_size + controller_size != len(data):",
            '        raise ValueError("The VST2 data is not in the format of the VST2 wrapper.")',
            "    return data[16:16 + component_size], data[16 + component_size:]"]


def _generate_check_size() -> List[str]:
    return ["", "",
            "def _check_size(data: bytes, offset: int, fmt: str, expected: int):",
            '    """Raises ValueError if the integer at an offset isn\'t the expected size, i.e. the data isn\'t laid out as',
            '    this patch expects."""',
            "    (actual,) = struct.unpack_from(fmt, data, offset)",
            "    if actual != expected:",
            '        raise ValueError("Expected the size {} at offset {}, found {}.".format(expected, offset, actual))']


def _describe_streams(streams: dict) -> str:
    return ", ".join(f"{name} {len(data)} bytes" for name, data in streams.items())


def _class_name(plugin_name: str) -> str:
    words = re.findall(r"[A-Za-z0-9]+", plugin_name)
    name = "".join(word[:1].upper() + word[1:] for word in words) or "Plugin"
    if name[0].isdigit():
        name = "Plugin" + name
    return f"{name}Patch"


def _wrap_docstring(line: str, width: int = 116) -> List[str]:
    indent = len(line) - len(line.lstrip())
    words = line.split()
    wrapped: List[str] = []
    current = " " * indent
    for word in words:
        if len(current) + len(word) + 1 > width and current.strip():
            wrapped.append(current.rstrip())
            current = " " * (indent + 4)
        current += word + " "
    if current.strip():
        wrapped.append(current.rstrip())
    return wrapped or [""]
