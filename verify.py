#!/usr/bin/env python3
"""verify.py —— phasecard 全量校验入口。

逐项检查；任何一项失败即以非零退出码报告，退出零仅表示实际覆盖的检查通过。
"""

import random
import sys
import tracemalloc
import zlib

import phasecard
import pcsample

FAILURES = []


def check(cond, label):
    print(("  ok   " if cond else "  FAIL ") + label)
    if not cond:
        FAILURES.append(label)


def section(title):
    print("== " + title)


def recrc(prefix):
    """重算 CRC（用于构造尾随、非零补位等结构合法但内容被拒的件）。"""
    return prefix + (zlib.crc32(prefix) & 0xFFFFFFFF).to_bytes(4, "little")


def check_example():
    section("例题：增量 1,2,3 重复两遍 -> 两路 1,6,9 / 3,7,12")
    vol = pcsample.example_volume()
    outs = ([], [])
    n0 = phasecard.issue([vol], 0, outs[0].append)
    n1 = phasecard.issue([vol], 1, outs[1].append)
    check(n0 == 3 and n1 == 3, "issue 返点数 3 / 3")
    c0 = phasecard.open(outs[0])
    c1 = phasecard.open(outs[1])
    check(c0 is not None and [c0.at(i) for i in range(3)] == [1, 6, 9],
          "0 路读出 1,6,9")
    check(c1 is not None and [c1.at(i) for i in range(3)] == [3, 7, 12],
          "1 路读出 3,7,12")
    check(all(len(p) <= 4096 for p in outs[0] + outs[1]), "emit 片均 <= 4KiB")
    for bad_i in (-1, 3, 10 ** 9):
        try:
            c0.at(bad_i)
            check(False, "越界 at(%d) 抛 ValueError" % bad_i)
        except ValueError:
            check(True, "越界 at(%d) 抛 ValueError" % bad_i)


def check_big():
    section("大卷：Random(9173) 1023 点增量重复 2^27 遍")
    deltas = pcsample.big_deltas()
    vol = pcsample.big_volume()
    model = pcsample.BigModel(deltas, 1 << 27)
    per_lane = model.lane_len(0)
    check(model.total_points == 1023 * (1 << 27)
          and per_lane == model.lane_len(1), "总点数为偶，两路各半")

    outs = ([], [])
    ns = [phasecard.issue([vol], lane, outs[lane].append) for lane in (0, 1)]
    check(ns == [per_lane, per_lane], "issue 返点数 = 1023*2^26 = %d" % per_lane)
    blobs = (b"".join(outs[0]), b"".join(outs[1]))
    check(0 < len(blobs[0]) <= 64 * 1024 and 0 < len(blobs[1]) <= 64 * 1024,
          "每卡 <= 64KiB（实测 %d / %d 字节）" % (len(blobs[0]), len(blobs[1])))

    cards = (phasecard.open(outs[0]), phasecard.open(outs[1]))
    check(cards[0] is not None and cards[1] is not None, "双路卡冷开成功")
    check(len(cards[0]) == per_lane and len(cards[1]) == per_lane, "卡长 = 路点数")

    rng = random.Random(20261209)
    picks = [0, 1, 2, 3, per_lane - 2, per_lane - 1]
    picks += [rng.randrange(per_lane) for _ in range(300)]
    ok0 = all(cards[0].at(k) == model.at(0, k) for k in picks)
    ok1 = all(cards[1].at(k) == model.at(1, k) for k in picks)
    check(ok0, "0 路抽点 %d 处与参照一致" % len(picks))
    check(ok1, "1 路抽点 %d 处与参照一致" % len(picks))

    # 输入分片方式不影响裁发结果（单遍输入 bytes 片 <= 4KiB）
    def chopped(data, size):
        return [data[i:i + size] for i in range(0, len(data), size)]
    ref = blobs[0]
    same = True
    for size in (1, 3, 1024, 4096, len(vol)):
        out = []
        phasecard.issue(chopped(vol, size), 0, out.append)
        same = same and b"".join(out) == ref
    out = []
    phasecard.issue(iter(chopped(vol, 7)), 0, out.append)  # 生成器单遍输入
    check(same and b"".join(out) == ref, "分片/生成器输入裁发结果一致")


def check_memory():
    section("备料后双路裁发及冷读：tracemalloc 峰值增量 <= 8MiB，仅堆暂存")
    vol = pcsample.big_volume()          # 备料
    model = pcsample.BigModel(pcsample.big_deltas(), 1 << 27)
    tracemalloc.start()
    try:
        outs = ([], [])
        n0 = phasecard.issue([vol], 0, outs[0].append)
        n1 = phasecard.issue([vol], 1, outs[1].append)
        c0 = phasecard.open(outs[0])     # 冷读
        c1 = phasecard.open(outs[1])
        picks = [0, 1, 2, 123456789, n0 // 2, n0 - 1]
        got = [c0.at(k) for k in picks] + [c1.at(k) for k in picks]
        want = [model.at(0, k) for k in picks] + [model.at(1, k) for k in picks]
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    check(got == want, "冷读抽点值正确")
    check(peak <= 8 * 1024 * 1024,
          "峰值增量 %.2f MiB <= 8 MiB" % (peak / 1024 / 1024))


def check_rejections():
    section("受控拒绝：拒发零追加，同出口续发，已开卡照查")
    vol = pcsample.example_volume()
    one = pcsample.write_volume([("lit", 7)])

    pad = bytearray(one[:-4])            # 单条 i16：18 位，补位区第 18 位置 1
    pad[8] |= 0x04
    volume_cases = [
        ("坏魔数", bytes([vol[0] ^ 1]) + vol[1:]),
        ("错长-条数零", recrc(b"PC01" + b"\x00\x00" + b"\x00")),
        ("错长-条数超限", recrc(b"PC01" + (4097).to_bytes(2, "little") + b"\x00")),
        ("截断-头", vol[:8]),
        ("截断-尾", vol[:-1]),
        ("尾随", recrc(vol[:-4] + b"\x00")),
        ("非法记录-标签3", recrc(b"PC01" + (1).to_bytes(2, "little") + b"\x03")),
        ("非法记录-引用自身", pcsample.write_volume([("lit", 1), ("cat", 1, 0)])),
        ("非法记录-引用未来", pcsample.write_volume([("lit", 1), ("cat", 0, 2)])),
        ("非法记录-重复数零", pcsample.write_volume([("lit", 1), ("rep", 0, 0)])),
        ("非法记录-超2^40点", pcsample.write_volume(
            [("lit", 1), ("rep", 0, 0xFFFFFFFF), ("rep", 1, 0xFFFFFFFF)])),
        ("非零补位", recrc(bytes(pad))),
        ("坏CRC", vol[:-1] + bytes([vol[-1] ^ 0xFF])),
        ("空路", None),  # 特殊处理：单点原卷裁 1 路
    ]
    for name, blob in volume_cases:
        out = []
        if blob is None:
            r = phasecard.issue([one], 1, out.append)
        else:
            r = phasecard.issue([blob], 0, out.append)
        check(r is None and len(out) == 0, "原卷拒发-%s（None 且零追加）" % name)

    # 同出口续发：拒绝之后同一出口继续裁发，卡仍可读
    outlet = []
    phasecard.issue([vol[:-1]], 0, outlet.append)   # 截断 -> 拒发零追加
    mark0 = len(outlet)
    n0 = phasecard.issue([vol], 0, outlet.append)   # 同出口续发
    mark1 = len(outlet)
    n1 = phasecard.issue([vol], 1, outlet.append)
    c0 = phasecard.open(outlet[mark0:mark1])
    c1 = phasecard.open(outlet[mark1:])
    check(mark0 == 0 and n0 == 3 and n1 == 3
          and c0 is not None and c1 is not None
          and [c0.at(i) for i in range(3)] == [1, 6, 9]
          and [c1.at(i) for i in range(3)] == [3, 7, 12],
          "同出口续发：拒绝后同一出口继续裁发可读")

    # 已开卡照查：后续拒绝不影响已开卡，越界仍抛 ValueError
    phasecard.issue([vol[:-2]], 0, [].append)
    still = c0.at(0) == 1 and c0.at(2) == 9
    try:
        c0.at(3)
        bounded = False
    except ValueError:
        bounded = True
    check(still and bounded, "已开卡照查：读值不变、越界仍抛 ValueError")

    # 空路的另一面：同一单点原卷裁 0 路应正常
    out = []
    r = phasecard.issue([one], 0, out.append)
    c = phasecard.open(out)
    check(r == 1 and c is not None and c.at(0) == 7, "单点原卷 0 路一点")

    # 卡侧拒绝：open 对同类畸形一律返 None
    out = []
    phasecard.issue([vol], 0, out.append)
    good_card = b"".join(out)
    card_one = pcsample.write_card([("lit", 5)])
    padc = bytearray(card_one[:-4])
    padc[8] |= 0x04
    card_cases = [
        ("坏魔数", bytes([good_card[0] ^ 1]) + good_card[1:]),
        ("原卷充卡", vol),
        ("错长-条数零", recrc(b"PC02" + b"\x00\x00" + b"\x00")),
        ("截断", good_card[:-2]),
        ("尾随", recrc(good_card[:-4] + b"\x00")),
        ("非法记录-标签3", recrc(b"PC02" + (1).to_bytes(2, "little") + b"\x03")),
        ("非法记录-引用自身", pcsample.write_card([("lit", 1), ("cat", 1, 0)])),
        ("非法记录-重复数零", pcsample.write_card([("lit", 1), ("rep", 0, 0, 0, 0)])),
        ("非法记录-超2^40点", pcsample.write_card(
            [("lit", 1), ("rep", 0, 0xFFFFFFFF, 0, 0), ("rep", 1, 0xFFFFFFFF, 0, 0)])),
        ("非零补位", recrc(bytes(padc))),
        ("坏CRC", good_card[:-1] + bytes([good_card[-1] ^ 0xFF])),
    ]
    for name, blob in card_cases:
        check(phasecard.open([blob]) is None, "卡拒绝-%s" % name)

    # lane 参数非法
    try:
        phasecard.issue([vol], 2, [].append)
        check(False, "lane 非 0/1 抛 ValueError")
    except ValueError:
        check(True, "lane 非 0/1 抛 ValueError")


def check_card_semantics():
    section("卡语义：首移/步移、嵌套、回绕")
    c = phasecard.open([pcsample.write_card([("lit", 5), ("rep", 0, 3, 1, 2)])])
    check(c is not None and [c.at(i) for i in range(3)] == [6, 8, 10],
          "首移1步移2重复3遍 -> 6,8,10")
    c = phasecard.open([pcsample.write_card(
        [("lit", 5), ("rep", 0, 3, 1, 2), ("cat", 1, 0), ("rep", 2, 2, 10, 100)])])
    check(c is not None
          and [c.at(i) for i in range(8)] == [16, 18, 20, 15, 116, 118, 120, 115],
          "嵌套拼接+移位重复")
    c = phasecard.open([pcsample.write_card([("lit", 32767), ("rep", 0, 2, 1, 0)])])
    check(c is not None and [c.at(0), c.at(1)] == [-32768, -32768],
          "32767+1 按 i16 回绕为 -32768")
    c = phasecard.open([pcsample.write_card([("lit", -1), ("rep", 0, 2, 0, -1)])])
    check(c is not None and [c.at(0), c.at(1)] == [-1, -2], "负步移")


def check_random_roundtrip():
    section("随机原卷双路往返")
    rng = random.Random(20261209)
    cases = 0
    ok = True
    for _ in range(150):
        recs = [("lit", rng.randint(-32768, 32767))]
        model = [[recs[0][1]]]
        while len(recs) < rng.randint(2, 40):
            op = rng.choice(("lit", "cat", "rep"))
            if op == "lit":
                v = rng.randint(-32768, 32767)
                recs.append(("lit", v))
                model.append([v])
            elif op == "cat":
                a, b = rng.randrange(len(recs)), rng.randrange(len(recs))
                if len(model[a]) + len(model[b]) > 2000:
                    continue
                recs.append(("cat", a, b))
                model.append(model[a] + model[b])
            else:
                a = rng.randrange(len(recs))
                n = rng.randint(1, 6)
                if len(model[a]) * n > 2000:
                    continue
                recs.append(("rep", a, n))
                model.append(model[a] * n)
        vol = pcsample.write_volume(recs)
        for lane in (0, 1):
            want = pcsample.lane_of(model[-1], lane)
            out = []
            n = phasecard.issue([vol], lane, out.append)
            if not want:
                ok = ok and n is None and not out
                continue
            card = phasecard.open(out)
            got = card is not None and [card.at(i) for i in range(len(want))]
            ok = ok and n == len(want) and got == want
        cases += 1
    check(ok, "%d 个随机原卷双路裁发-冷读全对" % cases)


def main(argv):
    check_example()
    check_big()
    check_memory()
    check_rejections()
    check_card_semantics()
    check_random_roundtrip()
    print()
    if FAILURES:
        print("verify：%d 项检查失败" % len(FAILURES))
        return 1
    print("verify：全部检查通过")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
