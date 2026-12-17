"""Shows plugin data in ways that make it easy to reason about: decoded, and side by side across formats.

These are the views Claude Code (or a person) needs to work out how a plugin's formats differ, so that nobody has to
write one-off scripts to look at the bytes: see the plugin-patch skill (.claude/skills/plugin-patch/SKILL.md).
"""
import io
import json
import struct
import zipfile
import zlib


from typing import List, Optional, Tuple


from abletools.plugins import state_formats
from abletools.harness.analysis import find_common_blocks, get_target_views, hexdump, split_vst2_wrapper
from abletools.harness.live_set import PluginState


def decode_lines(data: bytes, max_chars: int = 2000, depth: int = 0) -> List[str]:
    """Decodes plugin data as far as its structure is known: property lists, .fxp/.fxb files, the VST2 wrapper's two
    states, ZIP archives, zlib streams and text (XML or JSON). Unknown data is shown as a hex dump."""
    indent = "    " * depth
    if not data:
        return [f"{indent}(empty)"]
    if depth > 4:
        return [f"{indent}{len(data)} bytes (not decoded further)"]

    class_info = state_formats.parse_class_info(data)
    if class_info is not None:
        lines = [f"{indent}AU ClassInfo property list:"]
        for key, value in class_info.items():
            if isinstance(value, bytes):
                lines.append(f"{indent}  {key}: {len(value)} bytes")
                lines += decode_lines(value, max_chars, depth + 1)
            else:
                lines.append(f"{indent}  {key}: {value!r}"[:200])
        return lines

    container = state_formats.parse_fx(data)
    if container is not None:
        lines = [f"{indent}{container.describe()}"]
        if container.params:
            lines.append(f"{indent}  parameters: {', '.join(f'{value:.6g}' for value in container.params[:64])}")
        for program in container.programs[:8]:
            lines.append(f"{indent}  program '{program.name}': "
                         f"{', '.join(f'{value:.6g}' for value in program.params[:32])}")
        if container.chunk:
            lines += decode_lines(container.chunk, max_chars, depth + 1)
        return lines

    vstw = state_formats.parse_vstw(data)
    if vstw is not None:
        return [f"{indent}'VstW' header (size {vstw[0]}, version {vstw[1]}, bypass {vstw[2]})"] + \
            decode_lines(data[4 + vstw[0]:], max_chars, depth)

    parts = split_vst2_wrapper(data)
    if parts is not None:
        lines = [f"{indent}VST3 SDK VST2 wrapper: processor state {len(parts[0])} bytes, controller state "
                 f"{len(parts[1])} bytes"]
        for name, part in (("processor", parts[0]), ("controller", parts[1])):
            lines.append(f"{indent}  {name}:")
            lines += decode_lines(part, max_chars, depth + 1)
        return lines

    archive = _read_zip(data)
    if archive is not None:
        offset, files = archive
        lines = [f"{indent}ZIP archive at offset {offset}" + (f" (after {offset} bytes: {data[:offset].hex(' ')})"
                                                               if offset else "") + ":"]
        for name, content in files:
            lines.append(f"{indent}  {name}: {len(content)} bytes")
            lines += decode_lines(content, max_chars, depth + 1)
        return lines

    streams = state_formats.find_zlib_streams(data)
    if streams:
        lines = [f"{indent}zlib streams:"]
        for offset, size, uncompressed in streams:
            lines.append(f"{indent}  at offset {offset}: {size} bytes, {uncompressed} bytes uncompressed")
            lines += decode_lines(zlib.decompress(data[offset:offset + size])[:4096], max_chars, depth + 1)
        end = streams[-1][0] + streams[-1][1]
        if end < len(data):
            lines.append(f"{indent}  followed by {len(data) - end} bytes: {data[end:end + 32].hex(' ')}")
        return lines

    text = _find_text(data)
    if text is not None:
        offset, content = text
        prefix = f"{indent}text at offset {offset}" + (f" (after {data[:offset].hex(' ')})" if offset else "") + ":"
        return [prefix] + [f"{indent}  {line}" for line in _shorten(content, max_chars).splitlines()]

    return [f"{indent}{len(data)} bytes of binary data:"] + \
        [f"{indent}  {line}" for line in hexdump(data, 0, min(len(data), 256))]


def diff_lines(source: PluginState, target: PluginState, max_bytes: int = 96) -> List[str]:
    """Lines up the data of a plugin in two formats: the blocks they have in common, and what is around them."""
    source_data = source.streams.get(source.get_main_stream(), b"")
    lines = [f"{source.format} {source.get_main_stream()}: {len(source_data)} bytes"]
    if not source_data:
        return lines + ["(the source is empty)"]
    views = get_target_views(target) or {stream: data for stream, data in target.streams.items()}
    for view, data in views.items():
        lines.append("")
        lines.append(f"{source.format} -> {target.format} {view}: {len(data)} bytes")
        blocks = sorted(find_common_blocks(source_data, data), key=lambda block: block.a_start)
        if not blocks:
            lines.append("    nothing in common (blocks of 32 bytes or more)")
            continue
        covered = sum(block.length for block in blocks)
        lines.append(f"    {len(blocks)} common blocks, {covered} bytes "
                     f"({covered / len(source_data):.0%} of the source, {covered / max(len(data), 1):.0%} of the target):")
        for block in blocks[:12]:
            lines.append(f"      source {block.a_start}-{block.a_start + block.length - 1} = "
                         f"target {block.b_start}-{block.b_start + block.length - 1} ({block.length} bytes)")
        for title, a_range, b_range in _gaps(blocks, len(source_data), len(data)):
            a = source_data[a_range[0]:a_range[1]]
            b = data[b_range[0]:b_range[1]]
            if not a and not b:
                continue
            lines.append(f"    {title}: source {len(a)} bytes at {a_range[0]}, target {len(b)} bytes at {b_range[0]}")
            for label, chunk, start in (("source", a, a_range[0]), ("target", b, b_range[0])):
                if chunk:
                    lines.append(f"      {label}:")
                    lines += [f"        {line}" for line in hexdump(chunk, 0, min(len(chunk), max_bytes))]
                    if len(chunk) > max_bytes:
                        lines.append(f"        ... {len(chunk) - max_bytes} more bytes")
                    numbers = _read_numbers(chunk, len(source_data), len(data), start)
                    if numbers:
                        lines.append(f"        integers: {numbers}")
    return lines


def _gaps(blocks, source_length: int, target_length: int) -> List[Tuple[str, Tuple[int, int], Tuple[int, int]]]:
    """Returns the ranges before, between and after the common blocks, in both pieces of data."""
    gaps = []
    previous_a = previous_b = 0
    for i, block in enumerate(blocks):
        title = "before the first block" if i == 0 else f"between blocks {i} and {i + 1}"
        gaps.append((title, (previous_a, block.a_start), (previous_b, max(previous_b, block.b_start))))
        previous_a, previous_b = block.a_start + block.length, block.b_start + block.length
    gaps.append(("after the last block", (previous_a, source_length), (previous_b, target_length)))
    return gaps


def _read_numbers(chunk: bytes, source_length: int, target_length: int, start: int) -> str:
    """Reads the 32-bit integers at the start of some bytes, marking the ones that equal a size."""
    sizes = {source_length: "source size", target_length: "target size"}
    readings = []
    for offset in range(0, min(len(chunk), 16) - 3, 4):
        little, big = struct.unpack_from("<I", chunk, offset)[0], struct.unpack_from(">I", chunk, offset)[0]
        notes = []
        for value, label in ((little, "LE"), (big, "BE")):
            for size, name in sizes.items():
                if value == size:
                    notes.append(f"{label} = {name}")
                elif 0 < size - value <= 64 and value > 8:
                    notes.append(f"{label} = {name} - {size - value}")
        readings.append(f"@{start + offset}: LE {little} / BE {big}" + (f" ({', '.join(notes)})" if notes else ""))
    return "; ".join(readings)


def _read_zip(data: bytes) -> Optional[Tuple[int, List[Tuple[str, bytes]]]]:
    offset = data.find(b"PK\x03\x04", 0, 64)
    if offset == -1:
        return None
    try:
        with zipfile.ZipFile(io.BytesIO(data[offset:])) as archive:
            return offset, [(name, archive.read(name)) for name in archive.namelist()]
    except (zipfile.BadZipFile, OSError, ValueError):
        return None


def _find_text(data: bytes) -> Optional[Tuple[int, str]]:
    """Finds XML or JSON text near the start of some data, e.g. after JUCE's 'VC2!' header."""
    for marker in (b"<?xml", b"{", b"<"):
        offset = data.find(marker, 0, 64)
        if offset == -1:
            continue
        end = data.find(b"\x00", offset)
        raw = data[offset:end if end != -1 else len(data)]
        if len(raw) < 8 or sum(1 for byte in raw[:200] if 32 <= byte < 127 or byte in (9, 10, 13)) < 0.9 * min(len(raw), 200):
            continue
        text = raw.decode("utf-8", errors="replace")
        if marker == b"{":
            try:
                text = json.dumps(json.loads(text), indent=1)
            except ValueError:
                pass
        return offset, text
    return None


def _shorten(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    return text[:max_chars] + f"\n... {len(text) - max_chars} more characters"
