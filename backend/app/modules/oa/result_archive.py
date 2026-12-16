"""隔离验证用追加式归档，独立元数据，不随 CRM 初始化建表。"""
import hashlib
import json
from uuid import uuid4

from sqlalchemy import Column, Integer, MetaData, String, Table, Text, select

from .handoff_models import Comparison, Fulfillment
from .sales_metric import SalesMetric

history = Table(
    "oa_result_history", MetaData(),
    Column("stream", String(64), primary_key=True),
    Column("revision", Integer, primary_key=True),
    Column("result_id", String(140), unique=True, nullable=False),
    Column("previous_id", String(140)),
    Column("payload", Text, nullable=False),
)


def stream_key(tenant, kind, subject, *scope):
    return hashlib.sha256(json.dumps([tenant, kind, subject, *scope]).encode()).hexdigest()


def key_for(tenant, row):
    if isinstance(row, SalesMetric):
        if tenant != row.tenant_id:
            raise ValueError("企业不匹配")
        return stream_key(tenant, "sales_net", row.entity_ref, row.period_start.isoformat(),
                          row.period_end.isoformat(), row.rule_version)
    if isinstance(row, Fulfillment):
        return stream_key(tenant, "fulfillment", row.order_no)
    if isinstance(row, Comparison):
        return stream_key(tenant, "comparison", row.quote_ref, row.base_version, row.current_version)
    raise TypeError("不支持的归档类型")


async def latest(session, key, model):
    body = await session.scalar(select(history.c.payload).where(
        history.c.stream == key).order_by(history.c.revision.desc()).limit(1))
    return model.model_validate_json(body) if body else None


async def archive(session, tenant, row):
    """调用者控制事务。并发写同一版本由复合主键阻止，失败方须回滚重新读取。"""
    if not isinstance(row, (SalesMetric, Comparison, Fulfillment)):
        raise TypeError("不支持的归档类型")
    row = type(row).model_validate_json(row.model_dump_json())
    key = key_for(tenant, row)
    last = (await session.execute(select(history).where(history.c.stream == key)
                                 .order_by(history.c.revision.desc()).limit(1))).mappings().first()
    metric = isinstance(row, SalesMetric)
    previous = last["result_id"] if last else None
    if last:
        old = type(row).model_validate_json(last["payload"])
        if row == old:
            return old
        if metric:
            # 校验前驱后再按业务内容去重，避免吞掉指向其他记录的更正。
            if row.correction_of is not None and row.correction_of != previous:
                raise ValueError("更正未指向最新结果")
            exclude = {"as_of", "result_id", "correction_of"}
            if old.model_dump(exclude=exclude) == row.model_dump(exclude=exclude):
                return old
        if row.as_of <= old.as_of or (not metric and row.revision <= old.revision):
            raise ValueError("过期或冲突的修订")
    if metric:
        if not last and row.correction_of is not None:
            raise ValueError("更正未指向最新结果")
        row = SalesMetric.model_validate_json(
            row.model_copy(update={"correction_of": previous}).model_dump_json())
    await session.execute(history.insert().values(
        stream=key, revision=last["revision"] + 1 if last else 1,
        result_id=row.result_id if metric else uuid4().hex, previous_id=previous,
        payload=row.model_dump_json()))
    return row
