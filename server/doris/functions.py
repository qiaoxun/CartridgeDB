"""Pure-Python implementations for Doris scalar-function compatibility."""
from __future__ import annotations

_MASK64 = (1 << 64) - 1
_MURMUR_C1 = 0x87C37B91114253D5
_MURMUR_C2 = 0x4CF5AD432745937F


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
