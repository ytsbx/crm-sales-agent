"""Opt-in systemd mounts. Originals and CRM application files stay untouched."""
import argparse
import fcntl
import hashlib
import re
from pathlib import Path
import os
import subprocess
import time

from dispatch import ROOT, STATE, SOCK, MARK, DIR, save, status, MINUTES, now

APP = Path('/opt/crm-sales-agent/app/backend')
HOME = Path('/opt/crm-jst-browser-login')
FREIGHT = Path('/opt/crm-jst-freight')
SYSTEM = Path('/etc/systemd/system')
HISTORY = 'crm-jst-profit-backfill.service'
TIMERS = ['crm-jst-'+n+'.timer' for n in (*MINUTES,'paid-probe') if n!='profit-backfill']
DYNAMIC = ['supply-read-', 'order-web-read-']


def patch(source,changes):
    for before,after in changes:
        if source.count(before)!=1:
            raise ValueError('采集版本变化，停止切换')
        source=source.replace(before,after)
    compile(source,'local-job','exec')
    return source


def retry_files():
    # Keep the existing alerts. Only the Mac should schedule a retry. The
    # previous server timer could wake a second job during an active batch.
    original=HOME/'job_report.py'
    guarded=DIR/'mac-job-report.py'
    source=patch(original.read_text(),[
        ("if ok or (RETRY_DIR / 'login-required').exists():",
         "if ok or (RETRY_DIR / 'login-required').exists() or os.path.isfile('/opt/crm-jst-local/enabled'):")])
    content='[Service]\nBindReadOnlyPaths='+str(guarded)+':'+str(original)+'\n'
    return {guarded:source, **{SYSTEM/('crm-jst-'+n+'.service.d')/'91-mac-retry.conf':content
                          for n in ('paid-export','profit','profit-source')}}


def split_files():
    # Both paid jobs invoke web_hints. Allow the dedicated export to finish
    # before the server times out. Never replace the original importer.
    original=HOME/'split_recovery.py'
    target=DIR/'mac-split-recovery.py'
    source=patch(original.read_text(),[
        ('text=True, capture_output=True, timeout=100,',
         'text=True, capture_output=True, timeout=175,')])
    binding=f'[Service]\nBindReadOnlyPaths={target}:{original}\n'
    return {target:source, **{SYSTEM/f'crm-jst-{job}.service.d'/'92-mac-split.conf':binding
                              for job in ('paid-export','paid-hourly')}}


def adapt():
    """Adjust collection hours and job budgets. Preserve deployed validation."""
    return {
      HOME/'run.py': [('if now.hour not in (0, 1, 3, 4, 5):','if now.weekday() == 6 or not 9 <= now.hour <= 14:'),
       ('if ids and time.monotonic() + 105 < started + budget:', 'if ids and time.monotonic() + 180 < started + budget:'),
       ('supply_window(today, settings.jst_shipment_lookback_days, args.through))',
        '''supply_window(today, settings.jst_shipment_lookback_days, args.through))
        if not args.hourly and not (readonly or args.plan or args.through):
            state=json.loads((RETRY_DIR/'edge-work.json').read_text())
            due=date.fromisoformat(state['paid-export']['pending'])
            if not date.fromisoformat(state['installed']) <= due <= today or settings.jst_shipment_lookback_days != state['lookback']:
                raise ValueError('采集日期或回看窗口有变化')
            lower, end=supply_window(due,settings.jst_shipment_lookback_days)''')],
      HOME/'pricing/pricing.py': [
        ('hour in (0, 1, 3, 4, 5, 6)','hour in (9, 10, 11, 12, 13, 14, 15)'),
        ('catch_up=hour == 6','catch_up=hour == 15')],
      HOME/'profit/profit_backfill.py': [('until = time.monotonic() + 12 * 3600','until = time.monotonic() + 400')],
      FREIGHT/'run.py': [
       ('from jst_freight_report import check_night_window, parse_page',
        '''from jst_freight_report import parse_page
from datetime import date
def check_night_window():
    from app.core.timebase import now_business
    t = now_business()
    if t.weekday()==6 or not 540 <= t.hour*60+t.minute < 1110:
        raise RuntimeError("超出本地账单工作时段")'''),
       ('from app.modules.order.jst_freight import BILL_DAYS, sync_freight_bills',
        'from app.modules.order.jst_freight import BILL_DAYS, bill_windows, _sync_window'),
       ('today = today_business()', '''state=json.loads(Path("/var/lib/crm-jst-paid-retry/edge-work.json").read_text())
    today = date.fromisoformat(state["freight"]["pending"])
    if today > today_business():
        raise ValueError("账单日期异常")'''),
       ('await sync_freight_bills(reader=partial(read_server, include_report=True))',
        '''for lower,upper in bill_windows(date.fromisoformat(settings.jst_freight_start),today):
                await _sync_window(lower,upper,partial(read_server,include_report=True))''')]
    }


def files():
    files={}
    mount={}
    for i,(path,changes) in enumerate(adapt().items()):
        original=path.read_text()
        dest=DIR/('window-'+str(i)+'.py')
        files[dest]=patch(original,changes)
        mount[path]=dest
    scripts=[HOME/(x+'.cjs') for x in ('export','outbound_cost','pending_scope','sales_report','split_logs',
        'refund_scope','prices/supply_prices','pricing/export','profit/profit_fetch','profit/supply_profit',
        'profit-source/profit_fetch','profit-source/supply_profit')]
    scripts += [FREIGHT/'report.cjs',APP/'app/modules/order/jst_order_web_browser.cjs',
                APP/'app/modules/order/jst_supply_browser.cjs']
    mount.update({p:DIR/'proxy.cjs' for p in scripts})
    for target in mount:
        if not target.is_file() or target.is_symlink():
            raise ValueError('invalid original '+str(target))
    files[DIR/'sources.sha256']=''.join(hashlib.sha256(p.read_bytes()).hexdigest()+'  '+str(p)+'\n' for p in mount)
    prefix='''[Service]
Environment=PYTHONDONTWRITEBYTECODE=1
InaccessiblePaths=-/opt/google/chrome -/var/lib/crm-jst-browser/profile
'''
    # Service-private mounts cover only web jobs, not the CRM app/API or anything on disk.
    for name in [*MINUTES,*DYNAMIC,'paid-probe']:
        dest=SYSTEM/('crm-jst-'+name+'.service.d')/'90-mac-collection.conf'
        # Dynamic API fallbacks get the proxy even offline. It returns the
        # existing browser-busy signal, so the caller can defer its batch.
        guard='' if name in DYNAMIC else '[Unit]\nConditionPathExists='+str(SOCK)+'\n'
        signal='ExecStartPost=/usr/bin/touch /var/lib/crm-jst-paid-retry/edge-success-%n\n' if name in MINUTES else ''
        # Billing can request two consecutive complete monthly reports. Each
        # reader is bounded to 40 minutes. Leave time to validate and reconcile.
        limit=f'TimeoutStartSec={MINUTES[name]}min\n' if name in ('profit-source','freight') else ''
        files[dest]=guard+prefix+signal+limit+''.join('BindReadOnlyPaths='+str(src)+':'+str(dst)+'\n'
                                    for dst,src in mount.items())
    files[SYSTEM/HISTORY]=f'''[Unit]
Description=October 2026 authorized evidence catch-up using Mac
After=crm-sales.service
[Service]
Type=oneshot
WorkingDirectory={APP}
ExecStart={APP}/.venv/bin/python {HOME}/profit/profit_backfill.py 2026-10-01 2026-10-31 --limit 1600
MemoryMax=3G
MemoryHigh=2G
MemorySwapMax=0
CPUQuota=90%
Nice=10
TasksMax=256
TimeoutStartSec=10min
TimeoutStopSec=15
UMask=0077
'''
    files.update(retry_files())
    files.update(split_files())
    return files


def write(p,content):
    p.parent.mkdir(mode=0o755,exist_ok=True)
    if p.is_symlink() or (p.exists() and p.read_text()!=content):
        raise FileExistsError(p)
    if not p.exists():
        with p.open('x') as f:
            f.write(content)
        os.chmod(p,0o644)


def ctl(*args):
    subprocess.run(['systemctl',*args],check=True,timeout=40)


def preflight():
    if not MARK.exists() or SOCK.exists() or (HOME/'profile/SingletonLock').is_symlink():
        raise RuntimeError('网页任务尚未暂停')
    if (Path('/var/lib/crm-jst-browser/profile/SingletonLock')).is_symlink():
        raise RuntimeError('原浏览器使用中')
    for name in MINUTES:
        if name!='profit-backfill' and status(name)['ActiveState'] not in ('failed','inactive'):
            raise RuntimeError('任务使用中')
    subprocess.run(['/usr/bin/node','--check',str(DIR/'proxy.cjs')],check=True)


def verify():
    for name in MINUTES:
        unit='crm-jst-'+name+'.service'
        mounts=subprocess.check_output(['systemctl','show',unit,'-p','BindReadOnlyPaths','--value'],text=True)
        if mounts.count(str(DIR/'proxy.cjs'))!=15:
            raise RuntimeError('mount '+name)
    # Real transient units must receive the same overrides as installed services.
    for prefix in DYNAMIC:
        name='crm-jst-'+prefix+'0-'+str(time.time_ns())
        # Even disconnected, none of the CRM web helpers can start Chrome.
        subprocess.run(['systemd-run','--unit='+name,'--wait','--collect','--quiet',
                        '/usr/bin/cmp','-s',str(DIR/'proxy.cjs'),
                        str(APP/'app/modules/order'/('jst_'+prefix[:-6].replace('-','_')+'_browser.cjs'))],
                        check=True,timeout=15)


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('action',choices=['check','stage','activate','undo-stage'])
    mode=parser.parse_args().action
    preflight()
    with (ROOT/'writer.lock').open() as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        planned=files()
        if mode=='undo-stage':
            if (DIR/'enabled').exists():
                raise RuntimeError('采集已启用，禁止直接删除配置')
            for p,content in planned.items():
                if p.is_file() and not p.is_symlink() and p.read_text()==content:
                    p.unlink()
            ctl('daemon-reload')
            return
        for name in TIMERS:
            if subprocess.check_output(['systemctl','is-enabled',name],text=True).strip()!='enabled':
                raise RuntimeError('原定时器状态已变')
        if mode=='check':
            print('prepared',len(planned))
            return
        if mode=='stage':
            created=[]
            try:
                for p,content in planned.items():
                    exists=p.exists()
                    write(p,content)
                    if not exists:
                        created.append(p)
                ctl('daemon-reload')
                verify()
            except BaseException:
                for p in created:
                    if p.is_file() and not p.is_symlink() and p.read_text()==planned[p]:
                        p.unlink()
                ctl('daemon-reload')
                raise
            print('web-only mount checks passed')
            return
        if any(not p.is_file() or p.read_text()!=v for p,v in planned.items()):
            raise ValueError('deployed script changed')
        verify()
        try:
            ctl('disable','--now',*TIMERS)
            if not STATE.exists():
                lookback=re.findall(r'^JST_SHIPMENT_LOOKBACK_DAYS=([1-7])$',(APP/'.env').read_text(),re.M)
                if len(lookback)!=1:
                    raise RuntimeError('需核实出库回看窗口')
                save({'installed':now().date().isoformat(),'lookback':int(lookback[0]),
                      'freight':{'attempt':int(time.time())}})
            (DIR/'enabled').touch(mode=0o600)
            MARK.rename(ROOT/('login-required.server-'+str(int(time.time()))))
        except BaseException:
            (DIR/'enabled').unlink(missing_ok=True)
            ctl('enable','--now',*TIMERS)
            raise
        print('mac workflow enabled, original retry queue retained')


if __name__=='__main__':
    main()
