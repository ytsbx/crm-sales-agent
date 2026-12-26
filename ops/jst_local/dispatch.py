"""CRM side of an outbound Mac SSH session. No TCP listener and no browser."""
import contextlib
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import pwd
import re
import select
import signal
import socket
import stat
import struct
import subprocess
import sys
import time

from clockwork import BEIJING, MINUTES, choose

ROOT = Path('/var/lib/crm-jst-paid-retry')
STATE = ROOT/'edge-work.json'
SOCK = Path('/run/crm-jst-local.sock')
MARK = ROOT/'login-required'
DIR = Path('/opt/crm-jst-local')
UNITS = ['crm-jst-'+name+'.service' for name in MINUTES]
MAX = 100 * 1024**2
PAUSE = ('CRM_LOGIN_REQUIRED','CRM_COMPANY_MISMATCH','CRM_INTERVENTION',
         'CRM_EDGE_OFFLINE','CRM_DOCUMENT_CHANGED','CRM_OFF_HOURS','CRM_PROFILE_BUSY',
         '要求短信验证，暂停自动导出','登录已失效','聚水潭登录已失效，请人工登录',
         'disconnected','outside')


def window(now):
    return now.weekday() < 6 and 540 <= now.hour*60 + now.minute < 1110


def now():
    return datetime.now(BEIJING)


def save(state):
    tmp = STATE.with_suffix('.tmp')
    with tmp.open('w', encoding='utf8') as f:
        json.dump(state, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, STATE)


def report(**event):
    print(json.dumps({'event':event},separators=(',',':')), flush=True)


def status(name):
    assert name in MINUTES
    s = subprocess.check_output(['systemctl','show','crm-jst-'+name+'.service',
        '--property=ActiveState,Result,InvocationID,ExecMainStatus,ExecMainStartTimestampMonotonic',
        '--all','--no-pager'], text=True,timeout=10)
    return dict(line.split('=',1) for line in s.splitlines())


def success_file(name):
    if name not in MINUTES:
        raise ValueError('unknown job')
    return ROOT/('edge-success-crm-jst-'+name+'.service')


def succeeded(name):
    # systemd may unload a finished oneshot before the next poll. Only its
    # ExecStartPost marker survives that transition, including across reconnects.
    try:
        info = success_file(name).lstat()
    except FileNotFoundError:
        return False
    return (stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
            and info.st_nlink == 1 and not info.st_mode & 0o022)


def start(name, slot, state):
    old = status(name)
    if old['ActiveState'] not in ('inactive','failed'):
        raise RuntimeError('existing job')
    success_file(name).unlink(missing_ok=True)
    item = state.setdefault(name,{})
    item.update(pending=slot, attempt=int(time.time()), before=old['ExecMainStartTimestampMonotonic'])
    save(state)
    subprocess.run(['systemctl','start','--no-block','crm-jst-'+name+'.service'],
                   check=True,timeout=12,stdout=subprocess.DEVNULL)
    report(job=name,slot=slot,phase='started')


def finish(name, state):
    item = state[name]
    s = status(name)
    if s['ActiveState'] not in ('inactive','failed'):
        return False
    marker = succeeded(name)
    if not marker and item['before']==s['ExecMainStartTimestampMonotonic'] and time.time()-item['attempt']<15:
        return False
    ok = (s['ActiveState']=='inactive' and s['Result']=='success' and
          s['ExecMainStatus']=='0' and marker
          and not item.get('incomplete'))
    if (name=='profit-backfill' and s['ExecMainStatus']=='3' and s['Result']=='exit-code'
            and s['ActiveState']=='failed' and not item.get('incomplete') and not marker
            and s['ExecMainStartTimestampMonotonic']!=item['before']):
        # Continue at the next free ten-minute slot. Keep pending until full success.
        item['failed'] = 0
    elif ok:
        item['done'] = item.pop('pending')
        item['failed'] = 0
    else:
        item['failed'] = int(time.time())
    item.pop('before')
    item.pop('incomplete',None)
    save(state)
    report(job=name,phase='done' if ok else 'pending',code=s['ExecMainStatus'])
    return True


@contextlib.contextmanager
def deadline(seconds):
    """Single-process Linux dispatcher. Bound the whole frame, including partial I/O."""
    def expired(*_):
        raise TimeoutError('frame timeout')
    previous = signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def exchange(req, line, worker_in, worker_out):
    seconds = {'feed':123, 'close':10}.get(req['op'], 2390 if req['script']=='report.cjs' else 299)
    with deadline(seconds):
        worker_out.write(line)
        worker_out.flush()
        response = worker_in.readline(MAX+1)
    if len(response)>MAX or not response.endswith(b'\n'):
        raise EOFError('truncated response')
    result = json.loads(response)
    if (not isinstance(result,dict) or result.get('id')!=req['id']
            or type(result.get('code')) is not int or not 0<=result['code']<=255
            or not isinstance(result.get('err'),str) or not isinstance(result.get('out'),str)):
        raise ValueError('wrong batch')
    return result, response


def serve(conn, worker_in, worker_out):
    """Peer uid and socket mode restrict requests. One proxy per connection."""
    active = None
    try:
        with conn.makefile('rb') as stream:
            while window(now()):
                try:
                    with deadline(180):
                        line = stream.readline(256*1024)
                except ConnectionResetError:
                    if active is None:
                        raise
                    return None
                if not line:
                    if active is None:
                        raise EOFError('no request')
                    return None
                if not line.endswith(b'\n'):
                    raise ValueError('frame')
                req = json.loads(line)
                if (not isinstance(req,dict) or set(req)!={'id','script','args','op','input'}
                        or not isinstance(req['id'],str) or not re.fullmatch('[0-9a-f]{32}',req['id'])
                        or (active is not None and (active!=req['id'] or req['op']=='run'))
                        or req['op'] not in (('feed','close') if req['script']=='profit_fetch.cjs' else ('run',))):
                    raise ValueError('invalid request')
                # A failed exchange invalidates the SSH stream. Never send a second
                # request on it; the Mac worker closes its child on disconnect.
                active = None
                result,response = exchange(req,line,worker_in,worker_out)
                if req['op']=='feed' and not result['code']:
                    active = req['id']
                conn.sendall(response)
                if result['code']:
                    return result['err'] or 'failed'
                if active is None:
                    return None
        return 'outside'
    finally:
        if active is not None:
            # profit_backfill may terminate its proxy after a successful batch
            # instead of closing stdin. Release this worker before the next job.
            close = dict(id=active,script='profit_fetch.cjs',args=[],op='close',input='')
            result,_ = exchange(close,json.dumps(close).encode()+b'\n',worker_in,worker_out)
            if result['code']:
                raise ConnectionError('worker close failed')


def loop(server,uid,state):
    running = next((n for n in MINUTES if 'before' in state.get(n,{})),None)
    last_check=0
    while window(now()):
        ready=select.select([server,sys.stdin.buffer],[],[],2)[0]
        if sys.stdin.buffer in ready:
            # Mac closed or a reply arrived out of order. Do not replay an export.
            if running and not succeeded(running):
                state[running]['incomplete']=True
                save(state)
            return
        if server in ready:
            conn,_ = server.accept()
            with conn:
                peer=struct.unpack('3i',conn.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))
                if peer[1]!=uid:
                    continue
                conn.settimeout(180)
                try:
                    problem=serve(conn,sys.stdin.buffer,sys.stdout.buffer)
                except (OSError,EOFError,ValueError,RecursionError):
                    problem='disconnected'
                if problem in PAUSE:
                    if running:
                        state[running]['incomplete']=True
                        save(state)
                    with contextlib.suppress(BrokenPipeError):
                        report(phase='paused')
                    return
        if time.monotonic()-last_check < 4:
            continue
        last_check = time.monotonic()
        if running and finish(running,state):
            running = None
        if MARK.exists():
            report(phase='login')
            return
        if running is None:
            due=choose(now(),state)
            if due:
                running,slot=due
                start(running,slot,state)


def main():
    os.umask(0o077)
    if not window(now()) or not (DIR/'enabled').is_file():
        return
    with (ROOT/'mac-control.lock').open('a') as control:
        fcntl.flock(control,fcntl.LOCK_EX | fcntl.LOCK_NB)
        state=json.loads(STATE.read_text())
        uid=pwd.getpwnam('crm-jst-browser').pw_uid
        if SOCK.exists():
            if not SOCK.is_socket() or SOCK.is_symlink():
                raise ValueError('socket path')
            SOCK.unlink()
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(str(SOCK))
            os.chown(SOCK,uid,-1)
            server.listen(3)
            try:
                report(phase='connected')
                loop(server,uid,state)
            finally:
                with contextlib.suppress(FileNotFoundError):
                    SOCK.unlink()


if __name__=='__main__':
    main()
