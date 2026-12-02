#!/usr/bin/env python3
"""发车核验场景验收脚本：按任务演练顺序跑通“四箱复验进原车窗口 → 第二辆车
申请装货 → 核对两车箱号与各自运单”，并校验全部关键不变量。

用法（在 backend/ 目录）：
    .venv/bin/python departure_check.py                # 临时库，跑完即弃
    DEPARTURE_DB=runtime/departure.sqlite3 .venv/bin/python departure_check.py
"""
from __future__ import annotations

import os
import sys
import tempfile
import threading
from pathlib import Path

# 允许直接以脚本方式运行时找到 app 包
sys.path.insert(0, str(Path(__file__).resolve().parent))

from app.services.departure_verify import DepartureVerifyError, departure_service as svc  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


def boxes(a: int, b: int) -> list[str]:
    return [f"BX-{i:04d}" for i in range(a, b + 1)]


def main() -> int:
    own_db = False
    if not os.environ.get("DEPARTURE_DB"):
        tmp = tempfile.TemporaryDirectory(prefix="departure-check-")
        os.environ["DEPARTURE_DB"] = str(Path(tmp.name) / "departure.sqlite3")
        own_db = True

    print("=" * 72)
    print("发车核验 · 出场核验单场景验收")
    print("=" * 72)
    seed = svc.reset_demo()
    print("播种：", seed["message"])

    t1 = "TRIP-20261202-YC01"
    v1 = "沪D88001"
    t2 = "TRIP-20261202-T2"
    v2 = "苏E66002"

    # ── 1. 初始发车核验视图 ──────────────────────────────────────
    view = svc.verification_view()
    order1 = next(o for o in view["orders"] if o["trip_no"] == t1)
    print("\n── 出场核验单（原车）──────────────────────────────")
    print(f"单号 {order1['order_no']}  车辆 {order1['vehicle_no']}  "
          f"承运商 {order1['carrier']}  货台 {order1['dock']}  状态 {order1['status']}")
    for b in order1["batches"]:
        print(f"  批次 {b['batch_no']} {b['batch_name']}：{b['box_count']} 箱｜{b['audit_conclusion']}")
    print(f"  本次实际可装（包装通过）：{order1['counts']['loadable']} 箱 "
          f"{order1['loadable_boxes'][0]}~{order1['loadable_boxes'][-1]}")
    print(f"  待复验余量：{order1['counts']['pending_recheck']} 箱 {order1['pending_recheck_boxes']}")
    print(f"  全局尚未占用余货：{view['remaining']['count']} 箱")

    check("原车第一批36箱包装合格可派车", order1["loadable_boxes"] == boxes(1, 36))
    check("原车第二批4箱重包待复验", order1["pending_recheck_boxes"] == boxes(37, 40))
    check("余货批次20箱+原车36箱共56箱当前可申请", view["remaining"]["count"] == 56)

    # ── 2. 并发提交同一装货确认 + 司机断线重投 ───────────────────
    print("\n── 调度并发提交装货确认（8 线程同一确认编号）──────────────")
    errors: list[Exception] = []
    barrier = threading.Barrier(8)

    def concurrent_confirm():
        try:
            barrier.wait()
            svc.submit_loading_confirmation(
                confirm_ref="CFM-T1-36", box_numbers=boxes(1, 36), trip_no=t1,
                submitter="调度并发")
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=concurrent_confirm) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    check("并发提交全部成功且无异常", not errors, str(errors[:1]))
    check("并发后仅生成1份确认记录", len(svc.list_confirmations(t1)) == 1)
    check("36箱占用量唯一", len(svc.trip_boxes(t1)) == 36)

    replay = svc.submit_loading_confirmation(
        confirm_ref="CFM-T1-36", box_numbers=boxes(1, 36), trip_no=t1,
        submitter="司机·王建国（断线重投）")
    check("司机断线重投命中原确认", replay["idempotent"] is True)
    check("重投后原车次占用量仍为36", replay["trip_occupied_count"] == 36)

    # ── 3. 破箱原因凭原编号查询 ──────────────────────────────────
    reason = svc.box_reason_history("BX-0037")
    print(f"\n破箱原编号 BX-0037 原因：{reason['latest_failure_reason']}")
    check("破箱原因可凭原编号查询", "划破" in (reason["latest_failure_reason"] or ""))

    # ── 4. 四箱复验通过，送入原车装货确认窗口 ────────────────────
    print("\n── 四箱复验结论送进原车装货确认窗口 ─────────────────────")
    pass_ids: dict[str, int] = {}
    for box in boxes(37, 40):
        res = svc.record_inspection(
            box_no=box, conclusion="通过", kind="复验",
            packaging="重包完好", inspector="复验员·周质检")
        pass_ids[box] = res["inspection"]["id"]
        print(f"  {box} 复验通过（关联包装通过结果 #{pass_ids[box]}）")
    after_recheck = svc.verification_view(trip_no=t1)
    order1b = next(o for o in after_recheck["orders"] if o["trip_no"] == t1)
    check("复验后原车待复验余量清零", order1b["pending_recheck_boxes"] == [])

    added = svc.submit_loading_confirmation(
        confirm_ref="CFM-T1-RECHECK4", box_numbers=boxes(37, 40), trip_no=t1,
        submitter="司机·王建国")
    check("四箱追加确认后原车累计占用40箱", added["trip_occupied_count"] == 40)
    t1_occ = {o["box_no"]: o for o in svc.trip_boxes(t1)}
    check("四箱各自关联本次复验通过结果",
          all(t1_occ[b]["pass_inspection_id"] == pass_ids[b]
              and t1_occ[b]["pass_result"]["kind"] == "复验" for b in boxes(37, 40)))

    # 跨车抢箱必须失败且原子回滚
    svc.open_trip(vehicle_no=v2, trip_no=t2, carrier="顺达物流",
                  driver="李师傅", dock="4号货台")
    try:
        svc.submit_loading_confirmation(
            confirm_ref="CFM-T2-TRY", box_numbers=["BX-0001", "BX-0041"], trip_no=t2)
        check("已占箱号不能分给第二辆车", False, "未触发冲突")
    except DepartureVerifyError as exc:
        check("已占箱号不能分给第二辆车", exc.code == "BOX_OCCUPIED",
              f"{exc.code}: {[c['box_no'] for c in exc.details.get('conflicts', [])]}")
    check("冲突请求原子回滚，T2 零占用", svc.trip_boxes(t2) == [])

    # ── 5. 调度依据核验单下发原车 + 电子运单登记 ──────────────────
    print("\n── 调度依据出场核验单下发原车并登记运单 ─────────────────")
    d1 = svc.dispatch_vehicle(trip_no=t1, waybill_no="WB-原车-40")
    wb1 = d1["waybill"]
    print(f"  调度单 {d1['dispatch']['dispatch_no']} / 核验单 {d1['dispatch']['order_no']}"
          f" → {v1}，状态 {d1['dispatch']['status']}")
    print(f"  电子运单 {wb1['waybill_no']}：实装 {wb1['box_count']} 箱 "
          f"({wb1['box_numbers'][0]}~{wb1['box_numbers'][-1]})")
    print(f"  下发后返回下一辆车余货：{d1['remaining']['count']} 箱 "
          f"{d1['remaining']['box_numbers'][:2]}…{d1['remaining']['box_numbers'][-2:]}")
    check("原车运单冻结40箱名单", wb1["box_numbers"] == boxes(1, 40))
    check("调度返回余货为 C 批次20箱", d1["remaining"]["box_numbers"] == boxes(41, 60))

    # ── 6. 第二辆车申请装货 ───────────────────────────────────────
    print("\n── 第二辆车申请装货（领取尚未占用余货）──────────────────")
    apply2 = svc.submit_loading_confirmation(
        confirm_ref="CFM-T2-C20", box_numbers=boxes(41, 60), trip_no=t2,
        submitter="司机·李师傅")
    check("第二辆车确认20箱", apply2["trip_occupied_count"] == 20)
    d2 = svc.dispatch_vehicle(trip_no=t2, waybill_no="WB-二车-20")
    wb2 = d2["waybill"]
    print(f"  调度单 {d2['dispatch']['dispatch_no']} → {v2}")
    print(f"  电子运单 {wb2['waybill_no']}：实装 {wb2['box_count']} 箱 "
          f"({wb2['box_numbers'][0]}~{wb2['box_numbers'][-1]})")
    check("第二辆车运单冻结20箱名单", wb2["box_numbers"] == boxes(41, 60))
    check("第二辆车后余货清零", d2["remaining"]["count"] == 0)

    # ── 7. 核对两车各自箱号与分别生成的运单 ──────────────────────
    print("\n── 两车核对 ─────────────────────────────────────────────")
    t1_set, t2_set = set(wb1["box_numbers"]), set(wb2["box_numbers"])
    print(f"  原车 {v1}（{t1}）可办箱号 {len(t1_set)}：{sorted(t1_set)[0]}…{sorted(t1_set)[-1]}，"
          f"运单 {wb1['waybill_no']}")
    print(f"  二车 {v2}（{t2}）可办箱号 {len(t2_set)}：{sorted(t2_set)[0]}…{sorted(t2_set)[-1]}，"
          f"运单 {wb2['waybill_no']}")
    check("两车箱号互不相交", not (t1_set & t2_set))
    check("两车分别生成运单", {w["waybill_no"] for w in svc.list_waybills()}
          >= {"WB-原车-40", "WB-二车-20"})
    check("全部60箱均有唯一占用归属",
          len({o["box_no"] for o in svc.trip_boxes(t1) + svc.trip_boxes(t2)}) == 60)

    # ── 8. 历史快照不可变 + 补录规则 ──────────────────────────────
    before = svc.get_waybill(wb1["waybill_no"])["cargo_snapshot"]
    svc.record_inspection(box_no="BX-0001", conclusion="不通过", kind="复验",
                          reason="运走后抽检新发现（不应改写历史）")
    after = svc.get_waybill(wb1["waybill_no"])["cargo_snapshot"]
    check("之后复验变化不改变原车运单历史快照", before == after)

    # 补录运单：用未被占用的余货箱（本脚本中 60 箱已全部分配，故用新箱号）
    svc.record_inspection(box_no="BX-SUP-01", conclusion="通过",
                           batch_no="PC-SUPPLEMENT", inspector="补录员")
    sup = svc.supplement_waybill(
        vehicle_no="沪G77777", transport_time="2026-12-02 11:30",
        box_numbers=["BX-SUP-01"], waybill_no="WB-补录-01")
    check("补录运单冻结运走时名单与结果",
          sup["waybill"]["record_type"] == "补录"
          and sup["waybill"]["box_numbers"] == ["BX-SUP-01"]
          and sup["waybill"]["cargo_snapshot"][0]["pack_pass_result"]["conclusion"] == "通过")

    # 补录/已登记名单中的箱号同样受全局唯一占用约束
    # （选用 BX-0041：已归第二辆车且当前仍为通过，避开上面故意追加的 BX-0001 失败复验）
    try:
        svc.supplement_waybill(
            vehicle_no="沪H88888", transport_time="2026-12-02 12:00",
            box_numbers=["BX-0041"], waybill_no="WB-补录-冲突")
        check("补录名单也受箱号唯一占用约束", False, "未触发冲突")
    except DepartureVerifyError as exc:
        check("补录名单也受箱号唯一占用约束", exc.code == "BOX_OCCUPIED", exc.code)

    print("\n" + "=" * 72)
    failed = [name for name, ok, _ in CHECKS if not ok]
    print(f"验收结果：{len(CHECKS) - len(failed)}/{len(CHECKS)} 项通过")
    if failed:
        print("失败项：" + "、".join(failed))
        return 1
    print("全部业务规则与演练步骤核对通过。")
    if own_db:
        print("（使用临时数据库，已随进程结束清理）")
    else:
        print(f"（使用数据库 {os.environ['DEPARTURE_DB']}，数据已保留）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
