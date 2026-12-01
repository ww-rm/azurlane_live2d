"""Reader for AzurLane ``sharecfgdata`` tables.

The tables are *not* Unity assets and are not encrypted either: each file is a
sequence of records, where a record starts with a fake LuaJIT bytecode header
and is followed by a flat ``(key, value)`` stream using a small tagged
serialization:

    record   : ULEB(record length) | 3 container bytes | ULEB(upvalues)
               | ULEB(knum) | ULEB(kgc) | ULEB(instruction count)
               | 4 * instruction count | 2 * upvalues
               | ULEB * knum
    tags     : 0x00 nil, 0x02/0x03 integer, 0x04 double,
               0x01 0x00 n 0x00 array of n-1 values, 0x01 n 0x00 dict of n pairs,
               anything else is a string
    string   : ULEB(byte length + 5) followed by bytes masked with ``0xFF - i``

Field names can be located inside a record by searching for the encoded name,
which is what the table layout allows without reimplementing LuaVM semantics.
"""

import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Sequence, Tuple, Union

TableValue = Union[None, bool, int, float, str, list, dict]


class ShareCfgError(ValueError):
    pass


def _unmask(segment: bytes) -> bytes:
    return bytes(byte ^ ((0xFF - index) & 0xFF) for index, byte in enumerate(segment))


class _Reader:
    def __init__(self, buf: bytes, pos: int = 0, end: Optional[int] = None) -> None:
        self.buf = buf
        self.pos = pos
        self.end = len(buf) if end is None else end

    def peek(self, size: int = 1) -> bytes:
        return self.buf[self.pos:self.pos + size]

    def take(self, size: int) -> bytes:
        if self.pos + size > self.end:
            raise ShareCfgError("unexpected end of record")
        value = self.buf[self.pos:self.pos + size]
        self.pos += size
        return value

    def uleb(self, max_bytes: int = 10) -> int:
        result = 0
        shift = 0
        for _ in range(max_bytes):
            if self.pos >= self.end:
                raise ShareCfgError("unexpected end of record in uleb")
            byte = self.buf[self.pos]
            self.pos += 1
            result |= (byte & 0x7F) << shift
            if not byte & 0x80:
                return result
            shift += 7
        raise ShareCfgError("uleb too long")


def _read_string(reader: _Reader) -> str:
    length = reader.uleb(2) - 5
    if length < 0:
        raise ShareCfgError("negative string length")
    if length == 0:
        return ""
    return _unmask(reader.take(length)).decode("utf-8", "replace")


def _read_value(reader: _Reader, depth: int = 0) -> TableValue:
    if depth > 12 or reader.pos >= reader.end:
        raise ShareCfgError("value too deep or truncated")
    tag = reader.buf[reader.pos]
    if tag == 0x00:
        reader.pos += 1
        return None
    if tag in (0x02, 0x03):
        reader.pos += 1
        value = reader.uleb()
        return value - (1 << 32) if value & (1 << 31) else value
    if tag == 0x04:
        reader.pos += 1
        low = reader.uleb()
        high = reader.uleb()
        return struct.unpack(
            "<d", struct.pack("<II", low & 0xFFFFFFFF, high & 0xFFFFFFFF)
        )[0]
    if tag == 0x01:
        saved = reader.pos
        try:
            if reader.peek(2) == b"\x01\x00":
                reader.pos += 2
                count = reader.uleb(2) - 1
                reader.take(1)
                return [_read_value(reader, depth + 1) for _ in range(count)]
            reader.pos += 1
            count = reader.uleb(2)
            reader.take(1)
            mapping: Dict[str, TableValue] = {}
            for _ in range(count):
                key = _read_string(reader)
                mapping[key] = _read_value(reader, depth + 1)
            return mapping
        except ShareCfgError:
            reader.pos = saved
            return False
    return _read_string(reader)


def _read_header(reader: _Reader) -> Tuple[int, int]:
    start = reader.pos
    record_length = reader.uleb()
    length_size = reader.pos - start
    reader.take(3)  # frame size / frame size with flags / flags
    upvalues = reader.uleb(1)
    knum = reader.uleb()
    reader.uleb()  # kgc
    instructions = reader.uleb()
    reader.take(4 * instructions)
    reader.take(2 * upvalues)
    for _ in range(knum):
        reader.uleb()
    return record_length, length_size


def iter_record_bounds(buf: bytes) -> Iterator[Tuple[int, int]]:
    """Yield ``(start, end)`` byte bounds of every record in ``buf``."""
    pos = 0
    size = len(buf)
    while pos < size:
        reader = _Reader(buf, pos)
        try:
            record_length, length_size = _read_header(reader)
        except ShareCfgError:
            return
        total = length_size + record_length
        if total <= 0 or pos + total > size:
            return
        yield pos, pos + total
        pos += total


def encode_key(key: str) -> bytes:
    """Answer the on-disk representation of a field name."""
    raw = key.encode("utf-8")
    length = len(raw) + 5
    prefix = bytearray()
    while length >= 0x80:
        prefix.append((length & 0x7F) | 0x80)
        length >>= 7
    prefix.append(length)
    return bytes(prefix) + bytes(
        byte ^ ((0xFF - index) & 0xFF) for index, byte in enumerate(raw)
    )


def read_field(buf: bytes, start: int, end: int, key: str) -> TableValue:
    """Return the value of ``key`` inside one record, or ``None`` if absent."""
    marker = encode_key(key)
    offset = buf.find(marker, start, end)
    if offset < 0:
        return None
    reader = _Reader(buf, offset + len(marker), end)
    try:
        value = _read_value(reader)
    except ShareCfgError:
        return None
    if value is False:
        return None
    return value


@dataclass
class ShareCfgTable:
    """One ``sharecfgdata`` table loaded from disk."""

    path: Path
    data: bytes

    @classmethod
    def load(cls, path: Union[str, Path]) -> "ShareCfgTable":
        path = Path(path)
        return cls(path=path, data=path.read_bytes())

    def record_bounds(self) -> List[Tuple[int, int]]:
        return list(iter_record_bounds(self.data))

    def rows(self, keys: Sequence[str]) -> List[Dict[str, TableValue]]:
        """Extract ``keys`` (plus ``id``) from every record."""
        wanted = ["id"] + [k for k in keys if k != "id"]
        return [
            {key: read_field(self.data, start, end, key) for key in wanted}
            for start, end in self.record_bounds()
        ]
