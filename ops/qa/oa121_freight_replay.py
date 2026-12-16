"""Replay November 2026 report.cjs JSONL in RAM. Matching uses simulated shipments."""
import asyncio
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
import json
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'backend'))
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from scripts.jst_freight_report import parse_page
from app.modules.order.jst_freight import reconcile_window
from app.modules.shipment.model import JstFreightBill, JstShipment

START, END = date(2026, 11, 1), date(2026, 11, 30)


class MemorySession:
    def __init__(self, db):
        self.db = db

    async def scalars(self, query):
        return self.db.scalars(query)

    async def flush(self):
        self.db.flush()

    def add(self, row):
        self.db.add(row)


def read_rows(stream):
    unique = {}
    total = None
    count = 0
    for line in stream:
        entry = json.loads(line)
        if total is not None or not isinstance(entry, dict):
            raise ValueError('unexpected entry')
        if set(entry) == {'total'}:
            total = entry['total']
            if type(total) is not int or total < 0:
                raise ValueError('invalid total')
            continue
        if set(entry) != {'rows'} or not isinstance(entry['rows'], list) or not entry['rows']:
            raise ValueError('invalid page')
        rows = entry['rows']
        if any(not isinstance(row, dict) or row.keys() != rows[0].keys() for row in rows):
            raise ValueError('inconsistent columns')
        parsed = parse_page([dict(name=k, key=k) for k in rows[0]], rows, START, END)
        for row in parsed:
            count += 1
            if unique.setdefault(row[0], row) != row:
                raise ValueError('conflicting outbound rows')
    if total is None or total != count:
        raise ValueError('incomplete stream')
    return count, list(unique.values())


def totals(db):
    bills = db.execute(select(JstFreightBill.io_id, JstFreightBill.amount)).all()
    return dict(bills)


async def replay(stream):
    count, rows = read_rows(stream)
    adopted = [row[5] for row in rows if row[5] is not None]
    summary = dict(month='2026-11', currency='CNY', simulated_shipments=True,
                   input_rows=count, unique_outbound=len(rows), duplicate_rows=count-len(rows),
                   adopted=len(adopted), not_adopted=len(rows)-len(adopted),
                   adopted_amount=format(sum(adopted, Decimal(0)), '.4f') if adopted else None)
    if not rows:
        return dict(summary, replayed=False, matched_amount=None, added_rows=None, added_amount=None)
    engine = create_engine('sqlite+pysqlite:///:memory:', hide_parameters=True)
    try:
        for model in (JstShipment, JstFreightBill):
            model.__table__.create(engine)
        with Session(engine, expire_on_commit=False) as db:
            db.execute(JstShipment.__table__.insert(), [
                dict(id=n, io_id=row[0], o_id=row[1], shop_id=row[3], status='Confirmed',
                     raw={'l_id':row[2], 'currency':'CNY'}) for n, row in enumerate(rows, 1)])
            db.commit()
            snapshots = []
            for i in range(2):
                checked = datetime(2026, 12, 1, tzinfo=UTC) + timedelta(minutes=i)
                stats = await reconcile_window(MemorySession(db), rows, START, END, checked)
                db.commit()
                snapshots.append(totals(db))
            first, second = snapshots
            delta = (sum((v for v in second.values() if v is not None), Decimal(0))
                     - sum((v for v in first.values() if v is not None), Decimal(0)))
            if first != second:
                raise ValueError('non-idempotent replay')
            amounts = [v for v in second.values() if v is not None]
            return dict(summary, replayed=True, matched=stats['matched'], pending=stats['pending'],
                        unmatched=stats['unmatched'], stored_rows=len(second),
                        matched_amount=format(sum(amounts), '.4f') if amounts else None,
                        added_rows=len(second)-len(first), added_amount=format(delta, '.4f'))
    finally:
        engine.dispose()


if __name__ == '__main__':
    logging.disable(logging.CRITICAL)
    try:
        print(json.dumps(asyncio.run(replay(sys.stdin)), ensure_ascii=False))
    except Exception:
        print('账单重放失败，请检查分页总数、出库单冲突、日期、币种及账单格式。', file=sys.stderr)
        sys.exit(1)
