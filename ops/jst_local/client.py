"""Mac worker: one session, no incoming port, one verified result per request."""
from datetime import datetime, timezone, timedelta
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time

from collect import Collector

BASE = Path(__file__).resolve().parent
NODE = '/opt/homebrew/bin/node'
ZONE = timezone(timedelta(hours=8))



def allowed():
    t=datetime.now(ZONE)
    return t.weekday()<6 and 540 <= t.hour*60+t.minute < 1110


def log(*fields):
    print(datetime.now(ZONE).isoformat(timespec='seconds'),*fields,flush=True)


def command(probe=False):
    config=json.loads((BASE/'connection.json').read_text())
    host=config['host']
    key=Path(config['identity'])
    if not re.fullmatch(r'[A-Za-z0-9_]+@[A-Za-z0-9.-]+',host) or not key.is_absolute():
        raise ValueError('connection')
    if not probe and key!=BASE/'upload_ed25519':
        raise ValueError('scheduled jobs require their own restricted connection')
    return ['/usr/bin/ssh','-F','/dev/null','-T','-o','BatchMode=yes','-o','IdentitiesOnly=yes',
            '-o','IdentityAgent=none','-o','ControlMaster=no','-o','ControlPath=none',
            '-o','ClearAllForwardings=yes','-o','ForwardAgent=no','-o','ConnectTimeout=10',
            '-o','ServerAliveInterval=20','-o','ServerAliveCountMax=3',
            '-o','StrictHostKeyChecking=yes','-i',str(key),host,
            '/usr/bin/python3 -B /opt/crm-jst-local/'+('proof.py' if probe else 'dispatch.py')]


def connect_status(channel):
    code=channel.wait(timeout=5)
    if not code:
        log('disconnected')
        return
    message=channel.stderr.read(4096).lower()
    for keyword,reason in [(b'operation not permitted','file-access'),(b'bad permissions','file-mode'),
            (b'host key verification','host-verification'),(b'permission denied','connection-denied'),
            (b'timed out','connection-timeout'),(b'blockingioerror','busy'),(b'not found','not-found')]:
        if keyword in message:
            log('channel',code,reason)
            return
    log('channel',code,'unavailable')


def run(probe=False):
    if not allowed() or (BASE/'paused').exists():
        return
    os.umask(0o077)
    with (BASE/'worker.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            log('busy')
            return
        if not (BASE/'quiet.cjs').is_file() or not (BASE/'quiet-profile').is_dir():
            log('login-required')
            return
        worker=Collector(BASE,NODE)
        with subprocess.Popen(command(probe),
                   stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE) as channel:
            try:
                while allowed() and not (BASE/"paused").exists():
                    line=channel.stdout.readline(262144)
                    if not line:
                        connect_status(channel)
                        if channel.returncode:
                            raise RuntimeError('channel')
                        break
                    if not line.endswith(b'\n'):
                        raise ValueError('invalid frame')
                    request=json.loads(line)
                    if 'event' in request:
                        event=request['event']
                        only=[event.get(k,'') for k in ('job','phase','code')]
                        log(*(v for v in only if re.fullmatch('[a-z0-9-]{1,25}',str(v))))
                        continue
                    if not allowed() or (BASE/"paused").exists():
                        break
                    start=time.monotonic()
                    result=worker.process(request)
                    label=request.get('script','')
                    if re.fullmatch('[a-z_]{1,40}\\.cjs',label):
                        error=result['err']
                        log(label,result['code'],error if re.fullmatch('[A-Z_]{1,45}',error) else '-',int(time.monotonic()-start))
                    pause=result['err'] in ('CRM_INTERVENTION','CRM_COMPANY_MISMATCH',
                        'CRM_LOGIN_REQUIRED','要求短信验证，暂停自动导出')
                    if pause:
                        (BASE/'paused').write_text(result['err'])
                    channel.stdin.write(json.dumps(result,ensure_ascii=False,separators=(',',':')).encode()+b'\n')
                    channel.stdin.flush()
                    if pause:
                        break
            finally:
                worker.close()
                channel.terminate()


if __name__=='__main__':
    signal.signal(signal.SIGTERM,lambda *_:sys.exit(0))
    try:
        run(sys.argv[1:]==['--probe'])
    except Exception as exc:
        log('stopped',type(exc).__name__)
        sys.exit(1)
