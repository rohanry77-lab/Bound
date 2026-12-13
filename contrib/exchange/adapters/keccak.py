"""Pure-Python Keccak-256 (original Keccak padding, not standardized SHA3-256).

Ethereum transaction hashes are Keccak-256(signed_raw_tx).  The standard
library only offers SHA3-256 (different delimited suffix: 0x06 vs Keccak's
0x01), which produces different hashes, so the withdrawal broadcast path
needs its own sponge.  This implements Keccak-f[1600] directly from the
Keccak specification (rate 1088 bits / 136 bytes for the 256-bit output).

Verified against published Keccak-256 test vectors and cross-checked
against ``hashlib.shake_256`` (same permutation/absorb/squeeze with the
SHAKE delimited suffix) for multi-block inputs — see test_withdrawals.py.
"""

from __future__ import annotations

_MASK64 = (1 << 64) - 1
_RATE = 136  # bytes (1088 bits) for 256-bit security/output

# Round constants for Keccak-f[1600] iterations 0..23.
_RC = (
    0x0000000000000001, 0x0000000000008082, 0x800000000000808A,
    0x8000000080008000, 0x000000000000808B, 0x0000000080000001,
    0x8000000080008081, 0x8000000000008009, 0x000000000000008A,
    0x0000000000000088, 0x0000000080008009, 0x000000008000000A,
    0x000000008000808B, 0x800000000000008B, 0x8000000000008089,
    0x8000000000008003, 0x8000000000008002, 0x8000000000000080,
    0x000000000000800A, 0x800000008000000A, 0x8000000080008081,
    0x8000000000008080, 0x0000000080000001, 0x8000000080008008,
)

# Rho rotation offsets r[x][y].
_ROT = (
    (0, 36, 3, 41, 18),
    (1, 44, 10, 45, 2),
    (62, 6, 43, 15, 61),
    (28, 55, 25, 21, 56),
    (27, 20, 39, 8, 14),
)


def _rotl64(value: int, shift: int) -> int:
    if shift == 0:
        return value & _MASK64
    return ((value << shift) | (value >> (64 - shift))) & _MASK64


def _keccak_f1600(state: list[list[int]]) -> None:
    """In-place Keccak-p[1600, 24-round] permutation on a 5x5 lane state."""
    for rc in _RC:
        # Theta
        c = [state[x][0] ^ state[x][1] ^ state[x][2] ^ state[x][3] ^ state[x][4]
             for x in range(5)]
        d = [c[(x - 1) % 5] ^ _rotl64(c[(x + 1) % 5], 1) for x in range(5)]
        for x in range(5):
            for y in range(5):
                state[x][y] ^= d[x]
        # Rho + Pi
        b = [[0] * 5 for _ in range(5)]
        for x in range(5):
            for y in range(5):
                b[y][(2 * x + 3 * y) % 5] = _rotl64(state[x][y], _ROT[x][y])
        # Chi
        for x in range(5):
            for y in range(5):
                state[x][y] = b[x][y] ^ ((~b[(x + 1) % 5][y]) & b[(x + 2) % 5][y])
        # Iota
        state[0][0] ^= rc


def keccak_sponge(data: bytes, delimited_suffix: int, out_length: int) -> bytes:
    """Keccak sponge with the given delimited suffix byte (0x01 Keccak, 0x1F SHAKE)."""
    state = [[0] * 5 for _ in range(5)]

    def absorb(block: bytes) -> None:
        for lane in range(_RATE // 8):
            word = int.from_bytes(block[lane * 8:(lane + 1) * 8], "little")
            state[lane % 5][lane // 5] ^= word
        _keccak_f1600(state)

    offset = 0
    while offset + _RATE <= len(data):
        absorb(data[offset:offset + _RATE])
        offset += _RATE
    final = bytearray(_RATE)
    tail = data[offset:]
    final[:len(tail)] = tail
    final[len(tail)] ^= delimited_suffix
    final[_RATE - 1] ^= 0x80
    absorb(bytes(final))

    out = bytearray()
    while len(out) < out_length:
        for lane in range(_RATE // 8):
            out += state[lane % 5][lane // 5].to_bytes(8, "little")
            if len(out) >= out_length:
                break
        if len(out) < out_length:
            _keccak_f1600(state)
    return bytes(out[:out_length])


def keccak256(data: bytes) -> bytes:
    """Keccak-256 digest (Ethereum's hash; NOT standardized SHA3-256)."""
    return keccak_sponge(bytes(data), 0x01, 32)
