"""Works out how the state of a plugin in one format relates to its state in another, e.g. that the VST3 state is the
VST2 state with an 8-byte header in front of it.

The plugin data is treated as raw bytes. The largest block of bytes that both states share is taken to be the actual
state (the payload), and the bytes around it in each state are explained as fields: constants, or integers that
store the size of the payload or of the data that follows them. That is enough to describe what most plugins do
differently between formats, and to turn it into a patch.
"""
import re
import struct


from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple


from abletools.api.plugin import PluginFormat
from abletools.plugins import state_formats
from abletools.harness.live_set import PluginState


# the length of the byte sequences used to find blocks that two states have in common
GRAM_LENGTH = 16
# blocks shorter than this are ignored, as they are likely coincidences (e.g. runs of zeros)
MIN_BLOCK_LENGTH = 32
# integers smaller than this are never taken to be sizes, as small numbers are usually versions or flags
MIN_SIZE_VALUE = 8
# headers and footers are small: anything bigger means the states differ in content, not just in how they are wrapped
MAX_WRAPPER_LENGTH = 512
# the payload has to be at least this much of both states for the relation to be about wrapping
MIN_PAYLOAD_SHARE = 0.5
JUCE_PRIVATE_DATA = b"JUCEPrivateData"
# text in headers and footers that is known to be part of a container rather than the user's settings
KNOWN_MAGIC = (b"JUCEPrivateData", b"Bypass", b"VstW", b"CcnK", b"FBCh", b"FPCh", b"FxCk", b"FxBk")

# the integer formats that sizes are stored in, widest first so that a 64-bit size isn't mistaken for a 32-bit one
SIZE_FORMATS: List[Tuple[str, str]] = [
    ("<Q", "64-bit little-endian"), (">Q", "64-bit big-endian"),
    ("<I", "32-bit little-endian"), (">I", "32-bit big-endian"),
]


@dataclass
class Block:
    """A run of bytes that two pieces of data have in common."""
    a_start: int = field()
    b_start: int = field()
    length: int = field()


@dataclass
class Field:
    """A part of the bytes in front of or behind the payload."""
    # the offset of the field from the start of the header or footer
    offset: int = field()
    # the field's bytes in the sample it was found in
    raw: bytes = field()
    # 'size' for integers that store a size, 'constant' for anything else
    kind: str = field()
    # for sizes: the struct format of the integer, e.g. '<I'
    format: str = field(default="")
    # for sizes: what is measured, 'payload' (the size of the payload) or 'following' (the number of bytes after the field)
    measures: str = field(default="")

    def describe(self) -> str:
        if self.kind == "size":
            width = dict(SIZE_FORMATS)[self.format]
            what = "the size of the payload" if self.measures == "payload" else "the number of bytes that follow"
            (value,) = struct.unpack(self.format, self.raw)
            return f"{width} integer = {what} ({value})"
        return f"constant {_format_constant(self.raw)}"


@dataclass
class Layout:
    """The bytes around a payload, split into fields."""
    fields: List[Field] = field(default_factory=lambda: [])

    @property
    def length(self) -> int:
        return sum(len(f.raw) for f in self.fields)

    def build(self, payload_length: int, start: int, total_length: int) -> bytes:
        """Builds the bytes of this layout for a payload of a given length.

        :param start: The offset of the layout in the data being built.
        :param total_length: The length of all of the data being built.
        """
        data = b""
        for f in self.fields:
            if f.kind == "constant":
                data += f.raw
                continue
            offset = start + len(data)
            value = payload_length if f.measures == "payload" else total_length - \
                (offset + len(f.raw))
            data += struct.pack(f.format, value)
        return data

    def describe(self) -> List[str]:
        return [f"bytes {f.offset}-{f.offset + len(f.raw) - 1}: {f.describe()}" for f in self.fields]


@dataclass
class Relation:
    """How a target state can be made from a source state: strip the source's header and footer to get the payload,
    then put the target's header and footer around it."""
    # the stream of the target that the payload goes into, e.g. 'processor', or 'au:vstdata' for a key of an AU ClassInfo
    target_stream: str = field()
    source_header: Layout = field()
    source_footer: Layout = field()
    target_header: Layout = field()
    target_footer: Layout = field()
    # the size of the payload in the samples
    payload_length: int = field()
    # whether applying the relation to the source sample gives exactly the target sample
    exact: bool = field(default=False)
    # how many bytes of the target are not explained, if it isn't exact
    unexplained: int = field(default=0)
    # what else is known, e.g. that the target is wrapped in an .fxp file
    notes: List[str] = field(default_factory=lambda: [])
    # the part of the source data the payload is taken from: 'all', or 'component' or 'controller' if the source is
    # split (see Comparison.split)
    source_part: str = field(default="all")

    @property
    def is_identity(self) -> bool:
        return self.exact and not (self.source_header.fields or self.source_footer.fields or
                                   self.target_header.fields or self.target_footer.fields)

    @property
    def is_plausible(self) -> bool:
        """Whether the relation is about how the state is wrapped, i.e. the headers and footers are small and the
        payload is most of both states. Otherwise the states differ in content (e.g. compressed data), and swapping
        large constant blocks would throw away the user's settings."""
        layouts = (self.source_header, self.source_footer, self.target_header, self.target_footer)
        source_length = self.payload_length + self.source_header.length + self.source_footer.length
        target_length = self.payload_length + self.target_header.length + self.target_footer.length
        return all(layout.length <= MAX_WRAPPER_LENGTH for layout in layouts) and \
            self.payload_length >= MIN_PAYLOAD_SHARE * max(source_length, target_length)

    def get_texts(self) -> List[str]:
        """Returns the text in the headers and footers that isn't a known container's magic, e.g. a preset name. Text
        means the bytes are likely settings of different lengths rather than a fixed header or footer."""
        texts: List[str] = []
        for layout in (self.source_header, self.source_footer, self.target_header, self.target_footer):
            raw = b"".join(f.raw for f in layout.fields if f.kind == "constant")
            for magic in KNOWN_MAGIC:
                raw = raw.replace(magic, b"\x00")
            texts += [match.decode("ascii") for match in re.findall(rb"[A-Za-z][ -~]{5,}", raw)]
        return texts

    @property
    def only_adds_juce_private_data(self) -> bool:
        """Whether the only difference is the private data (e.g. the bypass state) that JUCE's VST3 wrapper puts after
        the state. JUCE plugins read their state with or without it."""
        footer = b"".join(f.raw for f in self.target_footer.fields)
        return self.exact and not (self.source_header.fields or self.source_footer.fields or
                                   self.target_header.fields) and JUCE_PRIVATE_DATA in footer

    def apply(self, source: bytes) -> bytes:
        """Turns source data into target data. Raises ValueError if the source doesn't have the expected layout."""
        start = self.source_header.length
        end = len(source) - self.source_footer.length
        if end < start:
            raise ValueError("The data is shorter than its header and footer.")
        payload = source[start:end]
        _check_layout(self.source_header, source[:start], len(payload), 0, len(source))
        _check_layout(self.source_footer, source[end:], len(payload), end, len(source))

        total = self.target_header.length + len(payload) + self.target_footer.length
        header = self.target_header.build(len(payload), 0, total)
        footer = self.target_footer.build(len(payload), len(header) + len(payload), total)
        return header + payload + footer

    def describe(self) -> List[str]:
        source = "the VST2 data" if self.source_part == "all" else f"the VST2 {self.source_part} state"
        if self.is_identity:
            return [f"identical: {source} can be used as the {self.target_stream} data as it is"]
        lines = [f"payload: {self.payload_length} bytes of {source}, goes into the {self.target_stream} data" +
                 ("" if self.exact else f" ({self.unexplained} bytes of the target aren't explained)")]
        for title, layout in (("source header", self.source_header), ("source footer", self.source_footer),
                              ("target header", self.target_header), ("target footer", self.target_footer)):
            if layout.fields:
                lines.append(f"{title} ({layout.length} bytes):")
                lines += [f"    {line}" for line in layout.describe()]
        lines += self.notes
        return lines


@dataclass
class Comparison:
    """How the states of one plugin in two formats relate."""
    source: PluginState = field()
    target: PluginState = field()
    # how each stream of the target is made from the source, best first
    relations: List[Relation] = field(default_factory=lambda: [])
    # how the source data is split into parts before it is converted, if it is: 'vst2wrapper' if the VST2 version is
    # built with the VST3 SDK's VST2 wrapper (see split_vst2_wrapper)
    split: Optional[str] = field(default=None)
    # for VST2 plugins without chunks (Live saves their parameter values): the Audio Unit ClassInfo key that holds the
    # current program as an .fxp file of parameter values (see read_parameter_bank)
    program_key: Optional[str] = field(default=None)
    # other things worth knowing, e.g. streams of the target that the source doesn't explain
    notes: List[str] = field(default_factory=lambda: [])

    @property
    def relation(self) -> Optional[Relation]:
        return self.relations[0] if self.relations else None

    @property
    def is_identity(self) -> bool:
        return self.split is None and len(self.relations) == 1 and self.relations[0].is_identity

    @property
    def is_exact(self) -> bool:
        """Whether the relations turn the source sample into exactly the target sample."""
        return len(self.relations) > 0 and all(relation.exact for relation in self.relations)

    @property
    def can_convert(self) -> bool:
        return bool(self.relations) or self.program_key is not None

    def describe(self) -> List[str]:
        lines: List[str] = []
        if self.split == "vst2wrapper":
            component, controller = split_vst2_wrapper(self.source.streams.get("buffer", b"")) or (b"", b"")
            lines.append("The VST2 data is in the format of the VST3 SDK's VST2 wrapper: a 64-bit little-endian size "
                         f"for each of the processor ({len(component)} bytes) and controller ({len(controller)} bytes) "
                         "states, followed by the states.")
        if self.program_key is not None:
            lines.append("The VST2 plugin doesn't save a chunk: Live saves its programs as 28-byte names followed by "
                         "32-bit little-endian parameter values. The Audio Unit keeps the current program as an .fxp "
                         f"file of parameter values ('FxCk', big-endian) in its ClassInfo's '{self.program_key}'.")
        for relation in self.relations:
            lines += relation.describe()
        return lines + self.notes


def compare(source: PluginState, target: PluginState) -> Comparison:
    """Explains the state of a plugin in the target format in terms of its state in the source format."""
    comparison = Comparison(source, target)
    source_data = source.streams.get(source.get_main_stream(), b"") if source.streams else b""
    if len(source_data) == 0:
        comparison.notes.append(f"The {source.format} state is empty.")
        return comparison
    views = get_target_views(target)

    if target.format == PluginFormat.AU and source.info.get("chunk_type") in ("FxBk", "FxCk"):
        program_key = _find_program_key(target)
        if program_key is not None and read_parameter_bank(source_data, source.info) is not None:
            comparison.program_key = program_key
            return comparison

    parts = split_vst2_wrapper(source_data)
    # plugins built with the VST3 SDK save the same two states in every format: as the processor and controller states
    # of VST3, and as 'Processor State' and 'Controller State' in the ClassInfo of the SDK's Audio Unit wrapper
    streams = ("processor", "controller") if target.format == PluginFormat.VST3 else \
        ("au:Processor State", "au:Controller State")
    if parts is not None and (target.format == PluginFormat.VST3 or streams[0] in views):
        comparison.split = "vst2wrapper"
        for part_name, stream, part in (("component", streams[0], parts[0]), ("controller", streams[1], parts[1])):
            relation = Relation(stream, Layout(), Layout(), Layout(), Layout(), len(part), source_part=part_name)
            observed = target.streams.get(stream, b"") if target.format == PluginFormat.VST3 else views.get(stream, b"")
            relation.exact = part == observed
            if not relation.exact:
                relation.unexplained = len(observed)
                relation.notes.append(f"the {target.format} {stream} state is {len(observed)} bytes, the VST2 "
                                      f"{part_name} state is {len(part)} bytes" +
                                      (" (identical apart from that)" if part in views.values() else ""))
            comparison.relations.append(relation)
        return comparison

    candidates: List[Relation] = []
    for stream, data in views.items():
        relation = relate(source_data, data, stream)
        if relation is not None:
            candidates.append(relation)
    if len(candidates) == 0:
        comparison.notes.append(
            f"No part of the {target.format} state matches the {source.format} state.")
        return comparison

    # the best relation explains the most of the target with the fewest unexplained bytes, and the least wrapping
    # (e.g. the chunk inside an .fxb file rather than the .fxb file with its header)
    best = max(candidates, key=lambda r: (r.exact, r.payload_length, -r.unexplained,
                                          -(r.source_header.length + r.source_footer.length +
                                            r.target_header.length + r.target_footer.length)))
    comparison.relations.append(best)
    if target.format == PluginFormat.VST3:
        for stream, data in target.streams.items():
            if len(data) > 0 and stream != best.target_stream:
                comparison.notes.append(
                    f"The {target.format} {stream} state ({len(data)} bytes) isn't made from the {source.format} state.")
    return comparison


def read_parameter_bank(data: bytes, info: Dict) -> Optional[List[Tuple[str, List[float]]]]:
    """Reads the programs Live saves for a VST2 plugin without chunks (see state_formats.read_parameter_bank)."""
    if len(data) != (info.get("program_count") or 1) * (state_formats.PROGRAM_NAME_LENGTH +
                                                          4 * (info.get("parameter_count") or 0)):
        return None
    return state_formats.read_parameter_bank(data, info.get("program_count"), info.get("parameter_count"))


def _find_program_key(target: PluginState) -> Optional[str]:
    class_info = state_formats.parse_class_info(target.streams.get("buffer", b""))
    if class_info is None:
        return None
    for key, value in class_info.items():
        if isinstance(value, bytes):
            container = state_formats.parse_fx(value)
            if container is not None and container.kind == state_formats.FX_PROGRAM:
                return key
    return None


def split_vst2_wrapper(data: bytes) -> Optional[Tuple[bytes, bytes]]:
    """Splits the VST2 data of a plugin built with the VST3 SDK's VST2 wrapper into its processor (component) and
    controller states, or returns None if the data isn't in that format.

    The wrapper's getChunk() writes the size of each state as a 64-bit little-endian integer, then the states.
    """
    if len(data) < 16:
        return None
    component_size, controller_size = struct.unpack_from("<qq", data)
    if component_size < 0 or controller_size < 0 or 16 + component_size + controller_size != len(data):
        return None
    return data[16:16 + component_size], data[16 + component_size:]


def get_target_views(state: PluginState) -> Dict[str, bytes]:
    """Returns the pieces of a state that VST2 data could end up in: the streams of a VST3 state, or the data values
    of an AU ClassInfo (and the chunks of the .fxp/.fxb files in them)."""
    views: Dict[str, bytes] = {}
    for stream, data in state.streams.items():
        if len(data) == 0:
            continue
        class_info = state_formats.parse_class_info(data)
        if class_info is None:
            views[stream] = data
            continue
        for key, value in class_info.items():
            if not isinstance(value, bytes) or len(value) == 0:
                continue
            views[f"au:{key}"] = value
            container = state_formats.parse_fx(value)
            if container is not None and container.chunk:
                views[f"au:{key}:chunk"] = container.chunk
    return views


def relate(source: bytes, target: bytes, target_stream: str) -> Optional[Relation]:
    """Explains target data as source data with a different header and footer, or returns None if they have nothing in
    common."""
    if source == target:
        return Relation(target_stream, Layout(), Layout(), Layout(), Layout(), len(source), exact=True)

    blocks = find_common_blocks(source, target)
    if len(blocks) == 0:
        return None
    # the payload is the block that both have in common, extended to cover any blocks next to it that only differ in a
    # few bytes (e.g. a version number in the middle of the state)
    core = blocks[0]
    source_start, target_start, length = core.a_start, core.b_start, core.length

    source_header = explain(source[:source_start], length, len(source), 0)
    source_footer = explain(source[source_start + length:], length, len(source), source_start + length)
    target_header = explain(target[:target_start], length, len(target), 0)
    target_footer = explain(target[target_start + length:], length, len(target), target_start + length)
    relation = Relation(target_stream, source_header, source_footer, target_header, target_footer, length)

    try:
        built = relation.apply(source)
        relation.exact = built == target
    except ValueError:
        relation.exact = False
    if not relation.exact:
        relation.unexplained = len(target) - length

    notes: List[str] = []
    if not relation.is_plausible:
        notes.append("the states differ in content, not just in their headers and footers "
                     f"(only {length} bytes in a row are the same), so this can't be fixed by a patch that rewraps "
                     "the data")
    texts = relation.get_texts()
    if texts:
        notes.append("the headers and footers contain text (" + ", ".join(repr(text) for text in texts[:3]) +
                     "), so they likely hold settings whose length changes, e.g. a preset name")
    if relation.only_adds_juce_private_data:
        notes.append("the footer is the private data (e.g. the bypass state) that JUCE's VST3 wrapper adds; JUCE "
                     "plugins read their state without it")
    if len(blocks) > 1:
        rest = sum(block.length for block in blocks[1:])
        notes.append(f"{len(blocks) - 1} smaller common blocks ({rest} bytes) were left out of the payload")
    if source_start + length < len(source) and len(source) - length >= length:
        notes.append(f"the source has {len(source) - length} bytes besides the payload, "
                     f"e.g. a second copy of the state or a second stream")
    relation.notes = notes
    return relation


def explain(data: bytes, payload_length: int, total_length: int, start: int) -> Layout:
    """Splits the bytes in front of or behind a payload into sizes and constants.

    :param data: The bytes to explain, e.g. a header.
    :param payload_length: The size of the payload.
    :param total_length: The size of all of the data that these bytes are part of.
    :param start: The offset of these bytes in all of the data.
    """
    layout = Layout()
    constant = b""
    constant_offset = 0
    position = 0
    while position < len(data):
        found = _find_size(data, position, payload_length, total_length, start)
        if found is None:
            if not constant:
                constant_offset = position
            constant += data[position:position + 1]
            position += 1
            continue
        if constant:
            layout.fields.append(Field(constant_offset, constant, "constant"))
            constant = b""
        layout.fields.append(found)
        position += len(found.raw)
    if constant:
        layout.fields.append(Field(constant_offset, constant, "constant"))
    return layout


def find_common_blocks(a: bytes, b: bytes) -> List[Block]:
    """Finds the longest runs of bytes that two pieces of data have in common, longest first.

    The positions of every GRAM_LENGTH-th sequence of b are indexed, then a is scanned for them, so every common run that
    is at least twice as long as a sequence is found.
    """
    if len(a) < GRAM_LENGTH or len(b) < GRAM_LENGTH:
        return [Block(0, 0, len(a))] if a == b and len(a) > 0 else []

    index: Dict[bytes, List[int]] = {}
    for j in range(0, len(b) - GRAM_LENGTH + 1, GRAM_LENGTH):
        positions = index.setdefault(b[j:j + GRAM_LENGTH], [])
        # sequences that repeat a lot (e.g. zeros) would make this slow, and don't tell where blocks are anyway
        if len(positions) < 8:
            positions.append(j)

    blocks: List[Block] = []
    i = 0
    while i <= len(a) - GRAM_LENGTH:
        positions = index.get(a[i:i + GRAM_LENGTH])
        if positions is None:
            i += 1
            continue
        best: Optional[Block] = None
        for j in positions:
            block = _extend(a, b, i, j)
            if best is None or block.length > best.length:
                best = block
        if best is not None and best.length >= MIN_BLOCK_LENGTH:
            blocks.append(best)
            i = best.a_start + best.length
        else:
            i += 1

    # the same block can be found from several starting points, so keep the longest that don't overlap
    blocks.sort(key=lambda block: -block.length)
    kept: List[Block] = []
    for block in blocks:
        if not any(_overlaps(block, other) for other in kept):
            kept.append(block)
    return kept


def similarity(a: bytes, b: bytes) -> float:
    """How alike two pieces of data are, from 0 (nothing in common) to 1 (identical)."""
    if a == b:
        return 1.0
    if len(a) == 0 or len(b) == 0:
        return 0.0
    common = sum(block.length for block in find_common_blocks(a, b))
    return min(1.0, 2 * common / (len(a) + len(b)))


def hexdump(data: bytes, start: int = 0, length: int = 256, width: int = 16) -> List[str]:
    """Formats data like 'hexdump -C', e.g. '00000010  43 63 6e 4b ...  |CcnK...|'."""
    lines: List[str] = []
    end = min(len(data), start + length)
    for offset in range(start, end, width):
        chunk = data[offset:min(offset + width, end)]
        hex_part = " ".join(f"{byte:02x}" for byte in chunk).ljust(width * 3 - 1)
        text = "".join(chr(byte) if 32 <= byte < 127 else "." for byte in chunk)
        lines.append(f"{offset:08x}  {hex_part}  |{text}|")
    return lines


def _find_size(data: bytes, position: int, payload_length: int, total_length: int, start: int) -> Optional[Field]:
    for fmt, _ in SIZE_FORMATS:
        size = struct.calcsize(fmt)
        raw = data[position:position + size]
        if len(raw) < size:
            continue
        (value,) = struct.unpack(fmt, raw)
        if value < MIN_SIZE_VALUE:
            continue
        following = total_length - (start + position + size)
        if value == payload_length:
            return Field(position, raw, "size", fmt, "payload")
        if value == following:
            return Field(position, raw, "size", fmt, "following")
    return None


def _check_layout(layout: Layout, data: bytes, payload_length: int, start: int, total_length: int):
    """Raises ValueError if the sizes in some bytes don't match the layout, i.e. the data isn't laid out as expected."""
    expected = layout.build(payload_length, start, total_length)
    for f in layout.fields:
        if f.kind != "size":
            continue
        actual = data[f.offset:f.offset + len(f.raw)]
        if actual != expected[f.offset:f.offset + len(f.raw)]:
            raise ValueError(
                f"Expected {f.describe()} at offset {start + f.offset}, found {actual.hex()}.")


def _extend(a: bytes, b: bytes, i: int, j: int) -> Block:
    """Extends a match of a[i:] and b[j:] as far as possible in both directions."""
    start_a, start_b = i, j
    while start_a > 0 and start_b > 0 and a[start_a - 1] == b[start_b - 1]:
        start_a -= 1
        start_b -= 1
    # the bytes found by going backwards and the matching sequence itself are known to match
    length = (i - start_a) + GRAM_LENGTH
    # compare in big steps first, as comparing slices is much faster than comparing bytes one by one
    step = 4096
    while step > 0:
        while start_a + length + step <= len(a) and start_b + length + step <= len(b) and \
                a[start_a + length:start_a + length + step] == b[start_b + length:start_b + length + step]:
            length += step
        step //= 2
    return Block(start_a, start_b, length)


def _overlaps(block: Block, other: Block) -> bool:
    return (block.a_start < other.a_start + other.length and other.a_start < block.a_start + block.length) or \
        (block.b_start < other.b_start + other.length and other.b_start < block.b_start + block.length)


def _format_constant(raw: bytes) -> str:
    text = "".join(chr(byte) if 32 <= byte < 127 else "." for byte in raw)
    if len(raw) <= 16:
        return f"{raw.hex(' ')} ('{text}')"
    return f"{len(raw)} bytes starting {raw[:16].hex(' ')} ('{text[:16]}')"


def make_converter(comparison: Comparison) -> Callable[[bytes], Dict[str, bytes]]:
    """Returns a function that turns VST2 data into the streams of the target format, as the comparison explains it.

    For Audio Units, the target's own (default) ClassInfo is kept and only the key that holds the plugin's state is
    replaced, so that the keys Apple's Audio Unit code checks (type, subtype, manufacturer, version) stay right.
    """
    target = comparison.target
    if comparison.program_key is not None:
        return _make_program_converter(comparison)
    if not comparison.relations:
        raise ValueError("The comparison found no way to make the target data from the VST2 data.")

    if target.format == PluginFormat.VST3:
        def convert_vst3(data: bytes) -> Dict[str, bytes]:
            parts = {"all": data}
            if comparison.split == "vst2wrapper":
                split = split_vst2_wrapper(data)
                if split is None:
                    raise ValueError("The VST2 data is not in the format of the VST2 wrapper.")
                parts = {"component": split[0], "controller": split[1]}
            streams = {"processor": b"", "controller": b""}
            for relation in comparison.relations:
                streams[relation.target_stream] = relation.apply(parts[relation.source_part])
            return streams
        return convert_vst3

    default = state_formats.parse_class_info(target.streams.get("buffer", b""))
    if default is None or not all(relation.target_stream.startswith("au:") for relation in comparison.relations):
        raise ValueError("The Audio Unit's state is not a ClassInfo property list.")
    if comparison.split == "vst2wrapper":
        def convert_split(data: bytes) -> Dict[str, bytes]:
            split = split_vst2_wrapper(data)
            if split is None:
                raise ValueError("The VST2 data is not in the format of the VST2 wrapper.")
            parts = {"component": split[0], "controller": split[1]}
            class_info = dict(default)
            # the parameter values in 'data' are the default ones, and the SDK's Audio Unit wrapper would set them
            # after reading the states, so leave them out and let the plugin take its parameters from its states
            class_info.pop("data", None)
            for relation in comparison.relations:
                class_info[relation.target_stream[3:]] = relation.apply(parts[relation.source_part])
            return {"buffer": state_formats.build_class_info(class_info)}
        return convert_split

    relation = comparison.relations[0]
    key, _, inner = relation.target_stream[3:].partition(":")

    def convert_au(data: bytes) -> Dict[str, bytes]:
        class_info = dict(default)
        payload = relation.apply(data)
        if inner == "chunk":
            container = state_formats.parse_fx(default[key])
            if container is None:
                raise ValueError(f"The Audio Unit's '{key}' is not an .fxp/.fxb file.")
            if container.kind == state_formats.FX_PROGRAM_CHUNK:
                payload = state_formats.build_fx_program_chunk(container.plugin_id, container.plugin_version,
                                                               container.name, payload, max(container.count, 1))
            else:
                payload = state_formats.build_fx_bank_chunk(container.plugin_id, container.plugin_version, payload,
                                                            max(container.count, 1), container.current_program,
                                                            container.version)
        class_info[key] = payload
        return {"buffer": state_formats.build_class_info(class_info)}
    return convert_au


def _make_program_converter(comparison: Comparison) -> Callable[[bytes], Dict[str, bytes]]:
    """Converts the parameter bank Live saves for a VST2 plugin without chunks into the .fxp program an Audio Unit
    keeps in its ClassInfo (see read_parameter_bank)."""
    key = comparison.program_key
    assert key is not None
    default = state_formats.parse_class_info(comparison.target.streams.get("buffer", b"")) or {}
    template = state_formats.parse_fx(default[key])
    assert template is not None
    info = comparison.source.info

    def convert(data: bytes, program_number: Optional[int] = None) -> Dict[str, bytes]:
        programs = read_parameter_bank(data, {**info, "program_count": len(data) // (
            state_formats.PROGRAM_NAME_LENGTH + 4 * info["parameter_count"])})
        if programs is None:
            raise ValueError("The VST2 data is not a bank of parameter values.")
        number = program_number if program_number is not None else (info.get("program_number") or 0)
        name, values = programs[min(number, len(programs) - 1)]
        class_info = dict(default)
        class_info[key] = state_formats.build_fx_program(template.plugin_id, template.plugin_version, name, values)
        if "name" in class_info:
            class_info["name"] = name
        if "ProgramNumber" in class_info:
            class_info["ProgramNumber"] = number
        return {"buffer": state_formats.build_class_info(class_info)}
    return convert
