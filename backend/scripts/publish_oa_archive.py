"""Read verified CRM source records and append one OA archive revision."""

import argparse
import asyncio
from pathlib import Path
from uuid import uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, PositiveInt

from app.core.config import settings
from app.core.database import SessionLocal
from app.modules.oa.archive_access import (
    archive_reader, configured_grant, metric_reader, order_reader,
)
from app.modules.oa.handoff_models import Portion
from app.modules.oa.result_archive import archive
from app.modules.oa.sales_metric import Ref, read_sales_metric
from app.modules.oa.source_mapping import VerifiedAllocation, order_fulfillment, quote_comparison


class Publication(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    as_of: AwareDatetime


class MetricPublication(Publication):
    evidence_refs: tuple[Ref, ...] = Field(min_length=1, max_length=100)


class QuotePublication(Publication):
    quote_id: PositiveInt
    base_version: PositiveInt
    current_version: PositiveInt
    revision: PositiveInt
    process_refs: dict[PositiveInt, Ref] = {}


class Allocation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    oi_id: PositiveInt
    crm_line_id: PositiveInt
    portion: Portion
    detail_ids: tuple[PositiveInt, ...]


class FulfillmentPublication(Publication):
    order_id: PositiveInt
    revision: PositiveInt
    commercial_status: Ref
    finance_cleared: bool
    finance_evidence_ref: Ref
    allocations: tuple[Allocation, ...] = Field(min_length=1)


async def publish(session, grant, item):
    if isinstance(item, MetricPublication):
        query = grant.metrics
        actor = await metric_reader(session, grant.metric_reader_id) if query else None
        if not actor:
            raise PermissionError("缺少公司指标授权")
        row = await read_sales_metric(session, user=actor, tenant_id=grant.tenant,
            entity_ref=query.entity_ref, period_start=query.period_start,
            period_end=query.period_end, rule_version=query.rule_version,
            as_of=item.as_of, result_id=uuid4().hex, evidence_refs=item.evidence_refs)
    elif isinstance(item, QuotePublication):
        actor = await archive_reader(session, grant.quote_reader_id)
        if actor is None:
            raise PermissionError("缺少报价读取身份")
        row = await quote_comparison(session, user=actor, quote_id=item.quote_id,
            base_version=item.base_version, current_version=item.current_version,
            revision=item.revision, as_of=item.as_of, process_refs=item.process_refs)
        if not any(scope[:3] == (row.quote_ref, row.base_version, row.current_version)
                   for scope in grant.quotes):
            raise PermissionError("报价超出归档授权范围")
    else:
        if str(item.order_id) not in grant.orders:
            raise PermissionError("订单超出归档授权范围")
        actor = await order_reader(session, grant.order_reader_id)
        if not actor:
            raise PermissionError("缺少公司订单授权")
        allocations = []
        for entry in item.allocations:
            source = entry.portion
            refs = list(dict.fromkeys([*source.evidence_refs, item.finance_evidence_ref]))
            proof = Portion.model_validate({**source.model_dump(), "evidence_refs": refs})
            allocations.append(VerifiedAllocation(item.order_id, entry.oi_id, entry.crm_line_id,
                                                   proof, entry.detail_ids))
        row = await order_fulfillment(session, user=actor, order_id=item.order_id,
            allocations=allocations, finance_cleared=item.finance_cleared,
            commercial_status=item.commercial_status, revision=item.revision, as_of=item.as_of)
    return await archive(session, grant.tenant, row)


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    models = {"metric": MetricPublication, "quote": QuotePublication, "fulfillment": FulfillmentPublication}
    parser.add_argument("kind", choices=models)
    parser.add_argument("evidence", type=Path)
    args = parser.parse_args()
    grant = configured_grant(settings)
    if grant is None:
        parser.error("OA 归档能力未启用")
    item = models[args.kind].model_validate_json(args.evidence.read_bytes())
    async with SessionLocal.begin() as session:
        await publish(session, grant, item)
    print("已保存归档，结果可通过授权读取接口核对")


if __name__ == "__main__":
    asyncio.run(main())
