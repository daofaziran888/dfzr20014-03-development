"""发车核验 / 出场核验单 / 装货确认 / 复验 / 运单快照的确定性验收测试。

覆盖任务陈述的全部业务规则与最终演练脚本：
  36 箱合格 + 4 箱重包待复验 → 并发装货确认与断线重投幂等 → 四箱复验送入
  原车确认窗口 → 第二辆车申请余货 → 核对两车箱号与各自运单 → 历史快照不可变。
"""
from __future__ import annotations

import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException
from starlette.requests import Request

from app.services.departure_verify import (
    DepartureVerifyError,
    STATE_LOADABLE,
    STATE_PENDING_RECHECK,
    departure_service,
)


class DepartureScenarioTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / "departure.sqlite3")
        self.env_patch = patch.dict(os.environ, {"DEPARTURE_DB": self.db_path})
        self.env_patch.start()
        self.svc = departure_service
        summary = self.svc.seed_demo_scenario()
        self.assertTrue(summary["seeded"])
        self.t1 = "TRIP-20261202-YC01"
        self.vehicle1 = "沪D88001"

    def tearDown(self):
        self.env_patch.stop()
        self.tmp.cleanup()

    def boxes(self, start: int, end: int) -> list[str]:
        return [f"BX-{i:04d}" for i in range(start, end + 1)]

    def order_t1(self, view: dict | None = None) -> dict:
        view = view or self.svc.verification_view()
        return next(o for o in view["orders"] if o["trip_no"] == self.t1)

    # ── 1. 发车核验视图：36 可装 + 4 待复验 + 20 余货 ──────────────

    def test_01_verification_view_lists_batches_conclusions_and_remainder(self):
        view = self.svc.verification_view()
        order = self.order_t1(view)
        self.assertEqual(order["order_no"], f"CHK-{self.t1}")
        self.assertEqual(order["vehicle_no"], self.vehicle1)
        self.assertEqual(order["status"], "在台待装")

        counts = order["counts"]
        self.assertEqual(counts["total_boxes"], 40)
        self.assertEqual(counts["loadable"], 36)
        self.assertEqual(counts["pending_recheck"], 4)
        self.assertEqual(order["loadable_boxes"], self.boxes(1, 36))
        self.assertEqual(order["pending_recheck_boxes"], self.boxes(37, 40))

        batches = {b["batch_no"]: b for b in order["batches"]}
        self.assertEqual(len(batches), 2)
        self.assertEqual(batches["PC-20261202-A"]["dispatchable_boxes"], self.boxes(1, 36))
        self.assertIn("全部包装通过", batches["PC-20261202-A"]["audit_conclusion"])
        self.assertEqual(batches["PC-20261202-B"]["pending_recheck_boxes"], self.boxes(37, 40))
        self.assertIn("待复验", batches["PC-20261202-B"]["audit_conclusion"])
        # 每只合格箱都关联了一次包装通过结果
        for bv in batches["PC-20261202-A"]["boxes"]:
            self.assertEqual(bv["state"], STATE_LOADABLE)
            self.assertIsNotNone(bv["pass_inspection_id"])

        # 第二辆车的余货批次：仅含当前核查通过且未占用的 56 箱
        # （4 箱待复验余量挂在原车核验单上，不计入可申请余货）
        self.assertEqual(view["remaining"]["count"], 56)
        self.assertEqual(view["remaining"]["box_numbers"],
                         self.boxes(1, 36) + self.boxes(41, 60))
        self.assertEqual(set(view["remaining"]["by_batch"]["PC-20261202-C"]),
                         set(self.boxes(41, 60)))
        self.assertEqual(set(view["remaining"]["by_batch"]["PC-20261202-A"]),
                         set(self.boxes(1, 36)))

    def test_02_broken_box_reason_queryable_by_original_number(self):
        history = self.svc.box_reason_history("BX-0039")
        self.assertEqual(history["box_no"], "BX-0039")
        self.assertIn("撞击破裂", history["latest_failure_reason"])
        self.assertEqual(len(history["reasons"]), 1)
        self.assertEqual(history["reasons"][0]["kind"], "初检")

        # 复验失败路径：原因必须登记且可凭原编号查到
        with self.assertRaises(DepartureVerifyError) as ctx:
            self.svc.record_inspection(
                box_no="BX-FAIL-01", conclusion="不通过", kind="复验")
        self.assertEqual(ctx.exception.code, "REASON_REQUIRED")

        self.svc.record_inspection(
            box_no="BX-FAIL-01", conclusion="不通过", kind="复验",
            reason="重包后仍有暗裂，复验不合格", inspector="复验员·周质检")
        hist = self.svc.box_reason_history("BX-FAIL-01")
        self.assertEqual(hist["latest_failure_reason"], "重包后仍有暗裂，复验不合格")
        view = self.svc.verification_view()
        # 独立箱件未挂车次，不出现在 T1 单上，但状态可查
        box = self.svc.get_box("BX-FAIL-01")
        self.assertEqual(box["current_state"], "复验不通过")
        with self.assertRaises(DepartureVerifyError) as ctx2:
            self.svc.submit_loading_confirmation(
                confirm_ref="CFM-FAIL", box_numbers=["BX-FAIL-01"], vehicle_no="沪Z00001")
        self.assertEqual(ctx2.exception.code, "BOX_NOT_LOADABLE")

    # ── 2. 并发提交 + 断线重投幂等 ─────────────────────────────────

    def test_03_concurrent_identical_confirmation_occupies_once(self):
        boxes = self.boxes(1, 36)
        errors: list[Exception] = []
        results: list[dict] = []
        barrier = threading.Barrier(8)

        def worker():
            try:
                barrier.wait()
                results.append(self.svc.submit_loading_confirmation(
                    confirm_ref="CFM-T1-36", box_numbers=boxes, trip_no=self.t1,
                    submitter="调度并发"))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        self.assertEqual(len(results), 8)
        # 只有一份确认记录，36 箱只被占用一次
        confirmations = self.svc.list_confirmations(self.t1)
        self.assertEqual(len(confirmations), 1)
        self.assertEqual(confirmations[0]["confirm_ref"], "CFM-T1-36")
        occupied = self.svc.trip_boxes(self.t1)
        self.assertEqual(len(occupied), 36)
        self.assertEqual({o["box_no"] for o in occupied}, set(boxes))
        self.assertTrue(all(o["vehicle_no"] == self.vehicle1 for o in occupied))
        # 每个结果都报告同一累计占用量 36
        self.assertTrue(all(r["trip_occupied_count"] == 36 for r in results))

        # 司机断线重投：完全相同的请求 → 原记录，占用量不变
        replay = self.svc.submit_loading_confirmation(
            confirm_ref="CFM-T1-36", box_numbers=boxes, trip_no=self.t1,
            submitter="司机·王建国")
        self.assertTrue(replay["idempotent"])
        self.assertEqual(replay["confirmation"]["confirm_ref"], "CFM-T1-36")
        self.assertEqual(len(self.svc.trip_boxes(self.t1)), 36)
        self.assertEqual(len(self.svc.list_confirmations(self.t1)), 1)

    def test_04_same_ref_different_list_conflicts(self):
        self.svc.submit_loading_confirmation(
            confirm_ref="CFM-X", box_numbers=self.boxes(1, 36), trip_no=self.t1)
        with self.assertRaises(DepartureVerifyError) as ctx:
            self.svc.submit_loading_confirmation(
                confirm_ref="CFM-X", box_numbers=self.boxes(1, 10), trip_no=self.t1)
        self.assertEqual(ctx.exception.code, "CONFIRM_REF_CONFLICT")
        self.assertEqual(len(self.svc.list_confirmations(self.t1)), 1)

    def test_05_concurrent_cross_vehicle_race_no_double_allocation(self):
        self.svc.open_trip(vehicle_no="苏E66002", trip_no="TRIP-T2",
                            carrier="顺达物流", driver="李师傅", dock="4号货台")
        shared = self.boxes(1, 10)
        outcomes: dict[str, object] = {}
        barrier = threading.Barrier(2)

        def race(trip: str, ref: str, key: str):
            try:
                barrier.wait()
                self.svc.submit_loading_confirmation(
                    confirm_ref=ref, box_numbers=shared, trip_no=trip)
                outcomes[key] = "ok"
            except DepartureVerifyError as exc:
                outcomes[key] = exc.code

        t1 = threading.Thread(target=race, args=(self.t1, "CFM-RACE-T1", "t1"))
        t2 = threading.Thread(target=race, args=("TRIP-T2", "CFM-RACE-T2", "t2"))
        t1.start(); t2.start(); t1.join(); t2.join()

        self.assertEqual(set(outcomes.values()), {"ok", "BOX_OCCUPIED"})
        owner_trip = self.t1 if outcomes["t1"] == "ok" else "TRIP-T2"
        for box in shared:
            box_info = self.svc.get_box(box)
            self.assertIsNotNone(box_info["occupancy"])
            self.assertEqual(box_info["occupancy"]["trip_no"], owner_trip)
        # 败方整车零占用（冲突整体回滚）
        loser_trip = "TRIP-T2" if owner_trip == self.t1 else self.t1
        self.assertEqual(self.svc.trip_boxes(loser_trip), [])

    def test_06_conflicting_request_is_atomic_and_keeps_other_box_free(self):
        self.svc.open_trip(vehicle_no="苏E66002", trip_no="TRIP-T2")
        self.svc.submit_loading_confirmation(
            confirm_ref="CFM-T1-36", box_numbers=self.boxes(1, 36), trip_no=self.t1)
        with self.assertRaises(DepartureVerifyError) as ctx:
            self.svc.submit_loading_confirmation(
                confirm_ref="CFM-T2-MIX",
                box_numbers=["BX-0001", "BX-0002", "BX-0041"], trip_no="TRIP-T2")
        self.assertEqual(ctx.exception.code, "BOX_OCCUPIED")
        conflict_boxes = {c["box_no"] for c in ctx.exception.details["conflicts"]}
        self.assertEqual(conflict_boxes, {"BX-0001", "BX-0002"})
        # BX-0041 未被失败事务连带占用
        self.assertIsNone(self.svc.get_box("BX-0041")["occupancy"])
        self.assertEqual(self.svc.trip_boxes("TRIP-T2"), [])

    # ── 3. 四箱复验送入原车窗口 → 第二辆车申请 → 两车运单 ──────────

    def test_07_full_narrative_two_vehicles_and_separate_waybills(self):
        # 第一步：原车先确认 36 箱（调度并发提交 + 司机重投已在 03 覆盖）
        self.svc.submit_loading_confirmation(
            confirm_ref="CFM-T1-BATCH-A", box_numbers=self.boxes(1, 36),
            trip_no=self.t1, submitter="调度员·小林")
        replay = self.svc.submit_loading_confirmation(
            confirm_ref="CFM-T1-BATCH-A", box_numbers=self.boxes(1, 36), trip_no=self.t1)
        self.assertTrue(replay["idempotent"])
        self.assertEqual(len(self.svc.list_confirmations(self.t1)), 1)

        # 第二步：四箱重包后复验通过，复验结果送进原车仍开着的装货确认窗口
        recheck_ids: dict[str, int] = {}
        for box in self.boxes(37, 40):
            res = self.svc.record_inspection(
                box_no=box, conclusion="通过", kind="复验",
                packaging="重包完好", inspector="复验员·周质检")
            self.assertEqual(res["box_state"], STATE_LOADABLE)
            recheck_ids[box] = res["inspection"]["id"]

        view = self.svc.verification_view(trip_no=self.t1)
        order = self.order_t1(view)
        self.assertEqual(order["pending_recheck_boxes"], [])
        self.assertEqual(set(order["available_boxes"]) & set(self.boxes(37, 40)),
                         set(self.boxes(37, 40)))

        added = self.svc.submit_loading_confirmation(
            confirm_ref="CFM-T1-BATCH-B-RECHECK4", box_numbers=self.boxes(37, 40),
            trip_no=self.t1, submitter="司机·王建国")
        self.assertFalse(added["idempotent"])
        self.assertEqual(added["trip_occupied_count"], 40)

        # 每只准予装车的箱件都关联一次包装通过结果；四箱关联的是复验通过记录
        t1_boxes = {o["box_no"]: o for o in self.svc.trip_boxes(self.t1)}
        for box in self.boxes(37, 40):
            self.assertEqual(t1_boxes[box]["pass_inspection_id"], recheck_ids[box])
            self.assertEqual(t1_boxes[box]["pass_result"]["kind"], "复验")
            self.assertEqual(t1_boxes[box]["pass_result"]["conclusion"], "通过")
        for box in self.boxes(1, 36):
            self.assertEqual(t1_boxes[box]["pass_result"]["kind"], "初检")

        # 第三步：调度依据出场核验单给原车下发车辆并登记电子运单
        d1 = self.svc.dispatch_vehicle(trip_no=self.t1, waybill_no="WB-T1")
        self.assertEqual(d1["dispatch"]["status"], "已下发")
        self.assertEqual(d1["dispatch"]["order_no"], f"CHK-{self.t1}")
        wb1 = d1["waybill"]
        self.assertEqual(wb1["waybill_no"], "WB-T1")
        self.assertEqual(wb1["box_count"], 40)
        self.assertEqual(wb1["box_numbers"], self.boxes(1, 40))
        self.assertEqual(d1["remaining"]["count"], 20)
        self.assertEqual(d1["remaining"]["box_numbers"], self.boxes(41, 60))

        # 第四步：第二辆车申请装货，领取尚未占用的余货批次
        t2 = self.svc.open_trip(
            vehicle_no="苏E66002", trip_no="TRIP-T2", carrier="顺达物流",
            driver="李师傅", dock="4号货台")
        self.assertFalse(t2["reused"])
        apply = self.svc.submit_loading_confirmation(
            confirm_ref="CFM-T2-BATCH-C", box_numbers=self.boxes(41, 60),
            trip_no="TRIP-T2", submitter="司机·李师傅")
        self.assertEqual(apply["trip_occupied_count"], 20)
        d2 = self.svc.dispatch_vehicle(trip_no="TRIP-T2", waybill_no="WB-T2")
        wb2 = d2["waybill"]
        self.assertEqual(wb2["box_count"], 20)
        self.assertEqual(wb2["box_numbers"], self.boxes(41, 60))
        self.assertEqual(d2["remaining"]["count"], 0)

        # 核对：两辆车各自可办箱号互不相交，且分别生成运单
        wb_numbers = {w["waybill_no"]: w for w in self.svc.list_waybills()}
        self.assertEqual(set(wb_numbers), {"WB-T1", "WB-T2"})
        self.assertEqual(set(wb1["box_numbers"]) & set(wb2["box_numbers"]), set())
        self.assertEqual(
            {o["vehicle_no"] for o in self.svc.trip_boxes(self.t1)}, {self.vehicle1})
        self.assertEqual(
            {o["vehicle_no"] for o in self.svc.trip_boxes("TRIP-T2")}, {"苏E66002"})
        dispatches = self.svc.list_dispatches()
        self.assertEqual({d["vehicle_no"] for d in dispatches},
                         {self.vehicle1, "苏E66002"})

        # 运单快照携带实际核查结论与原始破箱原因
        snap37 = next(s for s in wb1["cargo_snapshot"] if s["box_no"] == "BX-0037")
        self.assertEqual(snap37["pack_pass_result"]["conclusion"], "通过")
        self.assertEqual(snap37["pack_pass_result"]["kind"], "复验")
        self.assertTrue(snap37["failure_reasons_original"])
        self.assertIn("划破", snap37["failure_reasons_original"][0]["reason"])
        self.assertTrue(all(s["pack_pass_result"]["conclusion"] == "通过"
                           for s in wb1["cargo_snapshot"] + wb2["cargo_snapshot"]))

    # ── 4. 历史不可变 + 补录运单 ───────────────────────────────────

    def test_08_waybill_snapshot_never_changes_after_later_reinspection(self):
        self.svc.submit_loading_confirmation(
            confirm_ref="CFM-T1-36", box_numbers=self.boxes(1, 36), trip_no=self.t1)
        wb = self.svc.register_waybill(trip_no=self.t1, waybill_no="WB-HIST")["waybill"]
        frozen = [dict(s) for s in wb["cargo_snapshot"]]
        # 运单生成后，其他箱子（及本批箱子）再产生复验记录
        self.svc.record_inspection(box_no="BX-0001", conclusion="不通过", kind="复验",
                                   reason="事后抽检发现新问题")
        self.svc.record_inspection(box_no="BX-0037", conclusion="通过", kind="复验",
                                   packaging="再次重包完好")
        again = self.svc.get_waybill("WB-HIST")
        self.assertEqual(again["cargo_snapshot"], frozen)
        self.assertEqual(again["box_numbers"], self.boxes(1, 36))
        # 登记重复运单幂等返回原单
        repeat = self.svc.register_waybill(trip_no=self.t1, waybill_no="WB-HIST-OTHER")
        self.assertTrue(repeat["idempotent"])
        self.assertEqual(repeat["waybill"]["waybill_no"], "WB-HIST")

    def test_09_supplement_waybill_freezes_transport_list_and_guards_occupancy(self):
        sup = self.svc.supplement_waybill(
            vehicle_no="沪G77777", waybill_no="WB-SUP-01",
            transport_time="2026-12-02 11:30",
            box_numbers=["BX-0001", "BX-0002", "BX-0003"],
            carrier="独立车队")
        wb = sup["waybill"]
        self.assertEqual(wb["record_type"], "补录")
        self.assertEqual(wb["transport_time"], "2026-12-02 11:30")
        self.assertEqual(wb["box_count"], 3)
        self.assertEqual(wb["box_numbers"], ["BX-0001", "BX-0002", "BX-0003"])
        trip_no = wb["trip_no"]
        self.assertEqual({o["trip_no"] for o in self.svc.trip_boxes(trip_no)}, {trip_no})

        # 补录名单中的箱号同样不能再分给另一辆车
        with self.assertRaises(DepartureVerifyError) as ctx:
            self.svc.submit_loading_confirmation(
                confirm_ref="CFM-STEAL", box_numbers=["BX-0002"], vehicle_no="沪Z00000")
        self.assertEqual(ctx.exception.code, "BOX_OCCUPIED")

        # 之后该箱出现新的复验结论，补录运单仍保留运走时的通过结果
        self.svc.record_inspection(box_no="BX-0002", conclusion="不通过", kind="复验",
                                   reason="补录后复查发现破损")
        frozen = self.svc.get_waybill("WB-SUP-01")
        snap2 = next(s for s in frozen["cargo_snapshot"] if s["box_no"] == "BX-0002")
        self.assertEqual(snap2["pack_pass_result"]["conclusion"], "通过")
        self.assertEqual(snap2["pack_pass_result"]["kind"], "初检")
        self.assertEqual(len(snap2["inspection_history_at_record"]), 1)

        # 同车次不能重复补录运单覆盖历史
        with self.assertRaises(DepartureVerifyError) as ctx2:
            self.svc.supplement_waybill(
                vehicle_no="沪G77777", transport_time="2026-12-02 12:00",
                box_numbers=["BX-0004"])
        self.assertEqual(ctx2.exception.code, "WAYBILL_EXISTS")

    def test_10_departed_vehicle_closes_confirmation_window(self):
        self.svc.submit_loading_confirmation(
            confirm_ref="CFM-T1-36", box_numbers=self.boxes(1, 36), trip_no=self.t1)
        self.svc.mark_departed(self.t1, departed_at="2026-12-02 10:00")
        with self.assertRaises(DepartureVerifyError) as ctx:
            self.svc.submit_loading_confirmation(
                confirm_ref="CFM-T1-LATE", box_numbers=["BX-0041"], trip_no=self.t1)
        self.assertEqual(ctx.exception.code, "TRIP_DEPARTED")

    # ── 5. HTTP 契约层（直接调用路由处理函数 + OpenAPI 装配） ──────

    def test_11_http_handlers_accept_chinese_aliases_and_map_errors(self):
        from app.departure_feature import (
            InspectionIn,
            LoadingConfirmationIn,
            confirmation_endpoint,
            inspection_endpoint,
            verification_endpoint,
        )

        # 中文别名字段可解析
        payload = InspectionIn(**{"箱号": "BX-HTTP-1", "复验结论": "通过",
                                  "批次号": "PC-HTTP", "核查员": "测试员"})
        self.assertEqual(payload.box_no, "BX-HTTP-1")
        res = inspection_endpoint(payload)
        self.assertTrue(res["loadable"])

        req = Request({"type": "http", "method": "GET", "path": "/api/departure/verification",
                       "headers": [], "query_string": b""})
        view = verification_endpoint(req)
        self.assertEqual(view["order_count"], 1)  # 种子只有 T1；BX-HTTP-1 未挂车次

        from urllib.parse import quote
        qs = f"vehicle_no={quote(self.vehicle1)}".encode()
        req2 = Request({"type": "http", "method": "GET",
                         "path": "/api/departure/verification", "headers": [],
                         "query_string": qs})
        view2 = verification_endpoint(req2)
        self.assertEqual(view2["order_count"], 1)
        self.assertEqual(view2["orders"][0]["vehicle_no"], self.vehicle1)

        # HTTP 处理函数把领域冲突映射为 409 + 机器可读 code
        confirmation_endpoint(LoadingConfirmationIn(
            confirm_ref="CFM-HTTP-1", box_numbers=self.boxes(1, 36), trip_no=self.t1))
        with self.assertRaises(HTTPException) as cm:
            confirmation_endpoint(LoadingConfirmationIn(
                **{"确认编号": "CFM-HTTP-2", "箱号列表": ["BX-0001"],
                   "车辆编号": "苏E66002"}))
        self.assertEqual(cm.exception.status_code, 409)
        self.assertEqual(cm.exception.detail["code"], "BOX_OCCUPIED")

    def test_11b_feature_module_reexports_domain_functions(self):
        # 与 test_api 直接导入 dispatch_feature 函数的风格对齐
        from app.departure_feature import (
            submit_loading_confirmation as facade_submit,
            verification_view as facade_view,
            DepartureVerifyError as FeatureError,
        )
        view = facade_view(trip_no=self.t1)
        self.assertEqual(view["orders"][0]["counts"]["loadable"], 36)
        result = facade_submit(
            confirm_ref="CFM-FACADE", box_numbers=["BX-0001"], trip_no=self.t1)
        self.assertFalse(result["idempotent"])
        with self.assertRaises(FeatureError):
            facade_submit(
                confirm_ref="CFM-FACADE-2", box_numbers=["BX-0001"],
                vehicle_no="沪Z00002")

    def test_12_openapi_exposes_departure_contract(self):
        from app.main import app
        schema = app.openapi()
        paths = schema["paths"]
        for path in (
            "/api/departure/verification",
            "/api/departure/remaining",
            "/api/departure/inspections",
            "/api/departure/boxes/{box_no}/reason",
            "/api/departure/loading-confirmations",
            "/api/departure/dispatch",
            "/api/departure/waybills",
            "/api/departure/waybills/supplement",
            "/api/departure/bootstrap",
        ):
            self.assertIn(path, paths, f"缺少路由 {path}")
        # 既有契约仍然在线
        self.assertIn("/api/health", paths)
        self.assertIn("/api/dispatch/jobs", paths)


    def test_13_dispatch_reuses_existing_waybill_instead_of_duplicate(self):
        self.svc.submit_loading_confirmation(
            confirm_ref="CFM-T1-36", box_numbers=self.boxes(1, 36), trip_no=self.t1)
        pre = self.svc.register_waybill(trip_no=self.t1, waybill_no="WB-PRE")
        self.assertFalse(pre["idempotent"])
        # 先登记运单后调度下发（或调度重试）：复用冻结运单，不产生第二张
        d = self.svc.dispatch_vehicle(
            trip_no=self.t1, dispatch_no="DISP-RETRY-1", order_no="CHK-RETRY-1",
            waybill_no="WB-IGNORED")
        self.assertTrue(d["waybill_idempotent"])
        self.assertEqual(d["waybill"]["waybill_no"], "WB-PRE")
        self.assertEqual(len(self.svc.list_waybills(self.t1)), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
