"""
Minimal, zero-dependency QR Code (Byte mode, ECC Level L, Versions 1-6) SVG generator.
Designed for offline LAN URLs (up to 134 bytes).
"""

# (version, total_codewords, ec_codewords_per_block, num_blocks, data_codewords, align_coords)
_VERSIONS = [
    (1, 26, 7, 1, 19, []),
    (2, 44, 10, 1, 34, [6, 18]),
    (3, 70, 15, 1, 55, [6, 22]),
    (4, 100, 20, 1, 80, [6, 26]),
    (5, 134, 26, 1, 108, [6, 30]),
    (6, 172, 18, 2, 136, [6, 34]),
]

# GF(256) tables with primitive polynomial 0x11D
_EXP = [0] * 512
_LOG = [0] * 256
_x = 1
for _i in range(255):
    _EXP[_i] = _x
    _LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _EXP[_i] = _EXP[_i - 255]


def _gf_mul(a: int, b: int) -> int:
    return 0 if (a == 0 or b == 0) else _EXP[_LOG[a] + _LOG[b]]


def _rs_generator(degree: int) -> list[int]:
    poly = [1]
    for i in range(degree):
        nxt = [0] * (len(poly) + 1)
        factor = _EXP[i]
        for j, c in enumerate(poly):
            nxt[j] ^= c
            nxt[j + 1] ^= _gf_mul(c, factor)
        poly = nxt
    return poly


def _rs_remainder(data: list[int], ec_len: int) -> list[int]:
    gen = _rs_generator(ec_len)
    res = list(data) + [0] * ec_len
    for i in range(len(data)):
        coef = res[i]
        if coef != 0:
            for j in range(1, len(gen)):
                res[i + j] ^= _gf_mul(gen[j], coef)
    return res[len(data) :]


def _encode_data(payload: bytes):
    n = len(payload)
    ver_info = None
    for v in _VERSIONS:
        # Byte mode: 4-bit mode + 8-bit length + 8*n bits + up to 4-bit terminator
        if (4 + 8 + 8 * n) <= v[4] * 8:
            ver_info = v
            break
    if ver_info is None:
        raise ValueError("Payload too long for QR versions 1-6")

    ver, _total, ec_len, num_blocks, data_cap, align = ver_info

    bits = []
    def push(val: int, width: int):
        for shift in range(width - 1, -1, -1):
            bits.append((val >> shift) & 1)

    push(0b0100, 4)  # Byte mode
    push(n, 8)       # Length
    for b in payload:
        push(b, 8)
    # Terminator
    term = min(4, data_cap * 8 - len(bits))
    push(0, term)
    # Byte align
    while len(bits) % 8 != 0:
        bits.append(0)

    data_bytes = []
    for i in range(0, len(bits), 8):
        byte = 0
        for b in bits[i : i + 8]:
            byte = (byte << 1) | b
        data_bytes.append(byte)

    pad = [0xEC, 0x11]
    p = 0
    while len(data_bytes) < data_cap:
        data_bytes.append(pad[p & 1])
        p += 1

    # Split into blocks and interleave
    block_size = data_cap // num_blocks
    data_blocks = []
    ec_blocks = []
    for b in range(num_blocks):
        blk = data_bytes[b * block_size : (b + 1) * block_size]
        data_blocks.append(blk)
        ec_blocks.append(_rs_remainder(blk, ec_len))

    codewords = []
    for i in range(block_size):
        for blk in data_blocks:
            codewords.append(blk[i])
    for i in range(ec_len):
        for ec in ec_blocks:
            codewords.append(ec[i])

    return ver, align, codewords


def _format_bits(mask: int) -> int:
    # ECC Level L = 01, format = (01 << 3) | mask
    data = (0b01 << 3) | mask
    rem = data << 10
    gen = 0b10100110111
    for i in range(4, -1, -1):
        if rem & (1 << (i + 10)):
            rem ^= gen << i
    return ((data << 10) | rem) ^ 0b101010000010010


def _build_matrix(ver: int, align: list[int], codewords: list[int]) -> list[list[int]]:
    size = 17 + 4 * ver
    grid = [[-1] * size for _ in range(size)]
    is_func = [[False] * size for _ in range(size)]

    def set_func(r: int, c: int, val: int):
        if 0 <= r < size and 0 <= c < size:
            grid[r][c] = val
            is_func[r][c] = True

    # Finder patterns + separators
    for fr, fc in ((0, 0), (0, size - 7), (size - 7, 0)):
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = fr + dr, fc + dc
                if 0 <= r < size and 0 <= c < size:
                    in_outer = 0 <= dr <= 6 and 0 <= dc <= 6
                    on_border = dr in (0, 6) or dc in (0, 6)
                    in_center = 2 <= dr <= 4 and 2 <= dc <= 4
                    val = 1 if (in_outer and (on_border or in_center)) else 0
                    set_func(r, c, val)

    # Alignment patterns
    for ar in align:
        for ac in align:
            if is_func[ar][ac]:
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    val = 1 if (max(abs(dr), abs(dc)) != 1) else 0
                    set_func(ar + dr, ac + dc, val)

    # Timing patterns
    for i in range(8, size - 8):
        if not is_func[6][i]:
            set_func(6, i, 1 - (i % 2))
        if not is_func[i][6]:
            set_func(i, 6, 1 - (i % 2))

    # Reserve format info areas + dark module
    for i in range(9):
        if i != 6:
            is_func[8][i] = True
            is_func[i][8] = True
    for i in range(8):
        is_func[8][size - 1 - i] = True
        is_func[size - 1 - i][8] = True
    set_func(size - 8, 8, 1)

    # Place data bits
    bit_stream = []
    for cw in codewords:
        for shift in range(7, -1, -1):
            bit_stream.append((cw >> shift) & 1)

    idx = 0
    upward = True
    col = size - 1
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for row in rows:
            for dc in (0, -1):
                c = col + dc
                if not is_func[row][c]:
                    grid[row][c] = bit_stream[idx] if idx < len(bit_stream) else 0
                    idx += 1
        upward = not upward
        col -= 2

    # Apply mask 0: (r + c) % 2 == 0 (clean & simple)
    mask = 0
    for r in range(size):
        for c in range(size):
            if not is_func[r][c] and ((r + c) % 2 == 0):
                grid[r][c] ^= 1

    # Write format bits (ISO/IEC 18004: bit 14 is MSB, bit 0 is LSB)
    fmt = _format_bits(mask)
    # First copy around top-left finder
    tl_coords = [
        (8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8),
        (7, 8), (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8),
    ]
    # Second copy along bottom-left and top-right finders
    br_coords = [
        (size - 1, 8), (size - 2, 8), (size - 3, 8), (size - 4, 8),
        (size - 5, 8), (size - 6, 8), (size - 7, 8),
        (8, size - 8), (8, size - 7), (8, size - 6), (8, size - 5),
        (8, size - 4), (8, size - 3), (8, size - 2), (8, size - 1),
    ]
    for idx_b, (r, c) in enumerate(tl_coords):
        grid[r][c] = (fmt >> (14 - idx_b)) & 1
    for idx_b, (r, c) in enumerate(br_coords):
        grid[r][c] = (fmt >> (14 - idx_b)) & 1

    return grid


def make_svg(text: str, border: int = 4) -> str:
    ver, align, codewords = _encode_data(text.encode("utf-8"))
    matrix = _build_matrix(ver, align, codewords)
    size = len(matrix)
    total = size + border * 2
    rects = []
    for r, row in enumerate(matrix):
        for c, val in enumerate(row):
            if val:
                rects.append(f'<rect x="{c + border}" y="{r + border}" width="1" height="1"/>')
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {total} {total}" '
        f'shape-rendering="crispEdges">'
        f'<rect width="{total}" height="{total}" fill="#ffffff"/>'
        f'<g fill="#000000">{"".join(rects)}</g></svg>'
    )


def make_text(text: str, border: int = 2) -> str:
    """The same code for a terminal: two rows per line, black on white in any colour theme."""
    ver, align, codewords = _encode_data(text.encode("utf-8"))
    matrix = _build_matrix(ver, align, codewords)
    size = len(matrix) + border * 2
    grid = [[0] * size for _ in range(size + 1)]
    for r, row in enumerate(matrix):
        for c, val in enumerate(row):
            grid[r + border][c + border] = 1 if val else 0
    blocks = {(0, 0): " ", (1, 0): "\u2580", (0, 1): "\u2584", (1, 1): "\u2588"}
    lines = ("".join(blocks[pair] for pair in zip(grid[r], grid[r + 1])) for r in range(0, size, 2))
    return "\n".join(f"\x1b[30;107m{line}\x1b[0m" for line in lines)


if __name__ == "__main__":
    import sys

    print(make_text(sys.argv[1]))
