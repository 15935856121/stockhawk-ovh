"""Local ISO/IEC 18004 byte-mode QR encoder, versions 1–6, error correction L."""
from itertools import groupby

# Data codewords, Reed–Solomon blocks, parity bytes per block.
SPECS = ((19, 1, 7), (34, 1, 10), (55, 1, 15), (80, 1, 20), (108, 1, 26), (136, 2, 18))
MASKS = (
    lambda x, y: (x + y) % 2 == 0,
    lambda x, y: y % 2 == 0,
    lambda x, y: x % 3 == 0,
    lambda x, y: (x + y) % 3 == 0,
    lambda x, y: (y // 2 + x // 3) % 2 == 0,
    lambda x, y: x * y % 2 + x * y % 3 == 0,
    lambda x, y: (x * y % 2 + x * y % 3) % 2 == 0,
    lambda x, y: ((x + y) % 2 + x * y % 3) % 2 == 0,
)


def _gf_mul(x, y):
    result = 0
    while y:
        if y & 1:
            result ^= x
        x <<= 1
        if x & 256:
            x ^= 0x11D
        y >>= 1
    return result


def _parity(block, length):
    generator, root = [1], 1
    for _ in range(length):
        expanded = [0] * (len(generator) + 1)
        for i, coefficient in enumerate(generator):
            expanded[i] ^= coefficient
            expanded[i + 1] ^= _gf_mul(coefficient, root)
        generator, root = expanded, _gf_mul(root, 2)
    work = [*block, *([0] * length)]
    for i in range(len(block)):
        factor = work[i]
        if factor:
            for j, coefficient in enumerate(generator):
                work[i + j] ^= _gf_mul(coefficient, factor)
    return work[-length:]


def _codewords(data, capacity, count, parity_size):
    bits = f"0100{len(data):08b}" + "".join(f"{value:08b}" for value in data)
    bits += "0" * min(4, capacity * 8 - len(bits))
    bits += "0" * (-len(bits) % 8)
    codewords = [int(bits[i:i + 8], 2) for i in range(0, len(bits), 8)]
    codewords.extend([0xEC, 0x11][i % 2] for i in range(capacity - len(codewords)))
    size = capacity // count
    blocks = [codewords[i:i + size] for i in range(0, capacity, size)]
    ecc = [_parity(block, parity_size) for block in blocks]
    return [byte for group in (blocks, ecc) for position in zip(*group) for byte in position]


def _format(cells, mask):
    size = len(cells)
    value = (1 << 3) | mask  # Error correction level L.
    remainder = value
    for _ in range(10):
        remainder = (remainder << 1) ^ ((remainder >> 9) * 0x537)
    encoded = ((value << 10) | remainder) ^ 0x5412

    def set_bit(x, y, i):
        cells[y][x] = bool(encoded & (1 << i))

    for i in range(6):
        set_bit(8, i, i)
    set_bit(8, 7, 6)
    set_bit(8, 8, 7)
    set_bit(7, 8, 8)
    for i in range(9, 15):
        set_bit(14 - i, 8, i)
    for i in range(8):
        set_bit(size - 1 - i, 8, i)
    for i in range(8, 15):
        set_bit(8, size - 15 + i, i)
    cells[size - 8][8] = True


def _layout(size, version):
    cells = [[None] * size for _ in range(size)]
    for cx, cy in ((3, 3), (size - 4, 3), (3, size - 4)):
        for y in range(max(0, cy - 4), min(size, cy + 5)):
            for x in range(max(0, cx - 4), min(size, cx + 5)):
                distance = max(abs(x - cx), abs(y - cy))
                cells[y][x] = distance not in (2, 4)
    for i in range(8, size - 8):
        cells[6][i] = cells[i][6] = i % 2 == 0
    if version > 1:
        center = size - 7
        for y in range(center - 2, center + 3):
            for x in range(center - 2, center + 3):
                cells[y][x] = max(abs(x - center), abs(y - center)) != 1
    _format(cells, 0)
    return cells


def _penalty(cells):
    size = len(cells)
    score = 0
    for line in [*cells, *zip(*cells)]:
        for _, run in groupby(line):
            length = sum(1 for _ in run)
            if length >= 5:
                score += length - 2
        bits = "".join("1" if bit else "0" for bit in line)
        score += 40 * (bits.count("00001011101") + bits.count("10111010000"))
    for y in range(1, size):
        for x in range(1, size):
            if cells[y][x] == cells[y - 1][x] == cells[y][x - 1] == cells[y - 1][x - 1]:
                score += 3
    dark = sum(sum(row) for row in cells)
    return score + 10 * (abs(20 * dark - 10 * size * size) // (size * size))


def matrix(text):
    data = text.encode("utf-8")
    for version, (capacity, blocks, parity) in enumerate(SPECS, 1):
        if 12 + 8 * len(data) <= 8 * capacity:
            break
    else:
        raise ValueError("Text is too long for a version 6 QR code")
    size = 17 + 4 * version
    base = _layout(size, version)
    data_bits = "".join(f"{byte:08b}" for byte in _codewords(data, capacity, blocks, parity))
    positions = []
    right = size - 1
    while right >= 1:
        if right == 6:
            right = 5
        upward = ((right + 1) & 2) == 0
        for y in range(size - 1, -1, -1) if upward else range(size):
            positions.extend((x, y) for x in (right, right - 1) if base[y][x] is None)
        right -= 2
    bits = data_bits.ljust(len(positions), "0")
    best, best_score = None, float("inf")
    for mask, invert in enumerate(MASKS):
        cells = [row.copy() for row in base]
        _format(cells, mask)
        for (x, y), bit in zip(positions, bits):
            cells[y][x] = (bit == "1") ^ invert(x, y)
        score = _penalty(cells)
        if score < best_score:
            best, best_score = cells, score
    return best


def render(text):
    cells = matrix(text)
    view = len(cells) + 8
    path = "".join(f"M{x + 4},{y + 4}h1v1h-1z"
                   for y, row in enumerate(cells) for x, dark in enumerate(row) if dark)
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {view} {view}" shape-rendering="crispEdges" aria-hidden="true">'
            f'<rect width="{view}" height="{view}" fill="#fff"/><path d="{path}" fill="#000"/></svg>')
