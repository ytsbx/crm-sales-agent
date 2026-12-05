import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tarfile
import time
from urllib.parse import urlsplit, unquote

root = Path('/opt/crm-sales-agent')
app = root / 'app'
os.umask(0o077)
with (root / '.release.lock').open('a') as lock:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    dest = root / 'backup' / ('reconcile-' + time.strftime('%Y%m%d-%H%M%S'))
    dest.mkdir(mode=0o700)
    paths = ['backend/app', 'backend/alembic', 'backend/alembic.ini',
             'backend/requirements.txt', 'backend/requirements.lock.txt',
             'frontend/src', 'frontend/package.json', 'frontend/pnpm-lock.yaml',
             'web-dist', 'DEPLOYED_COMMIT', 'WEB_DEPLOYED_COMMIT', 'RELEASE.json']
    with tarfile.open(dest / 'source-and-web.tar.gz', 'w:gz') as archive:
        for name in paths:
            archive.add(app / name, arcname=name)
    script = 'from app.core.config import settings; print(settings.database_url)'
    raw = subprocess.check_output([str(app/'backend/.venv/bin/python'), '-c', script], cwd=app/'backend', text=True).strip()
    url = urlsplit(raw.replace('postgresql+asyncpg://', 'postgresql://', 1))
    env = os.environ.copy()
    env.update({'PGHOST': url.hostname or '127.0.0.1', 'PGPORT': str(url.port or 5432),
                'PGUSER': unquote(url.username or ''), 'PGPASSWORD': unquote(url.password or ''),
                'PGDATABASE': unquote(url.path.lstrip('/'))})
    docker_env = []
    for key in ['PGHOST', 'PGPORT', 'PGUSER', 'PGPASSWORD', 'PGDATABASE']:
        docker_env.extend(['--env', key])
    # The host client is v14; use the matching v18 client in the CRM DB container.
    # The container reaches its own server on the default internal TCP port.
    env.update({'PGHOST': '127.0.0.1', 'PGPORT': '5432'})
    with (dest/'database.dump').open('wb') as stream:
        subprocess.run(['docker','exec',*docker_env,'crm-sales-db','pg_dump','--format=custom'], env=env, check=True, timeout=300, stdout=stream)
    with (dest/'database.dump').open('rb') as stream:
        subprocess.run(['docker','exec','-i','crm-sales-db','pg_restore','--list'], stdin=stream, check=True, stdout=subprocess.DEVNULL)
    hashes = {}
    for name in paths:
        p = app/name
        for f in ([p] if p.is_file() else p.rglob('*')):
            if f.is_file() and '__pycache__' not in f.parts and f.suffix != '.pyc':
                hashes[str(f.relative_to(app))] = hashlib.sha256(f.read_bytes()).hexdigest()
    (dest/'live-hashes.json').write_text(json.dumps(hashes, indent=2))
    report = {'backup': str(dest), 'database_dump_bytes': (dest/'database.dump').stat().st_size,
              'code_archive_bytes': (dest/'source-and-web.tar.gz').stat().st_size,
              'database_archive_readable': True, 'service_active': subprocess.check_output(['systemctl','is-active','crm-sales.service'],text=True).strip()}
    (dest/'backup-result.json').write_text(json.dumps(report, indent=2))
    print(json.dumps(report))
