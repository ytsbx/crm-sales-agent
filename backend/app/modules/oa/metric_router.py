"""CRM 销售指标只读出口。未配置独立的授权与归档读取时关闭。"""
from dataclasses import dataclass
from datetime import date
from typing import Awaitable, Callable, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from .sales_metric import Ref, SalesMetric

router = APIRouter()
request_ref = TypeAdapter(Ref)


class MetricQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    entity_ref: Ref
    period_start: date
    period_end: date
    rule_version: int = Field(ge=1, le=9007199254740991)
    purpose: Literal["display", "okr", "payroll", "ai"]


@dataclass(frozen=True)
class MetricAccess:
    tenant_id: str
    query: MetricQuery
    read: Callable[[], Awaitable[SalesMetric | None]]


async def metric_access(request: Request) -> MetricAccess | None:
    # 待办令牌、员工登录态均不授予 OA 销售数据权限
    return None


@router.get("/integration/v1/metrics/{metric_code}", response_model=SalesMetric)
async def get_metric(metric_code: str, request: Request, access=Depends(metric_access)):
    headers = {"Cache-Control": "no-store"}
    request_id = uuid4().hex

    def reject(status, code, message):
        return JSONResponse(status_code=status, headers=headers, content=dict(
            request_id=request_id, message_id=None, error_code=code, message=message,
            retryable=False, retry_after_seconds=None, issues=[],
        ))

    try:
        ids = request.headers.getlist("x-request-id")
        if len(ids) != 1:
            raise ValueError
        request_id = request_ref.validate_python(ids[0])
        params = request.query_params
        if len(params.multi_items()) != len(params):
            raise ValueError
        query = MetricQuery.model_validate(dict(params))
        if (query.period_start >= query.period_end
                or query.period_start.isoformat() != params["period_start"]
                or query.period_end.isoformat() != params["period_end"]
                or str(query.rule_version) != params["rule_version"]):
            raise ValueError
    except (ValueError, ValidationError):
        return reject(400, "BAD_REQUEST", "请检查请求编号、统计期间和指标参数")
    if access is None:
        return reject(403, "CAPABILITY_DISABLED", "销售指标读取尚未启用")
    if metric_code != "sales_net" or query != access.query:
        return reject(403, "FORBIDDEN", "无权读取该指标或统计范围")
    result = await access.read()
    if result is None:
        return reject(404, "NOT_FOUND", "暂无对应的销售指标记录")
    if (result.tenant_id != access.tenant_id or result.entity_ref != query.entity_ref
            or result.rule_version != query.rule_version or result.period_start != query.period_start
            or result.period_end != query.period_end):
        return reject(409, "OBJECT_MISMATCH", "指标记录与授权范围不一致")
    return JSONResponse(result.model_dump(mode="json"), headers=headers)
