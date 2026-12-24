from __future__ import annotations

_MASK64 = (1 << 64) - 1
_MURMUR_C1 = 0x87C37B91114253D5
_MURMUR_C2 = 0x4CF5AD432745937F

# Local BITMAP format: ASCII magic/version, big-endian entry count, sorted uint64 IDs.
# This deterministic format is intentionally not Apache Doris' binary BITMAP format.
_BITMAP_MAGIC = b"SABM1"
_BITMAP_HEADER_SIZE = len(_BITMAP_MAGIC) + 4
_BITMAP_MAX_BYTES = 8 * 1024 * 1024
_BITMAP_MAX_ENTRIES = (_BITMAP_MAX_BYTES - _BITMAP_HEADER_SIZE) // 8
# Python's set representation is much larger than the serialized eight-byte ID.
# Keep aggregate state bounded well below SQLite's 8 MiB value ceiling.
_BITMAP_AGGREGATE_MAX_ENTRIES = min(_BITMAP_MAX_ENTRIES, 100_000)
_BITMAP_MAX_ID = (1 << 63) - 1


class BitmapError(ValueError):
    """A local bitmap value is malformed, oversized, or has an invalid ID."""


def _bitmap_id(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise BitmapError("bitmap ID must be an integer")
    if not 0 <= value <= _BITMAP_MAX_ID:
        raise BitmapError("bitmap ID is outside the supported range")
    return value


def serialize_bitmap(ids: set[int]) -> bytes:
    if len(ids) > _BITMAP_MAX_ENTRIES:
        raise BitmapError("bitmap has too many entries")
    ordered = sorted(ids)
    result = bytearray(_BITMAP_MAGIC)
    result.extend(len(ordered).to_bytes(4, "big"))
    for value in ordered:
        result.extend(value.to_bytes(8, "big"))
    return bytes(result)


def parse_bitmap(value: object) -> tuple[int, ...]:
    if isinstance(value, memoryview):
        value = value.tobytes()
    if not isinstance(value, bytes):
        raise BitmapError("bitmap must use local binary serialization")
    if len(value) > _BITMAP_MAX_BYTES or len(value) < _BITMAP_HEADER_SIZE:
        raise BitmapError("bitmap serialization has invalid length")
    if not value.startswith(_BITMAP_MAGIC):
        raise BitmapError("bitmap serialization has an unknown version")
    count = int.from_bytes(value[len(_BITMAP_MAGIC):_BITMAP_HEADER_SIZE], "big")
    # Reject before materializing the tuple below. This input may be a client-supplied
    # BLOB, so the serialized size limit alone does not bound Python memory use.
    if count > _BITMAP_AGGREGATE_MAX_ENTRIES:
        raise BitmapError("bitmap exceeds local entry limit")
    if count > _BITMAP_MAX_ENTRIES or len(value) != _BITMAP_HEADER_SIZE + count * 8:
        raise BitmapError("bitmap serialization has invalid entry count")
    values = tuple(int.from_bytes(value[offset:offset + 8], "big")
                   for offset in range(_BITMAP_HEADER_SIZE, len(value), 8))
    if any(item > _BITMAP_MAX_ID for item in values) or values != tuple(sorted(set(values))):
        raise BitmapError("bitmap serialization is not canonical")
    return values


def bitmap_contains(bitmap: object, value: object) -> int | None:
    if bitmap is None or value is None:
        return None
    if isinstance(value, str) and value.isascii() and value.isdigit():
        value = int(value)
    return int(_bitmap_id(value) in set(parse_bitmap(bitmap)))


def bitmap_valid(value: object) -> int:
    if value is None:
        return 1
    try:
        parse_bitmap(value)
    except BitmapError:
        return 0
    return 1


class BitmapAggregate:
    def __init__(self) -> None:
        self.ids: set[int] = set()

    def step(self, value: object) -> None:
        if value is None:
            return
        self.ids.add(_bitmap_id(value))
        if len(self.ids) > _BITMAP_AGGREGATE_MAX_ENTRIES:
            raise BitmapError("bitmap aggregate exceeds local entry limit")

    def finalize(self) -> bytes | None:
        return serialize_bitmap(self.ids) if self.ids else None


def _rotate_left_64(value: int, amount: int) -> int:
    return ((value << amount) | (value >> (64 - amount))) & _MASK64


def _fmix64(value: int) -> int:
    value ^= value >> 33
    value = value * 0xFF51AFD7ED558CCD & _MASK64
    value ^= value >> 33
    value = value * 0xC4CEB9FE1A85EC53 & _MASK64
    return value ^ (value >> 33)


def _murmur_hash3_x64_64(data: bytes, seed: int) -> int:
    """Return Doris' unsigned MurmurHash3 x64_64 result for one byte string."""
    value = seed & _MASK64
    block_end = len(data) - len(data) % 8
    for offset in range(0, block_end, 8):
        block = int.from_bytes(data[offset:offset + 8], "little")
        block = block * _MURMUR_C1 & _MASK64
        block = _rotate_left_64(block, 31)
        block = block * _MURMUR_C2 & _MASK64
        value ^= block
        value = _rotate_left_64(value, 27)
        value = (value * 5 + 0x52DCE729) & _MASK64

    tail = data[block_end:]
    if tail:
        block = int.from_bytes(tail, "little")
        block = block * _MURMUR_C1 & _MASK64
        block = _rotate_left_64(block, 31)
        block = block * _MURMUR_C2 & _MASK64
        value ^= block

    return _fmix64(value ^ len(data))


def murmur_hash3_64(*values: object) -> int | None:
    """Hash UTF-8 strings in sequence, chaining each unsigned result as seed."""
    if any(value is None for value in values):
        return None
    seed = 0
    for value in values:
        data = value if isinstance(value, bytes) else str(value).encode("utf-8")
        seed = _murmur_hash3_x64_64(data, seed)
    return seed if seed < (1 << 63) else seed - (1 << 64)


def _left_right(value: object, length: object, *, left: bool) -> object:
    if value is None or length is None:
        return None
    try:
        count = int(float(length))
    except (OverflowError, TypeError, ValueError):
        return None
    if count <= 0:
        return b"" if isinstance(value, (bytes, bytearray, memoryview)) else ""
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
        return raw[:count] if left else raw[-count:]
    text = str(value)
    return text[:count] if left else text[-count:]


def left(value: object, length: object) -> object:
    return _left_right(value, length, left=True)


def right(value: object, length: object) -> object:
    return _left_right(value, length, left=False)


def doris_length(value: object) -> int | None:
    """Match Doris LENGTH by counting encoded bytes, including embedded NULs."""
    if value is None:
        return None
    if isinstance(value, (bytes, bytearray, memoryview)):
        return len(value)
    return len(str(value).encode("utf-8"))
