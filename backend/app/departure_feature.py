"""发车核验 / 装货确认 / 派车与电子运单接口（HTTP 层 + 可直接导入的领域函数）。

路由前缀 ``/api/departure``，与 ``dispatch_feature`` 一样自带持久化与契约模型；
领域规则全部在 ``app.services.departure_verify`` 中。本模块同时把领域便捷函数
（``verification_view``、``submit_loading_confirmation``、``dispatch_vehicle`` 等）
 re-export 到模块命名空间，便于测试直接 ``from app.departure_feature import ...``。

核心入口
--------
* ``GET  /api/departure/verification``   发车核验视图（出场核验单，按车呈现）
* ``GET  /api/departure/remaining``      下一辆车可申请的尚未占用余货
* ``POST /api/departure/inspections``    登记包装核查 / 复验结论（含失败原因）
* ``GET  /api/departure/boxes/{no}/reason``  凭原箱号查询破箱/复验失败原因
* ``POST /api/departure/trips``          打开车辆装车确认窗口（车次/货台）
* ``POST /api/departure/loading-confirmations``  装货确认（confirm_ref 幂等）
* ``POST /api/departure/dispatch``       调度依据出场核验单下发车辆并登记运单
* ``POST /api/departure/waybills``       电子运单登记本次实装箱件（冻结快照）
* ``POST /api/departure/waybills/supplement`` 补录运单（保留运走时名单与结果）
* ``POST /api/departure/bootstrap``      播种任务演示场景（36+4+20 箱）
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import AliasChoices, BaseModel, ConfigDict, Field

from app.services.departure_verify import (
    DepartureVerifyError,
    departure_service,
    # 领域便捷函数（与 service 单例方法等价，供直接导入与脚本使用）
    seed_demo_scenario,
    reset_demo,
    verification_view,
    exit_orders,
    remaining_boxes,
    record_inspection,
    box_reason_history,
    get_box,
    open_trip,
    list_trips,
    get_trip,
    mark_departed,
    submit_loading_confirmation,
    list_confirmations,
    get_confirmation,
    dispatch_vehicle,
    list_dispatches,
    register_waybill,
    supplement_waybill,
    get_waybill,
    list_waybills,
    trip_boxes,
)

router = APIRouter(prefix="/api/departure", tags=["发车核验"])


class FeatureModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, populate_by_name=True)


class InspectionIn(FeatureModel):
    box_no: str = Field(
        min_length=1,
        validation_alias=AliasChoices("box_no", "box_number", "box", "箱号", "原编号", "箱件编号"),
    )
    conclusion: str = Field(
        min_length=1,
        validation_alias=AliasChoices("conclusion", "result", "verdict", "结论", "核查结论",
                                      "复验结论", "包装结论"),
    )
    kind: str | None = Field(
        default=None,
        validation_alias=AliasChoices("kind", "inspection_kind", "类型", "核查类型", "复验类型"),
    )
    packaging: str | None = Field(
        default=None,
        validation_alias=AliasChoices("packaging", "package_status", "包装状况", "包装状态", "包装"),
    )
    reason: str | None = Field(
        default=None,
        validation_alias=AliasChoices("reason", "failure_reason", "原因", "破损原因",
                                      "失败原因", "不合格原因"),
    )
    inspector: str | None = Field(
        default=None,
        validation_alias=AliasChoices("inspector", "checker", "核查人", "检验员", "核查员", "负责人"),
    )
    batch_no: str | None = Field(
        default=None,
        validation_alias=AliasChoices("batch_no", "batch", "批次号", "批次", "核查批次"),
    )
    repacked_by: str | None = Field(
        default=None,
        validation_alias=AliasChoices("repacked_by", "repacker", "重包人", "装卸工", "重包班组"),
    )
    repacked_at: str | None = Field(
        default=None,
        validation_alias=AliasChoices("repacked_at", "重包时间"),
    )


class TripIn(FeatureModel):
    vehicle_no: str = Field(
        min_length=1,
        validation_alias=AliasChoices("vehicle_no", "vehicle", "plate", "车辆编号", "车牌号", "车辆"),
    )
    trip_no: str | None = Field(
        default=None,
        validation_alias=AliasChoices("trip_no", "trip", "车次编号", "原车次", "车次", "装车车次"),
    )
    carrier: str | None = Field(
        default=None,
        validation_alias=AliasChoices("carrier", "承运商", "承运人", "物流公司"),
    )
    driver: str | None = Field(
        default=None,
        validation_alias=AliasChoices("driver", "司机", "驾驶员"),
    )
    dock: str | None = Field(
        default=None,
        validation_alias=AliasChoices("dock", "dock_no", "货台", "货位", "装卸货台"),
    )


class LoadingConfirmationIn(FeatureModel):
    confirm_ref: str = Field(
        min_length=1,
        validation_alias=AliasChoices(
            "confirm_ref", "confirmation_ref", "request_no", "idempotency_key", "idempotent_key",
            "确认编号", "装货确认号", "请求编号", "幂等键", "重投编号"),
    )
    box_numbers: list[str] = Field(
        min_length=1,
        validation_alias=AliasChoices(
            "box_numbers", "box_number_list", "boxes", "box_list", "箱号", "箱号列表",
            "本次箱号", "装货箱号", "实装箱号", "箱件名单"),
    )
    trip_no: str | None = Field(
        default=None,
        validation_alias=AliasChoices("trip_no", "trip", "车次编号", "原车次", "车次", "装车车次"),
    )
    vehicle_no: str | None = Field(
        default=None,
        validation_alias=AliasChoices("vehicle_no", "vehicle", "plate", "车辆编号", "车牌号", "车辆"),
    )
    carrier: str | None = Field(
        default=None,
        validation_alias=AliasChoices("carrier", "承运商", "承运人", "物流公司"),
    )
    submitter: str | None = Field(
        default=None,
        validation_alias=AliasChoices("submitter", "submitted_by", "提交人", "提交方", "司机",
                                      "驾驶员", "调度员", "调度"),
    )
    channel: str | None = Field(
        default=None,
        validation_alias=AliasChoices("channel", "来源", "渠道", "提交渠道"),
    )
    remark: str | None = Field(default=None, validation_alias=AliasChoices("remark", "备注", "说明"))


class DispatchIn(FeatureModel):
    trip_no: str | None = Field(
        default=None,
        validation_alias=AliasChoices("trip_no", "trip", "车次编号", "原车次", "车次"),
    )
    vehicle_no: str | None = Field(
        default=None,
        validation_alias=AliasChoices("vehicle_no", "vehicle", "plate", "车辆编号", "车牌号", "车辆"),
    )
    dispatch_no: str | None = Field(
        default=None,
        validation_alias=AliasChoices("dispatch_no", "调度编号", "调度单号", "调度指令号"),
    )
    order_no: str | None = Field(
        default=None,
        validation_alias=AliasChoices("order_no", "exit_order_no", "核验单编号", "出场核验单号",
                                      "发车核验单号"),
    )
    carrier: str | None = Field(
        default=None,
        validation_alias=AliasChoices("carrier", "承运商", "承运人"),
    )
    box_numbers: list[str] | None = Field(
        default=None,
        validation_alias=AliasChoices("box_numbers", "boxes", "箱号", "箱号列表", "实装箱号"),
    )
    confirm_ref: str | None = Field(
        default=None,
        validation_alias=AliasChoices("confirm_ref", "确认编号", "装货确认号", "请求编号"),
    )
    submitter: str | None = Field(
        default="调度",
        validation_alias=AliasChoices("submitter", "提交人", "调度员", "调度"),
    )
    register_waybill: bool = Field(
        default=True,
        validation_alias=AliasChoices("register_waybill", "登记运单", "同时登记运单"),
    )
    waybill_no: str | None = Field(
        default=None,
        validation_alias=AliasChoices("waybill_no", "waybill", "运单号", "电子运单号"),
    )
    actual_loading_time: str | None = Field(
        default=None,
        validation_alias=AliasChoices("actual_loading_time", "实际装车时间", "装车时间"),
    )


class WaybillRegisterIn(FeatureModel):
    trip_no: str = Field(
        min_length=1,
        validation_alias=AliasChoices("trip_no", "trip", "车次编号", "原车次", "车次", "关联车次"),
    )
    waybill_no: str | None = Field(
        default=None,
        validation_alias=AliasChoices("waybill_no", "waybill", "运单号", "电子运单号", "运单编号"),
    )
    actual_loading_time: str | None = Field(
        default=None,
        validation_alias=AliasChoices("actual_loading_time", "实际装车时间", "装车时间"),
    )
    remark: str | None = Field(default=None, validation_alias=AliasChoices("remark", "备注"))


class WaybillSupplementIn(FeatureModel):
    box_numbers: list[str] = Field(
        min_length=1,
        validation_alias=AliasChoices("box_numbers", "boxes", "箱号", "箱号列表", "运走箱号",
                                      "历史名单", "实装箱号"),
    )
    transport_time: str = Field(
        min_length=1,
        validation_alias=AliasChoices("transport_time", "departed_at", "运走时间", "发车时间",
                                      "离场时间", "运输时间"),
    )
    trip_no: str | None = Field(
        default=None,
        validation_alias=AliasChoices("trip_no", "trip", "车次编号", "原车次", "车次"),
    )
    vehicle_no: str | None = Field(
        default=None,
        validation_alias=AliasChoices("vehicle_no", "vehicle", "车辆编号", "车牌号", "车辆"),
    )
    waybill_no: str | None = Field(
        default=None,
        validation_alias=AliasChoices("waybill_no", "waybill", "运单号", "电子运单号"),
    )
    carrier: str | None = Field(default=None, validation_alias=AliasChoices("carrier", "承运商"))
    driver: str | None = Field(default=None, validation_alias=AliasChoices("driver", "司机"))
    dock: str | None = Field(default=None, validation_alias=AliasChoices("dock", "货台"))


def _query(request: Request, *names: str) -> str | None:
    """同时识别英文与中文查询参数名。"""
    for name in names:
        value = request.query_params.get(name)
        if value and value.strip():
            return value.strip()
    return None


def _http_error(exc: DepartureVerifyError) -> HTTPException:
    return HTTPException(
        status_code=exc.status,
        detail={"code": exc.code, "message": exc.message, **exc.details},
    )


# ── HTTP 端点（函数名带 _endpoint 后缀，避免与 re-export 的领域函数同名） ──

@router.post("/bootstrap", summary="播种发车核验演示场景（36 合格 + 4 待复验 + 20 余货）")
def bootstrap_endpoint() -> dict[str, Any]:
    return seed_demo_scenario()


@router.get("/verification", summary="发车核验视图：出场核验单按车呈现可装箱号与待复验余量")
@router.get("/exit-orders", summary="出场核验单列表（按车，含批次核查与复验结论）")
def verification_endpoint(request: Request) -> dict[str, Any]:
    try:
        return verification_view(
            trip_no=_query(request, "trip_no", "trip", "trip编号", "车次", "车次编号"),
            vehicle_no=_query(request, "vehicle_no", "vehicle", "车辆编号", "车牌号", "车辆"),
            batch_no=_query(request, "batch_no", "batch", "batch编号", "批次号", "批次"),
        )
    except DepartureVerifyError as exc:
        raise _http_error(exc) from exc


@router.get("/remaining", summary="下一辆车可申请的尚未占用余货箱号")
def remaining_endpoint(request: Request) -> dict[str, Any]:
    boxes = remaining_boxes(
        batch_no=_query(request, "batch_no", "batch", "批次号", "批次"),
        trip_no=_query(request, "trip_no", "车次"),
        vehicle_no=_query(request, "vehicle_no", "车辆编号", "车牌号"),
    )
    by_batch: dict[str, list[str]] = {}
    for box in boxes:
        by_batch.setdefault(box["batch_no"], []).append(box["box_no"])
    return {"count": len(boxes), "box_numbers": [b["box_no"] for b in boxes],
            "by_batch": by_batch, "boxes": boxes}


@router.post("/inspections", status_code=201, summary="登记箱件包装核查/复验结论")
@router.post("/rechecks", status_code=201, summary="提交重包件的复验结论")
def inspection_endpoint(payload: InspectionIn) -> dict[str, Any]:
    try:
        return record_inspection(
            box_no=payload.box_no,
            conclusion=payload.conclusion,
            kind=payload.kind,
            packaging=payload.packaging,
            reason=payload.reason,
            inspector=payload.inspector,
            batch_no=payload.batch_no,
            repacked_by=payload.repacked_by,
            repacked_at=payload.repacked_at,
        )
    except DepartureVerifyError as exc:
        raise _http_error(exc) from exc


@router.get("/boxes/{box_no}", summary="查询箱件当前状态与核查历史")
def get_box_endpoint(box_no: str) -> dict[str, Any]:
    box = get_box(box_no)
    if box is None:
        raise HTTPException(404, detail={"code": "BOX_NOT_FOUND", "message": f"箱号 {box_no} 不存在"})
    box["inspections"] = departure_service.list_inspections(box_no)
    return box


@router.get("/boxes/{box_no}/reason", summary="凭原箱号查询破箱/复验失败原因")
@router.get("/boxes/{box_no}/reasons", summary="凭原箱号查询失败原因（别名路径）")
def box_reason_endpoint(box_no: str) -> dict[str, Any]:
    try:
        return box_reason_history(box_no)
    except DepartureVerifyError as exc:
        raise _http_error(exc) from exc


@router.post("/trips", status_code=201, summary="打开车辆的装货确认窗口（车次/货台）")
def create_trip_endpoint(payload: TripIn) -> dict[str, Any]:
    try:
        return open_trip(
            vehicle_no=payload.vehicle_no,
            trip_no=payload.trip_no,
            carrier=payload.carrier,
            driver=payload.driver,
            dock=payload.dock,
        )
    except DepartureVerifyError as exc:
        raise _http_error(exc) from exc


@router.get("/trips", summary="列出全部装车车次窗口")
def list_trips_endpoint() -> dict[str, Any]:
    return {"trips": list_trips()}


@router.get("/trips/{trip_no}", summary="查询单个车次窗口")
def get_trip_endpoint(trip_no: str) -> dict[str, Any]:
    trip = get_trip(trip_no)
    if trip is None:
        raise HTTPException(404, detail={"code": "TRIP_NOT_FOUND", "message": f"车次 {trip_no} 不存在"})
    trip["occupied_boxes"] = trip_boxes(trip_no)
    return trip


@router.post("/trips/{trip_no}/depart", summary="登记车辆驶离货台（关闭装货确认窗口）")
def depart_trip_endpoint(trip_no: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    departed_at = (payload or {}).get("departed_at") or (payload or {}).get("运走时间")
    try:
        return mark_departed(trip_no, departed_at=departed_at)
    except DepartureVerifyError as exc:
        raise _http_error(exc) from exc


@router.post("/loading-confirmations", status_code=201,
             summary="提交装货确认（confirm_ref 幂等；并发占用箱号）")
@router.post("/load-confirmations", status_code=201, summary="提交装货确认（别名路径）")
def confirmation_endpoint(payload: LoadingConfirmationIn) -> dict[str, Any]:
    try:
        return submit_loading_confirmation(
            confirm_ref=payload.confirm_ref,
            box_numbers=payload.box_numbers,
            trip_no=payload.trip_no,
            vehicle_no=payload.vehicle_no,
            carrier=payload.carrier,
            submitter=payload.submitter,
            channel=payload.channel,
            remark=payload.remark,
        )
    except DepartureVerifyError as exc:
        raise _http_error(exc) from exc


@router.get("/loading-confirmations", summary="列出装货确认记录")
def list_confirmations_endpoint(request: Request) -> dict[str, Any]:
    trip_no = _query(request, "trip_no", "trip", "车次编号", "车次")
    return {"confirmations": list_confirmations(trip_no)}


@router.get("/loading-confirmations/{confirm_ref}", summary="按确认编号查询装货确认（重投核对）")
def get_confirmation_endpoint(confirm_ref: str) -> dict[str, Any]:
    item = get_confirmation(confirm_ref)
    if item is None:
        raise HTTPException(404, detail={"code": "CONFIRM_NOT_FOUND",
                                         "message": f"确认编号 {confirm_ref} 不存在"})
    return item


@router.post("/dispatch", status_code=201,
             summary="调度依据出场核验单下发车辆，登记实装运单并返回余货")
@router.post("/dispatches", status_code=201, summary="调度下发车辆（别名路径）")
def dispatch_endpoint(payload: DispatchIn) -> dict[str, Any]:
    try:
        return dispatch_vehicle(
            trip_no=payload.trip_no,
            vehicle_no=payload.vehicle_no,
            dispatch_no=payload.dispatch_no,
            order_no=payload.order_no,
            carrier=payload.carrier,
            box_numbers=payload.box_numbers,
            confirm_ref=payload.confirm_ref,
            submitter=payload.submitter,
            register_waybill=payload.register_waybill,
            waybill_no=payload.waybill_no,
            actual_loading_time=payload.actual_loading_time,
        )
    except DepartureVerifyError as exc:
        raise _http_error(exc) from exc


@router.get("/dispatches", summary="列出调度下发记录")
def list_dispatches_endpoint() -> dict[str, Any]:
    return {"dispatches": list_dispatches()}


@router.post("/waybills", status_code=201, summary="给电子运单登记本次实装箱件（冻结名单快照）")
def register_waybill_endpoint(payload: WaybillRegisterIn) -> dict[str, Any]:
    try:
        return register_waybill(
            trip_no=payload.trip_no,
            waybill_no=payload.waybill_no,
            actual_loading_time=payload.actual_loading_time,
            remark=payload.remark,
        )
    except DepartureVerifyError as exc:
        raise _http_error(exc) from exc


@router.post("/waybills/supplement", status_code=201,
             summary="补录运单：保留运走时名单与实际核查结果，历史不可变")
def supplement_waybill_endpoint(payload: WaybillSupplementIn) -> dict[str, Any]:
    try:
        return supplement_waybill(
            box_numbers=payload.box_numbers,
            transport_time=payload.transport_time,
            trip_no=payload.trip_no,
            vehicle_no=payload.vehicle_no,
            waybill_no=payload.waybill_no,
            carrier=payload.carrier,
            driver=payload.driver,
            dock=payload.dock,
        )
    except DepartureVerifyError as exc:
        raise _http_error(exc) from exc


@router.get("/waybills", summary="列出电子运单（含冻结的实装名单快照）")
def list_waybills_endpoint(request: Request) -> dict[str, Any]:
    trip_no = _query(request, "trip_no", "车次")
    return {"waybills": list_waybills(trip_no)}


@router.get("/waybills/{waybill_no}", summary="查询电子运单及其运走时点核查快照")
def get_waybill_endpoint(waybill_no: str) -> dict[str, Any]:
    wb = get_waybill(waybill_no)
    if wb is None:
        raise HTTPException(404, detail={"code": "WAYBILL_NOT_FOUND",
                                         "message": f"运单 {waybill_no} 不存在"})
    return wb
