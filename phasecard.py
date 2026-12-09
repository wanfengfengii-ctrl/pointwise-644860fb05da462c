"""phasecard —— 交错录波的双路裁发与冷读。

原卷（PC01）保存增量位流；issue() 按原点号奇偶把一路绝对值裁成卡（PC02），
漏算另一路增量就会读错，因此裁发时两路增量都参与累加。open() 仅凭卡冷开，
卡.at(i) 以记录深度级开销返回第 i 点 i16。

线格式（字段与字节均低位先）：
    魔数 4B | 小端 u16 条数 | 位流 | 小端 u32 CRC32（覆盖前文）
位流每条记录以 2 位标签开头：
    0: i16 字面值（原卷为增量，从零连续累加；卡为绝对值，按 i16 回绕）
    1: u16 a, u16 b              —— 两条先前条拼接
    2: u16 a, u32 n              —— 先前条重复 n 遍（正 u32）；
       卡的 2 另接 i16 首移、i16 步移：第 j 遍各值加 首移 + j*步移
末条为整件，每条 <= 2^40 点，位流末补零至字节边界。
坏魔数、错长、截断、尾随、非法记录、非零补位、坏CRC 或空路一律返 None；
拒发零追加，同出口可续发，已开卡照查（越界抛 ValueError）。
"""

import zlib

__all__ = ["issue", "open", "Card"]

_MAGIC_VOLUME = b"PC01"
_MAGIC_CARD = b"PC02"
_MAX_VOLUME_RECORDS = 4096            # 原卷 1..4096 条
_MAX_CARD_RECORDS = 0xFFFF            # 卡非空即可，条数受 u16 限制
_MAX_POINTS = 1 << 40                 # 每条 <= 2^40 点
# 合法件的最大字节数（条数上限 x 单条最大位数），超出即尾随垃圾。
_MAX_VOLUME_BYTES = 4 + 2 + ((_MAX_VOLUME_RECORDS * 50 + 7) // 8) + 4
_MAX_CARD_BYTES = 4 + 2 + ((_MAX_CARD_RECORDS * 82 + 7) // 8) + 4
_EMIT_PIECE = 4096                    # emit 追加片 <= 4KiB


class _Truncated(Exception):
    pass


def _s16(v):
    """折到 i16 有符号域（按 i16 回绕）。"""
    v &= 0xFFFF
    return v - 0x10000 if v >= 0x8000 else v


class _Bits:
    """低位先位流读取器。"""

    __slots__ = ("d", "pos", "nbits")

    def __init__(self, d):
        self.d = d
        self.pos = 0
        self.nbits = len(d) * 8

    def read(self, n):
        p = self.pos
        if p + n > self.nbits:
            raise _Truncated
        d = self.d
        v = 0
        sh = 0
        while n:
            take = 8 - (p & 7)
            if take > n:
                take = n
            v |= ((d[p >> 3] >> (p & 7)) & ((1 << take) - 1)) << sh
            sh += take
            p += take
            n -= take
        self.pos = p
        return v


class _BitWriter:
    """低位先位流写出器，finish() 自动末补零。"""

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


def _collect(chunks, limit):
    """单遍收齐 bytes 片；超上限（必为尾随垃圾）返 None。"""
    if isinstance(chunks, (bytes, bytearray, memoryview)):
        chunks = (chunks,)
    buf = bytearray()
    for c in chunks:
        buf += c
        if len(buf) > limit:
            return None
    return bytes(buf)


def _parse(data, magic, max_records, is_card):
    """解析并全量校验；合法返 (records, lens, sums)，否则 None。"""
    if data is None or len(data) < 11:
        return None  # 截断
    if data[:4] != magic:
        return None  # 坏魔数
    count = data[4] | (data[5] << 8)
    if count == 0 or count > max_records:
        return None  # 错长
    bits = _Bits(data[6:-4])
    records = []
    lens = []
    sums = []
    try:
        for idx in range(count):
            tag = bits.read(2)
            if tag == 3:
                return None  # 非法记录
            if tag == 0:
                v = _s16(bits.read(16))
                records.append((0, v))
                lens.append(1)
                sums.append(v & 0xFFFF)
            elif tag == 1:
                a = bits.read(16)
                b = bits.read(16)
                if a >= idx or b >= idx:
                    return None  # 非法记录：非先前条号
                ln = lens[a] + lens[b]
                if ln > _MAX_POINTS:
                    return None  # 非法记录：超 2^40 点
                records.append((1, a, b))
                lens.append(ln)
                sums.append((sums[a] + sums[b]) & 0xFFFF)
            else:
                a = bits.read(16)
                n = bits.read(32)
                if is_card:
                    first = _s16(bits.read(16))
                    step = _s16(bits.read(16))
                if a >= idx or n == 0:
                    return None  # 非法记录
                ln = lens[a] * n
                if ln > _MAX_POINTS:
                    return None  # 非法记录：超 2^40 点
                if is_card:
                    records.append((2, a, n, first, step))
                else:
                    records.append((2, a, n))
                lens.append(ln)
                sums.append((sums[a] * n) & 0xFFFF)
        rest = bits.nbits - bits.pos
        if rest > 7:
            return None  # 尾随
        if rest and bits.read(rest) != 0:
            return None  # 非零补位
    except _Truncated:
        return None  # 截断
    crc_got = int.from_bytes(data[-4:], "little")
    if zlib.crc32(data[:-4]) & 0xFFFFFFFF != crc_got:
        return None  # 坏CRC
    return records, lens, sums


class Card:
    """冷开的卡：只存记录 DAG，at(i) 按需解析，不物化整件。"""

    __slots__ = ("_records", "_lens")

    def __init__(self, records, lens):
        self._records = records
        self._lens = lens

    def __len__(self):
        return self._lens[-1]  # 末条为整件

    def at(self, i):
        """返第 i 点（i 从 0 起）i16；越界抛 ValueError。"""
        if not isinstance(i, int):
            raise TypeError("条号须为整数")
        if i < 0 or i >= self._lens[-1]:
            raise ValueError("越界")
        records = self._records
        lens = self._lens
        stack = [(len(records) - 1, i, 0)]
        while stack:
            rid, idx, shift = stack.pop()
            rec = records[rid]
            tag = rec[0]
            if tag == 0:
                return _s16(rec[1] + shift)
            if tag == 1:
                la = lens[rec[1]]
                if idx < la:
                    stack.append((rec[1], idx, shift))
                else:
                    stack.append((rec[2], idx - la, shift))
            else:
                la = lens[rec[1]]
                j, rem = divmod(idx, la)
                stack.append((rec[1], rem, shift + rec[3] + j * rec[4]))
        raise AssertionError("unreachable")


def open(chunks):
    """仅凭卡冷开；坏魔数、错长、截断、尾随、非法记录、非零补位、
    坏CRC 或空路返 None。"""
    data = _collect(chunks, _MAX_CARD_BYTES)
    parsed = _parse(data, _MAGIC_CARD, _MAX_CARD_RECORDS, True)
    if parsed is None:
        return None
    records, lens, _ = parsed
    if lens[-1] == 0:
        return None  # 空路
    return Card(records, lens)


class _LaneBuilder:
    """把原卷记录 DAG 变换为卡记录 DAG：只留目标奇偶路的绝对值。

    对每条原卷记录 R 与起始奇偶 p，构造"R 内相对零点累加、全局点号奇偶
    等于目标路的点"的卡记录；拼接处用 count=1 的移位重复条补基值，
    奇长重复按双遍单元合成。结果为空（None）表示该路无点。
    """

    __slots__ = ("vr", "vl", "vs", "lane", "records", "lens", "memo", "litmemo")

    def __init__(self, vr, vl, vs, lane):
        self.vr = vr
        self.vl = vl
        self.vs = vs
        self.lane = lane
        self.records = []
        self.lens = []
        self.memo = {}
        self.litmemo = {}

    def _lit(self, v):
        v = _s16(v)
        got = self.litmemo.get(v)
        if got is not None:
            return got
        self.records.append((0, v))
        self.lens.append(1)
        self.litmemo[v] = len(self.records) - 1
        return len(self.records) - 1

    def _cat(self, a, b):
        self.records.append((1, a, b))
        self.lens.append(self.lens[a] + self.lens[b])
        return len(self.records) - 1

    def _rep(self, a, n, first, step):
        self.records.append((2, a, n, _s16(first), _s16(step)))
        self.lens.append(self.lens[a] * n)
        return len(self.records) - 1

    def _concat(self, x, y):
        if x is None:
            return y
        if y is None:
            return x
        return self._cat(x, y)

    def _shift(self, x, s):
        """整体加常数 s（i16 回绕）；用 count=1 的移位重复条实现。"""
        if x is None:
            return None
        s = _s16(s)
        if s == 0:
            return x
        rec = self.records[x]
        if rec[0] == 0:
            return self._lit(rec[1] + s)
        if rec[0] == 2 and rec[2] == 1:
            return self._rep(rec[1], 1, rec[3] + s, 0)
        return self._rep(x, 1, s, 0)

    def _children(self, rid, p):
        rec = self.vr[rid]
        tag = rec[0]
        if tag == 0:
            return ()
        if tag == 1:
            a, b = rec[1], rec[2]
            return ((a, p), (b, p ^ (self.vl[a] & 1)))
        a, n = rec[1], rec[2]
        if n == 1 or not (self.vl[a] & 1):
            return ((a, p),)
        return ((a, p), (a, p ^ 1))

    def _compute(self, rid, p):
        rec = self.vr[rid]
        tag = rec[0]
        if tag == 0:
            return self._lit(rec[1]) if p == self.lane else None
        if tag == 1:
            a, b = rec[1], rec[2]
            xa = self.memo[(a, p)]
            xb = self.memo[(b, p ^ (self.vl[a] & 1))]
            return self._concat(xa, self._shift(xb, self.vs[a]))
        a, n = rec[1], rec[2]
        if n == 1:
            return self.memo[(a, p)]
        sa = self.vs[a]
        if not (self.vl[a] & 1):
            xa = self.memo[(a, p)]
            if xa is None:
                return None
            return self._rep(xa, n, 0, sa)  # 第 j 遍基值 j*sa
        x0 = self.memo[(a, p)]
        x1 = self.memo[(a, p ^ 1)]
        unit = self._concat(x0, self._shift(x1, sa))  # 双遍单元
        pairs = n // 2
        if unit is None or pairs == 0:
            whole = None
        elif pairs == 1:
            whole = unit
        else:
            whole = self._rep(unit, pairs, 0, 2 * sa)
        if n % 2 == 0:
            return whole
        tail = self._shift(x0, (n - 1) * sa)  # 奇数遍余下最后一遍
        return self._concat(whole, tail)

    def run(self):
        """自末条（整件，起始奇偶 0）后序构造；返根记录号或 None。"""
        root = (len(self.vr) - 1, 0)
        stack = [root]
        while stack:
            key = stack[-1]
            if key in self.memo:
                stack.pop()
                continue
            deps = [c for c in self._children(*key) if c not in self.memo]
            if deps:
                stack.extend(deps)
                continue
            self.memo[key] = self._compute(*key)
            stack.pop()
        return self.memo[root]


def _write_card(records):
    if len(records) > _MAX_CARD_RECORDS:
        return None
    w = _BitWriter()
    for rec in records:
        tag = rec[0]
        if tag == 0:
            w.put(0, 2)
            w.put(rec[1] & 0xFFFF, 16)
        elif tag == 1:
            w.put(1, 2)
            w.put(rec[1], 16)
            w.put(rec[2], 16)
        else:
            w.put(2, 2)
            w.put(rec[1], 16)
            w.put(rec[2], 32)
            w.put(rec[3] & 0xFFFF, 16)
            w.put(rec[4] & 0xFFFF, 16)
    out = bytearray(_MAGIC_CARD + len(records).to_bytes(2, "little"))
    out += w.finish()
    out += (zlib.crc32(bytes(out)) & 0xFFFFFFFF).to_bytes(4, "little")
    return bytes(out)


def issue(chunks, lane, emit):
    """单遍读原卷，按原点号奇偶裁出一路发卡，返该路点数。

    坏魔数、错长、截断、尾随、非法记录、非零补位、坏CRC 或空路返 None，
    且拒发零追加；同出口可续发。
    """
    if lane not in (0, 1):
        raise ValueError("lane 只能取 0 或 1")
    data = _collect(chunks, _MAX_VOLUME_BYTES)
    parsed = _parse(data, _MAGIC_VOLUME, _MAX_VOLUME_RECORDS, False)
    if parsed is None:
        return None
    records, lens, sums = parsed
    builder = _LaneBuilder(records, lens, sums, lane)
    root = builder.run()
    if root is None:
        return None  # 空路
    if root != len(builder.records) - 1:
        # 末条须为整件：包一层一遍零移位重复条（正常路径不会走到）。
        root = builder._rep(root, 1, 0, 0)
    out = _write_card(builder.records)
    if out is None:
        return None
    for off in range(0, len(out), _EMIT_PIECE):
        emit(bytes(out[off:off + _EMIT_PIECE]))
    return builder.lens[root]
