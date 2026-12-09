"""pcsample —— 备料助手：构造原卷/卡、推算期望值，仅供 demo、verify 使用。

不属于 phasecard 的业务 API；这里只复刻线格式写出侧与朴素参照模型。
"""

import random
import zlib

_MAGIC_VOLUME = b"PC01"
_MAGIC_CARD = b"PC02"


class BitWriter:
    """低位先位流写出器（与 phasecard 内部实现相互独立）。"""

    __slots__ = ("buf", "acc", "cnt")

    def __init__(self):
        self.buf = bytearray()
        self.acc = 0
        self.cnt = 0

    def put(self, value, n):
        self.acc |= (value & ((1 << n) - 1)) << self.cnt
        self.cnt += n
        while self.cnt >= 8:
            self.buf.append(self.acc & 0xFF)
            self.acc >>= 8
            self.cnt -= 8

    def finish(self):
        if self.cnt:
            self.buf.append(self.acc & 0xFF)
            self.acc = 0
            self.cnt = 0
        return bytes(self.buf)


def _wrap(magic, records, put_record):
    w = BitWriter()
    for rec in records:
        put_record(w, rec)
    out = bytearray(magic + len(records).to_bytes(2, "little"))
    out += w.finish()
    out += (zlib.crc32(bytes(out)) & 0xFFFFFFFF).to_bytes(4, "little")
    return bytes(out)


def write_volume(records):
    """records: ("lit", v) | ("cat", a, b) | ("rep", a, n)。"""
    def put(w, rec):
        tag = rec[0]
        if tag == "lit":
            w.put(0, 2)
            w.put(rec[1] & 0xFFFF, 16)
        elif tag == "cat":
            w.put(1, 2)
            w.put(rec[1], 16)
            w.put(rec[2], 16)
        elif tag == "rep":
            w.put(2, 2)
            w.put(rec[1], 16)
            w.put(rec[2], 32)
        else:
            raise ValueError(tag)
    return _wrap(_MAGIC_VOLUME, records, put)


def write_card(records):
    """records: ("lit", v) | ("cat", a, b) | ("rep", a, n, first, step)。"""
    def put(w, rec):
        tag = rec[0]
        if tag == "lit":
            w.put(0, 2)
            w.put(rec[1] & 0xFFFF, 16)
        elif tag == "cat":
            w.put(1, 2)
            w.put(rec[1], 16)
            w.put(rec[2], 16)
        elif tag == "rep":
            w.put(2, 2)
            w.put(rec[1], 16)
            w.put(rec[2], 32)
            w.put(rec[3] & 0xFFFF, 16)
            w.put(rec[4] & 0xFFFF, 16)
        else:
            raise ValueError(tag)
    return _wrap(_MAGIC_CARD, records, put)


def example_volume():
    """题面例题：增量 1,2,3 重复两遍。"""
    return write_volume([
        ("lit", 1), ("lit", 2), ("lit", 3),
        ("cat", 0, 1), ("cat", 3, 2), ("rep", 4, 2),
    ])


def big_deltas(seed=9173, points=1023):
    """Random(9173).randint(-32768,32767) 造 1023 点增量。"""
    rng = random.Random(seed)
    return [rng.randint(-32768, 32767) for _ in range(points)]


def big_volume(seed=9173, points=1023, repeats=1 << 27):
    """1023 点增量重复 2^27 遍的原卷（拼接链 + 一条重复记录）。"""
    recs = [("lit", d) for d in big_deltas(seed, points)]
    prev = 0
    for k in range(1, points):
        recs.append(("cat", prev, k))
        prev = len(recs) - 1
    recs.append(("rep", prev, repeats))
    return write_volume(recs)


def lane_of(deltas, lane):
    """朴素参照：增量从零连续累加（i16 回绕），按点号奇偶取一路。"""
    acc = 0
    out = []
    for i, d in enumerate(deltas):
        acc = (acc + d) & 0xFFFF
        if (i & 1) == lane:
            out.append(acc - 0x10000 if acc >= 0x8000 else acc)
    return out


class BigModel:
    """大卷参照模型：O(1) 推算任一路任一点的绝对值。"""

    def __init__(self, deltas, repeats):
        self.repeats = repeats
        self.block = len(deltas)
        pre = []
        acc = 0
        for d in deltas:
            acc = (acc + d) & 0xFFFF
            pre.append(acc)
        self.prefix = pre
        self.total = acc  # 一整遍增量和（mod 2^16）
        self.total_points = self.block * repeats

    def lane_len(self, lane):
        return (self.total_points + 1) // 2 if lane == 0 else self.total_points // 2

    def at(self, lane, k):
        i = 2 * k + lane
        q, m = divmod(i, self.block)
        v = (q * self.total + self.prefix[m]) & 0xFFFF
        return v - 0x10000 if v >= 0x8000 else v
