"""Daily CRM import outcome. Called by systemd ExecStopPost, never reruns an upload."""
import asyncio
import os

import subprocess
import sys

LABELS = {
    "crm-jst-profit": "供销利润核对",
    "crm-jst-profit-source": "利润来源核对",
    "crm-jst-paid-export": "供销金额补查",
}


def event(unit, ok, notified):
    label = LABELS[unit]
    if (ok and not notified) or (not ok and notified):
        return None
    if ok:
        return label + "已恢复", "任务已正常完成。缺少原始凭证的订单仍按原规则待核。"
    return label + "未完成", "已核实的数据已保留。部分订单仍待核对，请勿重复录入。"


async def report(unit, ok):
    from run import load_crm_environment, RETRY_DIR
    load_crm_environment()
    from app.main import app
    from app.core.database import SessionLocal, engine
    from app.modules.notification.service import notify_roles
    from app.core.timebase import today_business
    marker = RETRY_DIR / (unit + ".alert")
    message = event(unit, ok, marker.exists())
    try:
        if message:
            async with SessionLocal.begin() as db:
                count = await notify_roles(db, role_codes=["admin"], type_="system_alert",
                                           title=message[0], content=message[1])
                if count != 1:
                    raise RuntimeError("请核实技术提醒接收账号及通知配置")
            if ok:
                marker.unlink(missing_ok=True)
            else:
                marker.touch(mode=0o600)
    finally:
        await engine.dispose()
    # At most one delayed check per business day. Respect the upstream login pause.
    if ok or (RETRY_DIR / 'login-required').exists():
        return
    stamp = RETRY_DIR / (unit + ".last-retry")
    day = str(today_business())
    if stamp.exists() and stamp.read_text().strip() == day:
        return
    subprocess.run(["systemd-run", "--on-active=47min", "--collect",
                    "--unit=" + unit + "-retry-" + day,
                    "/usr/bin/systemctl", "start", "--no-block", unit + ".service"], check=True)
    stamp.write_text(day)


if __name__ == "__main__":
    asyncio.run(report(sys.argv[1], os.environ["SERVICE_RESULT"] == "success"))
