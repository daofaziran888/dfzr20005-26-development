"""统一资源接口：查询、导出、登记和动作按模块 key 分派到领域服务。"""
from __future__ import annotations

import csv
import io
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from app.schemas import ActionPayload, ActionResult, EntryPayload, PageResult
from app.services import service_for
from app.services.split_voucher import SplitVoucherService

router = APIRouter(prefix="/api", tags=["业务资源"])


def with_actions(service, item: dict[str, Any]) -> dict[str, Any]:
    """不污染仓库对象：列表项附带本行可执行动作。"""
    return {**item, "可用动作": service.available_actions(item)}


def require_service(module: str):
    service = service_for(module)
    if service is None:
        raise HTTPException(status_code=404, detail=f"未知业务模块：{module}")
    return service


@router.get("/{module}", response_model=PageResult[dict])
def list_entries(
    module: str,
    request: Request,
    keyword: str | None = Query(default=None),
    status: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    size: int = Query(default=20, ge=1, le=200),
) -> PageResult[dict]:
    service = require_service(module)
    filters = {
        key: value.strip()
        for key, value in request.query_params.items()
        if key in service.LIST_FIELDS and value.strip()
    }
    items, total = service.list_entries(
        filters=filters, keyword=keyword, status=status, page=page, size=size)
    return PageResult(
        items=[with_actions(service, item) for item in items],
        total=total, page=page, size=size,
    )


@router.get("/{module}/export")
def export_entries(
    module: str,
    request: Request,
    keyword: str | None = Query(default=None),
    status: str | None = Query(default=None),
) -> StreamingResponse:
    service = require_service(module)
    filters = {
        key: value.strip()
        for key, value in request.query_params.items()
        if key in service.LIST_FIELDS and value.strip()
    }
    items, _ = service.list_entries(
        filters=filters, keyword=keyword, status=status, page=1, size=1_000_000)
    output = io.StringIO()
    output.write("\ufeff")
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(["id", *service.LIST_FIELDS, "status"])
    for item in items:
        values = [item.get("id"), *(item.get(field, "") for field in service.LIST_FIELDS),
                  item.get("status", "")]
        writer.writerow([
            "'" + str(value) if str(value or "").startswith(("=", "+", "-", "@")) else value
            for value in values
        ])
    return StreamingResponse(
        iter([output.getvalue()]), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{module}.csv"'},
    )


@router.get("/split_voucher/queue", response_model=dict)
def split_queue(config_id: str = Query(default="")) -> dict[str, Any]:
    """当班复核队列：按核验申请先后给出可取得复核位的凭证。"""
    return SplitVoucherService().queue_state(config_id)


@router.get("/split_voucher/{voucher_id}/check", response_model=dict)
def split_voucher_check(voucher_id: str) -> dict[str, Any]:
    """过滤工段过线前查凭证：结论、阈值、读数与复核位。"""
    return SplitVoucherService().quality_gate(voucher_id)


@router.post("/split_voucher/settle", response_model=ActionResult)
def settle_split_queue(
    shift: str | None = Query(default=None),
    source: str | None = Query(default=None),
    config_id: str | None = Query(default=None),
) -> ActionResult:
    """过滤工段过线：按到线时间实际核销待领料凭证。"""
    settled = SplitVoucherService().settle_queue(
        shift=shift, source=source, config_id=config_id)
    if not settled:
        return ActionResult(ok=False, message="没有可核销的分流领料凭证")
    numbers = "、".join(str(row.get("凭证编号")) for row in settled)
    return ActionResult(ok=True, message=f"已核销 {len(settled)} 条凭证：{numbers}")


@router.get("/{module}/{entry_id}", response_model=dict)
def get_entry(module: str, entry_id: int) -> dict[str, Any]:
    service = require_service(module)
    entry = service.get_entry(entry_id)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"{service.ENTITY} {entry_id} 不存在或已归档")
    return with_actions(service, entry)


@router.post("/{module}", response_model=ActionResult)
def create_entry(module: str, payload: EntryPayload) -> ActionResult:
    service = require_service(module)
    entry, missing = service.create_entry(payload.values)
    if missing:
        return ActionResult(ok=False, message=f"缺少必填字段：{'、'.join(missing)}")
    return ActionResult(ok=True, message=f"{service.ENTITY}已登记", entry=entry)


@router.post("/{module}/{entry_id}/actions", response_model=ActionResult)
def run_action(module: str, entry_id: int, payload: ActionPayload) -> ActionResult:
    service = require_service(module)
    entry, message = service.run_action(
        entry_id, payload.action.strip(), payload.values or None)
    return ActionResult(ok=entry is not None, message=message, entry=entry)
