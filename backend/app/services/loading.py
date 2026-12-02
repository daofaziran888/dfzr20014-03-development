"""装货确认 / 发车核验领域的别名导入路径，等价于 ``app.services.departure``。"""
from __future__ import annotations

from app.services.departure import (  # noqa: F401
    DepartureService,
    DepartureVerifyError,
    DepartureVerifyService,
    departure_service,
    box_reason_history,
    dispatch_vehicle,
    submit_loading_confirmation,
    supplement_waybill,
    verification_view,
)

LoadingVerifyService = DepartureVerifyService
loading_service = departure_service
