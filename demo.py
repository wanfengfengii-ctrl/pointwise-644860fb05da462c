#!/usr/bin/env python3
"""demo.py —— 交错录波双路裁发演示：先示受控拒绝，再示合法解码续读。

实报实际处理结果；任何环节与预期不符即以非零退出。
"""

import random
import sys

import phasecard
import pcsample


def main(argv):
    problems = []

    def expect(cond, label):
        print(("  [符合] " if cond else "  [不符!] ") + label)
        if not cond:
            problems.append(label)

    # 一、受控拒绝（拒坏）：畸形原卷一律返 None，出口零追加
    print("一、受控拒绝：畸形原卷一律拒发，出口零追加")
    good = pcsample.example_volume()
    bads = (
        ("坏魔数", bytes([good[0] ^ 1]) + good[1:]),
        ("截断", good[:9]),
        ("坏CRC", good[:-1] + bytes([good[-1] ^ 0xFF])),
    )
    outlet = []
    for name, blob in bads:
        r = phasecard.issue([blob], 0, outlet.append)
        expect(r is None and not outlet, "拒发（%s）：返 None，出口追加 0 片" % name)

    # 二、同一出口续发（续读）：合法原卷照常裁发，输出实际处理结果
    print("二、同出口续发：合法原卷在同一出口继续裁发并冷读")
    n0 = phasecard.issue([good], 0, outlet.append)
    mark = len(outlet)
    n1 = phasecard.issue([good], 1, outlet.append)
    card0 = phasecard.open(outlet[:mark])
    card1 = phasecard.open(outlet[mark:])
    got0 = [card0.at(i) for i in range(n0)]
    got1 = [card1.at(i) for i in range(n1)]
    print("  例题：增量 1,2,3 重复两遍")
    print("  0 路实读：%s（期望 [1, 6, 9]）" % (got0,))
    print("  1 路实读：%s（期望 [3, 7, 12]）" % (got1,))
    expect(n0 == 3 and got0 == [1, 6, 9], "0 路 = 1,6,9")
    expect(n1 == 3 and got1 == [3, 7, 12], "1 路 = 3,7,12")

    # 三、已开卡照查：越界抛 ValueError；后续拒绝不影响已开卡
    print("三、已开卡照查：越界抛 ValueError，后续拒绝不影响已开卡")
    phasecard.issue([bads[2][1]], 0, [].append)  # 又一次拒发
    try:
        card0.at(3)
        expect(False, "at(3) 越界抛 ValueError")
    except ValueError:
        expect(True, "at(3) 越界抛 ValueError")
    expect(card0.at(0) == 1 and card0.at(2) == 9, "已开卡读值不变")

    # 四、大卷分发：Random(9173) 1023 点增量重复 2^27 遍，双路裁发及冷读
    print("四、大卷分发：Random(9173) 1023 点增量重复 2^27 遍")
    deltas = pcsample.big_deltas()
    vol = pcsample.big_volume()
    model = pcsample.BigModel(deltas, 1 << 27)
    out0, out1 = [], []
    m0 = phasecard.issue([vol], 0, out0.append)
    m1 = phasecard.issue([vol], 1, out1.append)
    size0 = sum(len(p) for p in out0)
    size1 = sum(len(p) for p in out1)
    print("  0 路 %d 点，卡 %d 字节；1 路 %d 点，卡 %d 字节" % (m0, size0, m1, size1))
    expect(m0 == m1 == 1023 * (1 << 26), "双路各 1023*2^26 = %d 点" % (1023 * (1 << 26)))
    expect(size0 <= 65536 and size1 <= 65536, "每卡 <= 64KiB")
    big0 = phasecard.open(out0)
    big1 = phasecard.open(out1)
    rng = random.Random(20261209)
    picks = [0, 1, 2, m0 - 1] + [rng.randrange(m0) for _ in range(8)]
    sample = [(k, big0.at(k), model.at(0, k)) for k in picks[:4]]
    print("  0 路抽点（点号, 实读, 期望）：%s" % (sample,))
    ok = all(big0.at(k) == model.at(0, k) and big1.at(k) == model.at(1, k)
             for k in picks)
    expect(ok, "双路抽点与参照一致")

    print()
    if problems:
        print("demo：%d 项与预期不符" % len(problems))
        return 1
    print("demo：演示完成，结果如上")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
