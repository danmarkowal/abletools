"""Recognises and builds the containers that plugin states are commonly wrapped in.

- VST2 .fxp/.fxb files ('CcnK' headers), which VST3 and AU versions of VST2 plugins often embed so that they can read
  VST2 states, e.g. in the 'vstdata' key of an Audio Unit's ClassInfo.
- The 'VstW' header that the VST3 SDK and JUCE put in front of an .fxb when a VST3 plugin replaces a VST2 plugin.
- Audio Unit ClassInfo property lists, in which Live saves the state of Audio Units.
- JUCE's binary XML ('VC2!'), which many JUCE plugins use as their state in every format.
"""
import plistlib
import struct
import zlib


from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple


FXP_MAGIC = b"CcnK"
# a program of parameter values, a program as an opaque chunk, a bank of programs, a bank as an opaque chunk
FX_PROGRAM = b"FxCk"
FX_PROGRAM_CHUNK = b"FPCh"
FX_BANK = b"FxBk"
FX_BANK_CHUNK = b"FBCh"
VSTW_MAGIC = b"VstW"
JUCE_XML_MAGIC = b"VC2!"

# the length of a program name in .fxp files and VST2 parameter banks
PROGRAM_NAME_LENGTH = 28


@dataclass
class FxContainer:
    """A VST2 .fxp or .fxb file."""
    # one of FX_PROGRAM, FX_PROGRAM_CHUNK, FX_BANK or FX_BANK_CHUNK
    kind: bytes = field()
    version: int = field()
    # the VST2 unique id of the plugin, as a four character code
    plugin_id: bytes = field()
    plugin_version: int = field()
    # the number of parameters of a program, or the number of programs of a bank
    count: int = field()
    # the name of a program (empty for banks)
    name: str = field(default="")
    # the parameter values of an FX_PROGRAM
    params: List[float] = field(default_factory=lambda: [])
    # the programs of an FX_BANK
    programs: List["FxContainer"] = field(default_factory=lambda: [])
    # the opaque data of an FX_PROGRAM_CHUNK or FX_BANK_CHUNK
    chunk: bytes = field(default=b"")
    # the current program of an FX_BANK_CHUNK (version 2 and later)
    current_program: int = field(default=0)
    # the size of the whole container in bytes
    size: int = field(default=0)

    def describe(self) -> str:
        kind = self.kind.decode("latin-1")
        text = f"{kind} v{self.version}, plugin id '{self.plugin_id.decode('latin-1')}', plugin version {self.plugin_version}"
        if self.kind == FX_PROGRAM:
            return f"{text}, program '{self.name}' with {self.count} parameters"
        if self.kind == FX_PROGRAM_CHUNK:
            return f"{text}, program '{self.name}' with a {len(self.chunk)}-byte chunk"
        if self.kind == FX_BANK:
            return f"{text}, {self.count} programs"
        return f"{text}, {self.count} programs, current program {self.current_program}, {len(self.chunk)}-byte chunk"


def parse_fx(data: bytes, offset: int = 0) -> Optional[FxContainer]:
    """Parses an .fxp/.fxb container that starts at an offset, or returns None if there isn't a valid one."""
    try:
        if data[offset:offset + 4] != FXP_MAGIC:
            return None
        (byte_size,) = struct.unpack_from(">i", data, offset + 4)
        kind = data[offset + 8:offset + 12]
        version, plugin_id, plugin_version, count = struct.unpack_from(
            ">i4sii", data, offset + 12)
        container = FxContainer(kind, version, plugin_id, plugin_version, count,
                                size=byte_size + 8)
        body = offset + 28
        if kind == FX_PROGRAM:
            container.name = _read_name(data, body)
            container.params = list(struct.unpack_from(
                f">{count}f", data, body + PROGRAM_NAME_LENGTH))
        elif kind == FX_PROGRAM_CHUNK:
            container.name = _read_name(data, body)
            (chunk_size,) = struct.unpack_from(
                ">i", data, body + PROGRAM_NAME_LENGTH)
            start = body + PROGRAM_NAME_LENGTH + 4
            container.chunk = data[start:start + chunk_size]
            if len(container.chunk) != chunk_size:
                return None
        elif kind == FX_BANK:
            position = body + 128
            for _ in range(count):
                program = parse_fx(data, position)
                if program is None:
                    return None
                container.programs.append(program)
                position += program.size
        elif kind == FX_BANK_CHUNK:
            (container.current_program,) = struct.unpack_from(">i", data, body)
            (chunk_size,) = struct.unpack_from(">i", data, body + 128)
            start = body + 132
            container.chunk = data[start:start + chunk_size]
            if len(container.chunk) != chunk_size:
                return None
        else:
            return None
        return container
    except struct.error:
        return None


def build_fx_program(plugin_id: bytes, plugin_version: int, name: str, params: List[float]) -> bytes:
    """Builds an .fxp file with a program of parameter values ('FxCk')."""
    body = struct.pack(">4sii", plugin_id, plugin_version, len(params)) + _pack_name(name) + \
        struct.pack(f">{len(params)}f", *params)
    return _wrap_fx(FX_PROGRAM, 1, body)


def build_fx_program_chunk(plugin_id: bytes, plugin_version: int, name: str, chunk: bytes, num_programs: int = 1) -> bytes:
    """Builds an .fxp file with a program as an opaque chunk ('FPCh')."""
    body = struct.pack(">4sii", plugin_id, plugin_version, num_programs) + _pack_name(name) + \
        struct.pack(">i", len(chunk)) + chunk
    return _wrap_fx(FX_PROGRAM_CHUNK, 1, body)


def build_fx_bank_chunk(plugin_id: bytes, plugin_version: int, chunk: bytes, num_programs: int = 1,
                        current_program: int = 0, version: int = 2) -> bytes:
    """Builds an .fxb file with a bank as an opaque chunk ('FBCh')."""
    future = struct.pack(">i", current_program) + bytes(124)
    body = struct.pack(">4sii", plugin_id, plugin_version, num_programs) + future + \
        struct.pack(">i", len(chunk)) + chunk
    return _wrap_fx(FX_BANK_CHUNK, version, body)


def read_parameter_bank(data: bytes, program_count: Optional[int],
                        parameter_count: Optional[int]) -> Optional[List[Tuple[str, List[float]]]]:
    """Reads the programs Live saves for a VST2 plugin without chunks: for each program, a 28-byte name and the
    parameter values as 32-bit little-endian floats. Returns None if the data isn't laid out like that."""
    if not parameter_count:
        return None
    size = PROGRAM_NAME_LENGTH + 4 * parameter_count
    count = program_count or 1
    if len(data) != count * size:
        # some sets don't say how many programs there are
        if len(data) % size != 0 or len(data) == 0:
            return None
        count = len(data) // size
    programs: List[Tuple[str, List[float]]] = []
    for i in range(count):
        record = data[i * size:(i + 1) * size]
        name = record[:PROGRAM_NAME_LENGTH].split(b"\x00")[0].decode("latin-1")
        values = list(struct.unpack_from(f"<{parameter_count}f", record, PROGRAM_NAME_LENGTH))
        programs.append((name, values))
    return programs


def find_fx(data: bytes) -> List[Tuple[int, FxContainer]]:
    """Finds the valid .fxp/.fxb containers in some data, with their offsets."""
    found: List[Tuple[int, FxContainer]] = []
    offset = data.find(FXP_MAGIC)
    while offset != -1:
        container = parse_fx(data, offset)
        if container is not None:
            found.append((offset, container))
        offset = data.find(FXP_MAGIC, offset + 1)
    return found


def parse_vstw(data: bytes) -> Optional[Tuple[int, int, int]]:
    """Parses a 'VstW' header, returning (header size, version, bypass), or None if the data doesn't start with one."""
    if len(data) < 16 or data[:4] != VSTW_MAGIC:
        return None
    return struct.unpack_from(">iii", data, 4)


def parse_class_info(data: bytes) -> Optional[Dict[str, Any]]:
    """Parses an Audio Unit ClassInfo property list (XML or binary), or returns None if the data isn't one."""
    if not (data.startswith(b"<?xml") or data.startswith(b"bplist")):
        return None
    try:
        value = plistlib.loads(data)
    except Exception:
        return None
    return value if isinstance(value, dict) else None


def build_class_info(class_info: Dict[str, Any]) -> bytes:
    """Builds an Audio Unit ClassInfo property list in the XML format that Live saves."""
    return plistlib.dumps(class_info, fmt=plistlib.FMT_XML, sort_keys=True)


def find_juce_xml(data: bytes) -> Optional[Tuple[int, str]]:
    """Finds JUCE binary XML ('VC2!' + 32-bit little-endian size + text), returning its offset and the start of its text."""
    offset = data.find(JUCE_XML_MAGIC)
    if offset == -1 or offset + 8 > len(data):
        return None
    (size,) = struct.unpack_from("<I", data, offset + 4)
    text = data[offset + 8:offset + 8 + min(size, 200)]
    return offset, text.decode("utf-8", errors="replace")


def describe(data: bytes) -> List[str]:
    """Returns what is known about the structure of some plugin data, e.g. ['AU ClassInfo with keys ...']."""
    notes: List[str] = []
    if len(data) == 0:
        return ["empty"]

    class_info = parse_class_info(data)
    if class_info is not None:
        keys = ", ".join(f"{key} ({_describe_value(value)})" for key,
                         value in class_info.items())
        notes.append(f"AU ClassInfo plist with keys: {keys}")
        for key, value in class_info.items():
            if isinstance(value, bytes):
                notes += [f"  {key}: {note}" for note in describe(value)]
        return notes

    vstw = parse_vstw(data)
    if vstw is not None:
        notes.append(
            f"'VstW' header (size {vstw[0]}, version {vstw[1]}, bypass {vstw[2]})")
    for offset, container in find_fx(data):
        notes.append(f"{container.describe()} at offset {offset}")
    juce = find_juce_xml(data)
    if juce is not None:
        notes.append(f"JUCE binary XML at offset {juce[0]}: {juce[1][:80]!r}")
    private = data.rfind(b"JUCEPrivateData")
    if private != -1 and private > len(data) - 100:
        notes.append(f"JUCE private data (bypass state etc.) at the end, from offset {data.find(b'JUCEPrivateData')}")
    for offset, compressed, decompressed in find_zlib_streams(data):
        notes.append(f"zlib-compressed data at offset {offset}: {compressed} bytes, {decompressed} bytes uncompressed")
    text = _find_text_start(data)
    if text is not None:
        notes.append(f"text at offset {text[0]}: {text[1]!r}")
    return notes


def find_zlib_streams(data: bytes, limit: int = 8) -> List[Tuple[int, int, int]]:
    """Finds zlib streams that follow each other from the start of the data (or after a short header), returning
    (offset, compressed size, uncompressed size) for each."""
    streams: List[Tuple[int, int, int]] = []
    start = next((offset for offset in range(0, min(len(data), 64)) if _is_zlib_header(data, offset)), None)
    offset = start
    while offset is not None and len(streams) < limit and _is_zlib_header(data, offset):
        decompressor = zlib.decompressobj()
        try:
            output = decompressor.decompress(data[offset:])
        except zlib.error:
            break
        if not decompressor.eof:
            break
        used = len(data) - offset - len(decompressor.unused_data)
        streams.append((offset, used, len(output)))
        offset += used
    return streams


def _is_zlib_header(data: bytes, offset: int) -> bool:
    if offset + 2 > len(data):
        return False
    cmf, flg = data[offset], data[offset + 1]
    return cmf & 0x0F == 8 and cmf >> 4 <= 7 and (cmf * 256 + flg) % 31 == 0


def _describe_value(value: Any) -> str:
    if isinstance(value, bytes):
        return f"{len(value)} bytes"
    if isinstance(value, str):
        return repr(value)
    return f"{type(value).__name__} {value!r}"[:40]


def _find_text_start(data: bytes) -> Optional[Tuple[int, str]]:
    """Finds the start of XML or JSON text near the start of some data."""
    for marker in (b"<?xml", b"<", b"{"):
        offset = data.find(marker, 0, 64)
        if offset != -1:
            sample = data[offset:offset + 60]
            if all(32 <= byte < 127 or byte in (9, 10, 13) for byte in sample):
                return offset, sample.decode("ascii")
    return None


def _wrap_fx(kind: bytes, version: int, body: bytes) -> bytes:
    rest = kind + struct.pack(">i", version) + body
    return FXP_MAGIC + struct.pack(">i", len(rest)) + rest


def _read_name(data: bytes, offset: int) -> str:
    raw = data[offset:offset + PROGRAM_NAME_LENGTH]
    return raw.split(b"\x00")[0].decode("latin-1")


def _pack_name(name: str) -> bytes:
    raw = name.encode("latin-1", errors="replace")[:PROGRAM_NAME_LENGTH - 1]
    return raw + bytes(PROGRAM_NAME_LENGTH - len(raw))
