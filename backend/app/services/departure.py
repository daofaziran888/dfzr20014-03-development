"""发车核验领域服务的稳定导入路径。

实现位于 ``app.services.departure_verify``；本模块仅做 re-export，
方便调用方与测试使用 ``from app.services.departure import DepartureVerifyService``
或 ``from app.services.departure import submit_loading_confirmation``。
"""
from __future__ import annotations

from app.services.departure_verify import (  # noqa: F401
    DB_ENV,
    DEFAULT_DB_PATH,
    FAIL,
    PASS,
    RECORD_REGISTER,
    RECORD_SUPPLEMENT,
    STATE_LOADABLE,
    STATE_PENDING_RECHECK,
    STATE_RECHECK_FAILED,
    STATE_UNCHECKED,
    TRIP_AT_DOCK,
    TRIP_CONFIRMED,
    TRIP_DEPARTED,
    TRIP_LOADING,
    DepartureVerifyError,
    DepartureVerifyService,
    departure_service,
    box_reason_history,
    dispatch_vehicle,
    exit_orders,
    get_box,
    get_confirmation,
    get_trip,
    get_waybill,
    list_confirmations,
    list_dispatches,
    list_trips,
    list_waybills,
    mark_departed,
    open_trip,
    record_inspection,
    register_waybill,
    remaining_boxes,
    reset_demo,
    seed_demo_scenario,
    submit_loading_confirmation,
    supplement_waybill,
    trip_boxes,
    verification_view,
)

# 常用别名
DepartureService = DepartureVerifyService
service = departure_service
