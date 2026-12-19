"""Bounded supply price recovery. No ERP mutations, no payment or stock writes."""
import asyncio
import fcntl
import json
import os
from pathlib import Path
import subprocess
import time

from run import PRIVATE_EXPORTS, OWNER, RETRY_DIR, load_crm_environment, pause_for_login
from resource_guard import check_capacity

HERE = Path(__file__).resolve().parent
BATCH = 20
MAX_BATCHES = 6
EXPORT_TIMEOUT = 205
RESERVE = EXPORT_TIMEOUT + 45


async def acquire_writer(lock, deadline):
    stop = min(time.monotonic() + 180, deadline - RESERVE)
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            remaining = stop - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('分销补查等待写锁超时')
            print('其他补查进行中，等待写锁', flush=True)
            await asyncio.sleep(min(15, remaining))


async def record_failure(factory):
    from app.modules.notification.service import notify_roles
    marker = RETRY_DIR / 'pricing-failures'
    if not marker.exists():
        marker.write_text('1')
    elif marker.read_text() == '1':
        async with factory.begin() as session:
            await notify_roles(session, role_codes=['admin'], type_='system_alert',
                               title='聚水潭分销补查连续失败',
                               content='分销补查连续两轮未完成，请检查任务日志、写锁及网页登录状态。')
        marker.write_text('notified')


def export(keys):
    check_capacity(browser=True)
    if (RETRY_DIR / 'login-required').exists():
        raise RuntimeError('等待恢复网页登录')
    result = subprocess.run(['runuser','-u',OWNER,'--','env','HOME=/var/lib/crm-jst-browser',
                             '/usr/bin/node', str(HERE/'export.cjs'), '--pricing', *map(str, keys)],
                            text=True, capture_output=True, timeout=EXPORT_TIMEOUT)
    if result.returncode:
        if '登录已失效' in result.stderr or '短信验证' in result.stderr:
            raise PermissionError('登录需要验证')
        if '冷却' in result.stderr:
            raise RuntimeError('导出冷却，下轮继续')
        raise RuntimeError('聚水潭核价导出未通过检查')
    data = json.loads(result.stdout)
    path = Path(data['target']).resolve(strict=True)
    if path.parent != PRIVATE_EXPORTS or path.suffix != '.xlsx' or not path.is_file():
        raise ValueError('核价文件路径不符')
    return path, data['estimates']


async def refresh(factory, dry, deadline):
    from sqlalchemy import text
    from app.modules.order.distribution_evidence import ingest
    # Rotate failed batches so one incomplete order cannot block the entire queue.
    cursor = RETRY_DIR/'pricing-position.json'
    state = json.loads(cursor.read_text()) if cursor.exists() else {}
    now = int(time.time())
    state = {key:until for key,until in state.items() if until>now}
    async with factory() as session:
        ids = list(await session.scalars(text("""
            SELECT s.o_id FROM jst_shipments s
            LEFT JOIN jst_orders o ON o.order_id=s.o_id
            WHERE s.status='Confirmed' AND s.io_date IS NOT NULL AND s.o_id>0
              AND s.order_type LIKE '%供销Plus%' AND s.order_type NOT SIMILAR TO '%(补发|换货|退货)%'
              AND o.q_original_order_id IS NULL
              AND coalesce(o.q_status,'') NOT IN ('Cancelled','SentCancelled','Delete','Merged')
              AND EXISTS (SELECT 1 FROM jst_shipment_items i WHERE i.shipment_id=s.id
                          AND coalesce(i.name,'') NOT LIKE '【日发快递费】%')
              AND NOT EXISTS (SELECT 1 FROM external_records e WHERE e.system_type='jushuitan'
                  AND e.shop_id='*' AND e.object_type='supply_price_export' AND e.dedupe_key=s.o_id::text)
              AND (o.order_id IS NOT NULL OR EXISTS (SELECT 1 FROM external_records p
                  WHERE p.system_type='jushuitan' AND p.object_type='supply_order_paid_export'
                  AND p.shop_id='*' AND p.dedupe_key=s.o_id::text AND p.currency='CNY'))
            GROUP BY s.o_id HAVING count(*)=1
            ORDER BY bool_or(o.order_id IS NULL) DESC, max(s.io_date) DESC, s.o_id DESC
        """)))
    ready = [i for i in ids if str(i) not in state]
    print('待导出',len(ids),'冷却中',len(ids)-len(ready), flush=True)
    limit = min(len(ready), BATCH * (1 if dry else MAX_BATCHES))
    for pos in range(0, limit, BATCH):
        if time.monotonic() + RESERVE >= deadline:
            if not pos:
                raise TimeoutError('距离下一轮核对时间不足')
            print('剩余时间不足，未开始的批次留到下轮', flush=True)
            break
        keys = ready[pos:pos+BATCH]
        if not dry:
            state.update({str(k):now+86400 for k in keys})
            tmp = cursor.with_suffix('.tmp')
            tmp.write_text(json.dumps(state))
            os.replace(tmp,cursor)
        try:
            path, estimates = await asyncio.to_thread(export,keys)
        except PermissionError:
            if not dry:
                await pause_for_login(RETRY_DIR, factory)
            raise
        try:
            async with factory() as session:
                if dry:
                    await session.execute(text('SET TRANSACTION READ ONLY'))
                saved = await ingest(session,path,keys,estimates,dry=dry)
                if dry:
                    await session.rollback()
                else:
                    await session.commit()
            print('只读核验' if dry else '已保存',len(saved),'本批',len(keys),'利润明细',len(estimates),flush=True)
            if not saved:
                raise ValueError('没有通过核验的订单')
        finally:
            path.unlink(missing_ok=True)
        if pos+BATCH < limit:
            await asyncio.sleep(5)


async def main():
    from app.core.database import SessionLocal, engine
    from app.main import app  # register ORM models
    dry = Path('/proc/self/cgroup').read_text().strip().endswith('/crm-jst-pricing-probe.service')
    deadline = time.monotonic() + min(675, 1800 - time.time() % 1800 - 30)
    try:
        # A timer reload can trigger a late start outside the export window.
        # Do not touch the queue or failure streak when no batch can fit.
        if time.monotonic() + RESERVE >= deadline:
            print('本轮启动过晚，保留队列至下次定时补查', flush=True)
            return
        with (RETRY_DIR/'writer.lock').open('a') as lock:
            await acquire_writer(lock, deadline)
            await refresh(SessionLocal, dry, deadline)
        if not dry:
            (RETRY_DIR / 'pricing-failures').unlink(missing_ok=True)
    except Exception:
        if not dry:
            await record_failure(SessionLocal)
        raise
    finally:
        await engine.dispose()


if __name__=='__main__':
    load_crm_environment()
    asyncio.run(main())
