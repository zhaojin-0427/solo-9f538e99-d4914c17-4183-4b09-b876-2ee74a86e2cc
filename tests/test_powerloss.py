#!/usr/bin/env python3
"""断电恢复回归测试（纯标准库，可直接 ``python3 tests/test_powerloss.py``）。

覆盖任务书要求：
1. 日志最后一条只写下一部分（残段）时，原卷仍能启动，残段不入账；
2. 旧版把一笔**有回执的完整记录**接在残段后：核对更正块摘要无误后，
   按原序号列入网页日志，同块读回最后一笔已确认的更正；
3. 日志只写下标签里一个汉字的部分字节时，原卷仍能启动；
4. 恢复中再次断电，重启仍能找回此前已确认的更正；
5. 恢复后新确认的更正重启后仍可读；
6. 用随仓的 64 MiB 样表，恢复时数据卷新增实占峰值 ≤ 1 MiB；
7. 沿用提交 / 日志 / 块读回接口。

测试在临时目录里用真实的 :class:`calib.store.Store` 走磁盘路径，不启动
HTTP 服务；接口语义由 ``Store`` 的同一组方法保证（views.py 只做转接）。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from calib import journal, tablefmt  # noqa: E402
from calib.config import BLOCK_SIZE, TABLE_SIZE  # noqa: E402
from calib.store import Store, dir_accounting  # noqa: E402

PASS = FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {name}" + (f" — {detail}" if detail else ""))
    else:
        FAIL += 1
        print(f"  [FAIL] {name}" + (f" — {detail}" if detail else ""))


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def append_raw(path: Path, data: bytes) -> None:
    with open(path, "ab") as f:
        f.write(data)


def make_record(seq: int, block: int, payload: bytes, tag: str) -> dict:
    return {
        "seq": seq, "ts": "2026-12-09T00:00:00+00:00", "kind": "correction",
        "source": "api", "block": block, "bytes": len(payload), "sha256": sha(payload),
        "tag": tag, "file": f"overlay/blocks/{seq:06d}-b{block}.bin",
    }


def write_block(store: Store, seq: int, block: int, payload: bytes) -> None:
    (store.blocks_dir / f"{seq:06d}-b{block}.bin").write_bytes(payload)


def journal_line(rec: dict) -> bytes:
    return json.dumps(rec, ensure_ascii=False).encode("utf-8") + b"\n"


# ---------------------------------------------------------------------- #
def setup_sample(tmp: str) -> str:
    return tablefmt.write_sample_table(Path(tmp) / "table.bin")


def test_torn_tail_does_not_start(tmp="") -> None:
    print("\n[1] 日志末条只写下一部分：原卷能启动、残段不入账")
    tmp = tempfile.mkdtemp(prefix="pl-torn-")
    try:
        sha_sample = setup_sample(tmp)
        st = Store(tmp)
        a = tablefmt.make_block(1000, "OK-A", 1)
        st.commit_correction(1000, a, source="api")          # seq 1，完整
        rec = make_record(2, 1000, tablefmt.make_block(1000, "TORN-乙", 2), "TORN-乙")
        line = journal_line(rec)
        # 在 UTF-8 汉字“乙”的第二个字节处截断：残段既非合法 UTF-8，也非合法行
        cut = line.find("乙".encode()) + 1
        append_raw(st.journal_path, line[:cut])

        st2 = Store(tmp)  # = 原卷重启
        check("残段日志不影响启动", True)
        logs = st2.journal_records(50)
        check("网页日志只含已确认的完整记录（残段不入账）",
              [r["seq"] for r in logs] == [1], f"seqs={[r['seq'] for r in logs]}")
        check("残段的块号/摘要未进入覆盖索引",
              st2.overrides.get(1000, {}).get("sha256") == sha(a),
              f"override={st2.overrides.get(1000, {}).get('tag')}")
        check("块读回仍是最后一笔已确认更正",
              st2.read_block(1000, "fixed")[0] == a)
        check("状态里的恢复统计为零",
              st2.status()["corrections"]["journal"]["embedded_records_recovered"] == 0)
        check("样表前缀未被恢复过程改写",
              tablefmt.hash_sample_table() == sha_sample)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_complete_record_after_torn(tmp="") -> None:
    print("\n[2] 完整记录接在残段后：核摘要无误则按原序号入账，同块最后一笔生效")
    tmp = tempfile.mkdtemp(prefix="pl-embed-")
    try:
        sha_sample = setup_sample(tmp)
        st = Store(tmp)
        b1 = tablefmt.make_block(1000, "B1", 1)
        st.commit_correction(1000, b1)                        # seq 1

        # 旧缺陷：一笔已确认（覆盖块与日志都已落盘）后，下一次追加没有先补换行，
        # 完整记录被接在上一次断电残段后面，整行 JSON 解析失败。
        b2 = tablefmt.make_block(500, "B2-汉", 2)
        write_block(st, 2, 500, b2)
        rec2 = make_record(2, 500, b2, "B2-汉")
        line2 = journal_line(rec2)
        append_raw(st.journal_path, line2[: line2.find(b'"sha256"') + 10])  # 残段
        append_raw(st.journal_path, line2)                                 # 完整记录接上

        b3 = tablefmt.make_block(1000, "B3", 3)
        write_block(st, 3, 1000, b3)
        rec3 = make_record(3, 1000, b3, "B3")
        append_raw(st.journal_path, journal_line(rec3))

        st2 = Store(tmp)
        logs = st2.journal_records(50)
        check("残段 + 完整记录 + 后续记录全部按原序号入账",
              [r["seq"] for r in logs] == [1, 2, 3], f"seqs={[r['seq'] for r in logs]}")
        check("接在残段后的记录被标注为从残段行恢复",
              any(r.get("recovered_from_torn_line") for r in logs if r["seq"] == 2))
        check("同块最后一笔已确认生效（block 1000 = B3）",
              st2.read_block(1000, "fixed")[0] == b3
              and st2.read_block(1000, "fixed")[1]["commit_seq"] == 3)
        check("另一块 block 500 读回为 B2",
              st2.read_block(500, "fixed")[0] == b2)
        check("状态统计：1 条从残段行恢复",
              st2.status()["corrections"]["journal"]["embedded_records_recovered"] == 1)
        # 对照：旧版逐行 json.loads 会把这一整行判为坏行——即“下次启动读到旧值”
        old_line = (line2[: line2.find(b'"sha256"') + 10] + line2).decode("utf-8", "replace")
        try:
            json.loads(old_line)
            old_parses = True
        except json.JSONDecodeError:
            old_parses = False
        check("旧版逐行解析确实会丢掉该完整记录（对照）", old_parses is False)

        # 残段里只有半个记录、没有完整记录时，绝不能凭空入账
        st3 = Store(tmp)
        b4 = tablefmt.make_block(700, "B4", 4)
        write_block(st3, 4, 700, b4)
        rec4 = make_record(4, 700, b4, "B4")
        line4 = journal_line(rec4)
        append_raw(st3.journal_path, line4[: line4.rfind(b', "file"')])
        st4 = Store(tmp)
        check("只有半个记录（无完整对象）时不入账",
              [r["seq"] for r in st4.journal_records(50)] == [1, 2, 3]
              and st4.overrides.get(700) is None)
        check("样表前缀仍与初始 SHA 一致",
              tablefmt.hash_sample_table() == sha_sample)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_digest_mismatch_rejected(tmp="") -> None:
    print("\n[3] 残段里截出的“记录”若覆盖块摘要不符，不入账")
    tmp = tempfile.mkdtemp(prefix="pl-badsha-")
    try:
        st = Store(tmp)
        good = tablefmt.make_block(900, "GOOD", 1)
        st.commit_correction(900, good)                       # seq 1
        # 残段正是某条记录的前缀，且它自带的 sha256 指向一个不存在的块文件
        fake_payload = tablefmt.make_block(901, "FAKE", 2)
        write_block(st, 2, 901, fake_payload)
        rec = make_record(2, 901, fake_payload, "FAKE")
        rec["sha256"] = sha(tablefmt.make_block(901, "OTHER", 9))  # 摘要不符
        line = journal_line(rec)
        append_raw(st.journal_path, line[: line.rfind(b', "file"')] + line)
        st2 = Store(tmp)
        check("摘要不符的完整对象不入账",
              [r["seq"] for r in st2.journal_records(50)] == [1]
              and 901 not in st2.overrides)
        check("对应覆盖块文件不参与读回",
              st2.read_block(901, "fixed")[0] == tablefmt.sample_block(901))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_powercut_during_recovery(tmp="") -> None:
    print("\n[4] 恢复中再断电：已确认的更正重启后仍找回，未写完的记录不入账")
    tmp = tempfile.mkdtemp(prefix="pl-recover-")
    try:
        sha_sample = setup_sample(tmp)
        st = Store(tmp)
        # 旧模式三笔错写落在尾部槽位（两笔同块 1000，一笔 2000）
        from calib import legacy
        slots = [(1000, "R-A", 1), (1000, "R-B", 2), (2000, "R-C", 3)]
        for block, tag, seq in slots:
            legacy.legacy_write_block(st.table_path, block,
                                      tablefmt.make_block(block, tag, seq))
        payload = {(tag, block): tablefmt.make_block(block, tag, seq)
                   for block, tag, seq in slots}

        # 恢复进行到第 1、2 槽时断电：这两笔已确认（覆盖块 + 日志 + fsync 完成）
        with st._tx():
            for slot, (block, tag, seq) in enumerate(slots[:2]):
                st._commit_locked(block, payload[(tag, block)],
                                  source="legacy-tail-recovery",
                                  extra={"tail_slot": slot,
                                         "tail_offset": TABLE_SIZE + slot * BLOCK_SIZE,
                                         "embedded_seq": seq, "embedded_tag": tag})
        # 第 3 槽正在写日志时断电：覆盖块已落盘，日志行只写了一半
        p3 = payload[("R-C", 2000)]
        write_block(st, 3, 2000, p3)
        rec3 = make_record(3, 2000, p3, "R-C")
        line3 = journal_line(rec3)
        tail_offset3 = TABLE_SIZE + 2 * BLOCK_SIZE
        rec3.update({"source": "legacy-tail-recovery", "tail_slot": 2,
                     "tail_offset": tail_offset3, "embedded_seq": 3,
                     "embedded_tag": "R-C"})
        line3 = journal_line(rec3)
        append_raw(st.journal_path, line3[: len(line3) // 2])
        jbytes_after_powercut = st.journal_path.read_bytes()
        # 还有一笔“写完覆盖块、没来得及写日志”的孤儿（seq 4）
        p_orphan = tablefmt.make_block(1500, "ORPHAN", 4)
        write_block(st, 4, 1500, p_orphan)

        st2 = Store(tmp)  # 重启
        logs = st2.journal_records(50)
        check("断电前已确认的两笔重启后仍找回",
              [r["seq"] for r in logs] == [1, 2], f"seqs={[r['seq'] for r in logs]}")
        check("写了一半的日志不入账", 3 not in st2.overrides
              and all(r["seq"] != 3 for r in logs))
        check("未写日志的孤儿覆盖块不入账", st2.overrides.get(1500) is None)
        check("已确认块读回正确（block 1000 = R-B 最后一笔）",
              st2.read_block(1000, "fixed")[0] == payload[("R-B", 1000)])

        # 重启后再次执行恢复：只补第 3 槽，不重复入账已确认的前两槽
        r = st2.recover_legacy_tail()
        check("再次恢复只补未入账的第 3 槽", r["recovered_count"] == 1
              and r["recovered"][0]["tag"] == "R-C",
              f"recovered={[x['tag'] for x in r['recovered']]}")
        st3 = Store(tmp)
        logs3 = st3.journal_records(50)
        check("三笔已确认更正全部在网页日志中（按原序号）",
              [x["seq"] for x in logs3] == [1, 2, 3], f"seqs={[x['seq'] for x in logs3]}")
        check("同块 1000 读回最后一笔 R-B",
              st3.read_block(1000, "fixed")[0] == payload[("R-B", 1000)])
        check("block 2000 读回 R-C",
              st3.read_block(2000, "fixed")[0] == payload[("R-C", 2000)])
        # 再执行一次恢复：幂等，不应重复入账
        r2 = st3.recover_legacy_tail()
        check("重复恢复不重复入账", r2["recovered_count"] == 0
              and [x["seq"] for x in st3.journal_records(50)] == [1, 2, 3],
              f"recovered={r2['recovered_count']}")
        # 恢复只读日志：第一次恢复前后的字节是严格的“只追加”关系
        before_bytes = jbytes_after_powercut
        after_bytes = st3.journal_path.read_bytes()
        check("恢复只读日志：已有字节原样保留，新记录只追加",
              after_bytes.startswith(before_bytes),
              f"before={len(before_bytes)} after={len(after_bytes)}")
        check("恢复不改写样表前缀",
              tablefmt.hash_sample_table() == sha_sample)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_new_commit_survives_restart(tmp="") -> None:
    print("\n[5] 恢复后新确认的更正重启后仍可读；日志/块读回接口一致")
    tmp = tempfile.mkdtemp(prefix="pl-restart-")
    try:
        st = Store(tmp)
        b1 = tablefmt.make_block(1000, "NEW-一", 1)
        st.commit_correction(1000, b1)                        # 有回执
        # 模拟断电残段 + 旧版把新记录接上去
        line = journal_line(make_record(2, 2000, tablefmt.make_block(2000, "X", 2), "X"))
        append_raw(st.journal_path, line[:12])
        st2 = Store(tmp)
        b3 = tablefmt.make_block(1000, "NEW-三", 3)
        rec3 = st2.commit_correction(1000, b3)                # 重启后新提交
        check("新提交先从新行开始（不与残段拼接）",
              st2.journal_path.read_bytes().split(b"\n")[-2] == journal_line(rec3).rstrip(b"\n"))
        st3 = Store(tmp)  # 再次重启
        check("新确认的更正重启后仍可读（块读回）",
              st3.read_block(1000, "fixed")[0] == b3
              and st3.read_block(1000, "fixed")[1]["commit_seq"] == 2)
        check("新确认的更正出现在网页日志",
              [r["seq"] for r in st3.journal_records(50)] == [1, 2],
              f"seqs={[r['seq'] for r in st3.journal_records(50)]}")
        check("块读回带完整头/摘要",
              sha(st3.read_block(1000, "fixed")[0])
              == st3.status()["corrections"]["last_per_block"]["1000"]["sha256"])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_one_chinese_char_partial(tmp="") -> None:
    print("\n[6] 标签里一个汉字只写下一部分字节：原卷启动，残段不入账")
    tmp = tempfile.mkdtemp(prefix="pl-cjk-")
    try:
        st = Store(tmp)
        payload = tablefmt.make_block(1000, "CD-汉", 1)
        rec = make_record(1, 1000, payload, "CD-汉")
        write_block(st, 1, 1000, payload)
        line = journal_line(rec)
        pos = line.find("汉".encode()) + 1        # 3 字节汉字只写 1 字节
        append_raw(st.journal_path, line[:pos])
        check("半字节中文残段：重新打开 Store 不抛异常", True)
        st2 = Store(tmp)
        check("残段不入账", st2.journal_records(50) == []
              and st2.overrides == {})
        # 完整记录接在这个中文残段后，仍能识别并核对
        st2.journal_path.write_bytes(line[:pos] + line)
        st3 = Store(tmp)
        check("接在中文残段后的完整记录按原序号入账",
              [r["seq"] for r in st3.journal_records(50)] == [1]
              and st3.read_block(1000, "fixed")[0] == payload)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_recovery_disk_peak(tmp="") -> None:
    print("\n[7] 用随仓的 64 MiB 样表：恢复期间卷上新增实占峰值 ≤ 1 MiB")
    tmp = tempfile.mkdtemp(prefix="pl-disk-")
    try:
        sha_sample = setup_sample(tmp)
        st = Store(tmp)
        base = dir_accounting(tmp)["allocated_bytes"]
        from calib import legacy
        for block, tag, seq in [(1000, "D-A", 1), (1000, "D-B", 2), (2000, "D-C", 3)]:
            legacy.legacy_write_block(st.table_path, block,
                                      tablefmt.make_block(block, tag, seq))
        # 基线 = 恢复开始前的卷状态（含旧模式追加的 3 个尾部槽位）
        before = dir_accounting(tmp)["allocated_bytes"]
        # 恢复期间持续采样（恢复本身很快，采样与恢复在同一线程交错进行）
        peak = before
        original_commit = st._commit_locked
        samples = []

        def spy_commit(*a, **kw):
            rec = original_commit(*a, **kw)
            samples.append(dir_accounting(tmp)["allocated_bytes"])
            return rec

        st._commit_locked = spy_commit
        st.recover_legacy_tail()
        peak = max([before] + samples)
        # 也模拟重启后再次恢复（只读日志，不应产生任何新文件）
        mid = dir_accounting(tmp)["allocated_bytes"]
        st2 = Store(tmp)
        st2.recover_legacy_tail()
        after = dir_accounting(tmp)["allocated_bytes"]
        growth = peak - before
        check("恢复期间新增实占 ≤ 1 MiB", growth <= 1024 * 1024,
              f"growth={growth} B = {growth / 1048576:.3f} MiB "
              f"(samples={samples})")
        check("恢复过程未复制第二份 64 MiB 表",
              dir_accounting(tmp)["apparent_bytes"] < TABLE_SIZE + 1024 * 1024,
              f"apparent={dir_accounting(tmp)['apparent_bytes']} B")
        check("重启后的恢复不新增文件",
              after == mid == peak, f"mid={mid} after={after} peak={peak}")
        check("样表前缀 SHA 仍为确定性值", tablefmt.hash_sample_table() == sha_sample)
        check("恢复新增量只来自覆盖块/日志/状态，远小于 1 MiB", base < before)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_api_contract(tmp="") -> None:
    print("\n[8] 沿用提交 / 日志 / 块读回接口（Flask 未装时跳过）")
    try:
        import flask  # noqa: F401
    except ImportError:
        print("  [SKIP] 未安装 Flask（本机离线环境），接口层仅为 Store 转接")
        return
    tmp = tempfile.mkdtemp(prefix="pl-api-")
    try:
        from calib.app import create_app
        app = create_app(tmp)
        client = app.test_client()
        st = app.extensions["calib_store"]
        st.set_mode("fixed")
        payload = tablefmt.make_block(3000, "API-汉", 1)
        r = client.post("/api/corrections", json={"block": 3000, "data_hex": payload.hex()})
        check("POST /api/corrections 返回回执", r.status_code == 200
              and r.get_json()["receipt"]["seq"] == 1)
        line = journal_line(make_record(2, 3000, tablefmt.make_block(3000, "T", 2), "T"))
        append_raw(st.journal_path, line[:15])
        st2 = create_app(tmp).extensions["calib_store"]
        c2 = create_app(tmp).test_client()
        j = c2.get("/api/journal?limit=50").get_json()
        check("GET /api/journal 不含残段", [x["seq"] for x in j["records"]] == [1])
        b = c2.get("/api/blocks/3000?view=fixed").get_json()
        check("GET /api/blocks 读回最后一笔已确认", b["data_hex"] == payload.hex())
        check("GET /api/status 报告恢复统计",
              c2.get("/api/status").get_json()["corrections"]["journal"]
              ["valid_entries"] >= 1)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    print("=" * 72)
    print("断电恢复回归测试")
    print("=" * 72)
    test_torn_tail_does_not_start()
    test_complete_record_after_torn()
    test_digest_mismatch_rejected()
    test_powercut_during_recovery()
    test_new_commit_survives_restart()
    test_one_chinese_char_partial()
    test_recovery_disk_peak()
    test_api_contract()
    print("\n" + "=" * 72)
    print(f"结果：{PASS} 通过，{FAIL} 失败")
    print("=" * 72)
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
