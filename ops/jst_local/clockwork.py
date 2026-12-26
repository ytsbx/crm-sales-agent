"""Select a single browser job. The caller serializes workers and saves state."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo


BEIJING = ZoneInfo("Asia/Shanghai")
# Match jst_freight.BILL_DAYS without loading the CRM app into the scheduler.
BILL_DAYS = (*range(1, 11), 15, 25)
MINUTES = {
    "paid-export": 45,
    "supply-prices": 15,
    "profit": 85,
    "profit-source": 45,
    "pricing": 12,
    "paid-hourly": 18,
    "freight": 90,  # Up to two 40-minute reports plus validation and storage.
    "profit-backfill": 10,
}


def _bill_slot(today, record):
    # The original due day selects the rotating historical billing month.
    # Keep the first failed slot even when a later retry updates attempt.
    if record.get("done"):
        due = date.fromisoformat(record["done"]) + timedelta(days=1)
    elif record.get("pending"):
        due = date.fromisoformat(record["pending"])
    elif record.get("attempt"):
        due = datetime.fromtimestamp(record["attempt"], BEIJING).date()
    else:
        due = today
    while due <= today and due.day not in BILL_DAYS:
        due += timedelta(days=1)
    return due.isoformat() if due <= today else None


def choose(now: datetime, state: dict) -> tuple[str, str] | None:
    """Return (job, slot) or None. Replay missed freight days and shipment windows.

    Seed freight.attempt on installation. Save freight.pending before starting
    the first bill query. Set profit-backfill.done only after the final batch.
    """
    if now.utcoffset() is None:
        raise ValueError("调度时间必须带时区")
    now = now.astimezone(BEIJING)
    closing = now.replace(hour=18, minute=30, second=0, microsecond=0)
    if now.weekday() == 6 or now.hour < 9 or now >= closing:
        return None

    today = now.date()
    half = now.replace(minute=now.minute // 30 * 30, second=0, microsecond=0)
    boundary = half + timedelta(minutes=30)
    stamp = now.timestamp()
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    history_cutoff = boundary.timestamp()
    # Paid exports normally look back three full days. Use consecutive windows
    # for long absences. The server records the deployed lookback on activation.
    record = state.get('paid-export', {})
    anchor = record.get('done') or record.get('pending') or state.get('installed')
    day = today
    if anchor:
        step = state.get('lookback', 3)
        if type(step) is not int or not 1 <= step <= 7:
            raise ValueError('出库回看日期无效')
        day = min(today, date.fromisoformat(anchor) + timedelta(days=step))
        if record.get('pending'):
            day = min(day, date.fromisoformat(record['pending']))
    slots = {
        "paid-export": day.isoformat(),
        "pricing": now.strftime("%Y-%m-%dT%H"),
        "paid-hourly": half.strftime("%Y-%m-%dT%H:%M"),
        "freight": _bill_slot(today, state.get("freight", {})),
        "profit-backfill": "complete",
    }
    selected = None
    for name, minutes in MINUTES.items():
        record = state.get(name, {})
        slot = slots.get(name, today.isoformat())
        if not slot or record.get("done") == slot:
            continue
        finish = now + timedelta(minutes=minutes)
        if finish > closing:
            continue
        # pricing.py stops at the next half-hour.
        if name == "pricing" and finish > boundary:
            continue
        failed = record.get("failed", 0)
        retry = failed + 15 * 60
        if stamp < retry:
            history_cutoff = min(history_cutoff, retry)
            continue
        if name == "profit-backfill":
            # Never let a historical batch delay a regular poll or retry.
            if finish.timestamp() > history_cutoff or stamp - record.get("attempt", 0) < minutes * 60:
                continue
            priority = (3, 0)
        elif failed >= midnight and record.get("pending", slot) == slot:
            # Long profit jobs can both outlast the other's cooldown. Give
            # unattempted work a turn, then retry the oldest failure first.
            priority = (2, failed)
        elif record.get("attempt", 0) >= midnight and ("done" in record or "pending" in record):
            # Another hourly poll or catch-up window. An installation timestamp
            # alone seeds the bill calendar and is not a completed attempt.
            priority = (1, 0)
        else:
            priority = (0, 0)
        if selected is None or priority < selected[0]:
            selected = priority, (name, slot)
    return selected[1] if selected else None
