#!/usr/bin/env python3
"""Build a single-commit release; check/apply it on the existing CRM host.

Standard library only. See RELEASE.md. Production is never changed without --apply.
"""
import argparse
import ast
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request


ROOT = Path('/opt/crm-sales-agent')
SERVICE = 'crm-sales.service'
PUBLIC = 'https://crm.mandla.cn'
HEALTH = 'http://127.0.0.1:8010/health'
GUARDS = ('backend/requirements.txt', 'backend/alembic.ini', 'backend/alembic')
RECORDS = ('DEPLOYED_COMMIT', 'WEB_DEPLOYED_COMMIT', 'RELEASE.json')


def run(*args, **kwargs):
    return subprocess.check_output(args, text=True, **kwargs).strip()


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def files(root):
    result = {}
    for p in sorted(root.rglob('*')):
        if p.is_symlink():
            raise ValueError(f'Symlink refused: {p}')
        if '__pycache__' in p.parts or p.suffix == '.pyc':
            continue
        if p.is_file():
            result[p.relative_to(root).as_posix()] = digest(p)
    return result


def valid_path(name):
    p = PurePosixPath(name)
    if not name or p.is_absolute() or '..' in p.parts or str(p) != name:
        raise ValueError(f'Unsafe archive path: {name!r}')


def unpack(archive, destination):
    # Reject links/devices/duplicates before extracting anything. Never extractall.
    with tarfile.open(archive) as tar:
        seen = set()
        members = tar.getmembers()
        for member in members:
            valid_path(member.name)
            if '__pycache__' in PurePosixPath(member.name).parts or member.name.endswith('.pyc'):
                raise ValueError(f'Bytecode refused: {member.name}')
            if member.name in seen or not (member.isfile() or member.isdir()):
                raise ValueError(f'Unsafe archive member: {member.name}')
            seen.add(member.name)
        for member in members:
            target = destination / member.name
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                target.chmod(0o755)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with tar.extractfile(member) as source, target.open('wb') as out:
                    shutil.copyfileobj(source, out)
                target.chmod(0o644)


def snapshot(repo, ref, target):
    commit = run('git', '-C', str(repo), 'rev-parse', '--verify', ref + '^{commit}')
    archive = target.parent / (target.name + '.tar')
    subprocess.run(['git', '-C', str(repo), 'archive', '--format=tar',
                    '--output', str(archive), commit], check=True)
    target.mkdir()
    unpack(archive, target)
    return commit


def subset(root, paths):
    out = {}
    for name in paths:
        path = root / name
        if path.is_dir():
            out.update({name + '/' + k: v for k, v in files(path).items()})
        else:
            out[name] = digest(path)
    return out


def public_baseline(repo, live, ref):
    """Verify a code-identical snapshot whose private notes are omitted.

    The live SHA remains the deployment baseline. The public commit must
    descend directly from a shared ancestor and retain every non-note blob,
    mode and path (including migrations, jobs, tests and build inputs).
    """
    git = ['git', '-C', str(repo)]
    commit = run(*git, 'rev-parse', '--verify', ref + '^{commit}')
    parents = run(*git, 'show', '-s', '--format=%P', commit).split()
    if len(parents) != 1 or run(*git, 'merge-base', live, commit) != parents[0]:
        raise ValueError('Public snapshot must start at the shared baseline')
    if subprocess.run([*git, 'diff-tree', '--quiet', '-r', parents[0], commit, '--',
                       'docs', 'QUALITY_PROGRESS.md']).returncode:
        raise ValueError('Public snapshot must retain the shared documentation')
    diff = subprocess.check_output([*git, 'diff-tree', '--no-renames', '--no-ext-diff',
                                    '--name-only', '-r', '-z', live, commit])
    for name in diff.split(b'\0'):
        if not name or name == b'QUALITY_PROGRESS.md':
            continue
        if not (name.startswith(b'docs/') and name.endswith(b'.md')):
            raise ValueError('Public snapshot differs from deployed source')
    return commit


def build(args):
    repo = Path(run('git', 'rev-parse', '--show-toplevel'))
    output = Path(args.output).resolve()
    if output.exists():
        raise ValueError('Output already exists; choose a new filename')
    # Worktree changes cannot accidentally be included: all inputs come from git archive.
    with tempfile.TemporaryDirectory(prefix='crm-build-') as tmp:
        base = Path(tmp)
        source, baseline, package = base / 'source', base / 'baseline', base / 'package'
        sha = snapshot(repo, args.ref, source)
        old_sha = snapshot(repo, args.baseline, baseline)
        public = getattr(args, 'public_baseline', None)
        base_commit = public_baseline(repo, old_sha, public) if public else old_sha
        ancestry = subprocess.run(['git', '-C', str(repo), 'merge-base', '--is-ancestor', base_commit, sha])
        if ancestry.returncode:
            raise ValueError('Target does not include the baseline commit; merge/review first')
        target_guards = subset(source, GUARDS)
        baseline_guards = subset(baseline, GUARDS)
        migration_change = target_guards != baseline_guards
        if migration_change and not args.allow_migration_change:
            raise ValueError('Dependency/migration/config files changed; separate review required')
        check_critical_regressions(source, args.test_python)
        install_args = ['pnpm', 'install', '--frozen-lockfile']
        if not args.allow_downloads:
            install_args.append('--offline')
        subprocess.run(install_args,
                       cwd=source / 'frontend', check=True)
        subprocess.run(['pnpm', 'run', 'build'], cwd=source / 'frontend', check=True)
        package.mkdir()
        shutil.copytree(source / 'backend/app', package / 'backend/app',
                        ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
        for name in GUARDS:
            src, dst = source / name, package / name
            if src.is_dir():
                shutil.copytree(src, dst)
            else:
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
        shutil.copytree(source / 'frontend/dist', package / 'web')
        manifest = {
            # schema 2 = 含迁移变更的发布：新包自己的 guards 写入 `guards`，
            # 线上旧版本的 guards 写入 `baseline_guards`（预检按它核对线上文件）。
            'schema': 2 if migration_change else 1,
            'commit': sha, 'baseline_commit': old_sha,
            'built_at_utc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
            'files': files(package), 'baseline_app': files(baseline / 'backend/app'),
            'guards': target_guards,
            'baseline_guards': baseline_guards,
            'migration_change': migration_change,
        }
        (package / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
        # mode=x prevents overwriting an existing release.
        with tarfile.open(output, 'x:gz') as tar:
            for p in sorted(package.rglob('*')):
                tar.add(p, arcname=p.relative_to(package).as_posix(), recursive=False)
    print(json.dumps({'bundle': str(output), 'commit': sha, 'sha256': digest(output)}))


def check_critical_regressions(source, python):
    catalog = json.loads((source / 'ops/deploy/critical_regressions.json').read_text())
    selectors = sorted({test for rule in catalog for test in rule['tests']})
    if not selectors or any(not test.startswith('tests/test_') or '..' in test or
                            not test.split('::')[0].endswith('.py') for test in selectors):
        raise ValueError('Invalid/empty critical regression catalog')
    # These are isolated unit regressions; even an accidental network/database call must fail.
    bootstrap = '''import socket, sys
def deny_connection(*args, **kwargs):
    raise RuntimeError("Release regressions forbid network connections")
socket.socket.connect = deny_connection
import pytest
raise SystemExit(pytest.main(sys.argv[1:]))
'''
    env = os.environ.copy()
    env['DATABASE_URL'] = 'postgresql+asyncpg://audit@127.0.0.1:1/audit_never_connect'
    env['PYTHONPATH'] = str(source / 'backend')
    subprocess.run([python, '-c', bootstrap, '-q', *selectors], cwd=source / 'backend',
                   env=env, check=True)


def verify_package(package):
    manifest = json.loads((package / 'manifest.json').read_text())
    if manifest.get('schema') not in (1, 2):
        raise ValueError('Unsupported manifest schema')
    if manifest['schema'] == 2:
        if manifest.get('migration_change') is not True or 'baseline_guards' not in manifest:
            raise ValueError('Invalid migration manifest')
    for key in ('commit', 'baseline_commit'):
        if not re.fullmatch('[0-9a-f]{40}', manifest[key]):
            raise ValueError('Invalid commit')
    actual = files(package)
    actual.pop('manifest.json')
    if actual != manifest['files']:
        raise ValueError('Package file hash/set mismatch')
    allowed = ('backend/app/', 'backend/alembic/', 'web/')
    for name in actual:
        if name not in GUARDS and not name.startswith(allowed):
            raise ValueError(f'Unexpected payload: {name}')
        if Path(name).name.startswith('.env') or Path(name).name.startswith('._'):
            raise ValueError(f'Forbidden payload: {name}')
    for required in ('backend/app/main.py', 'web/index.html', 'backend/requirements.txt'):
        if required not in actual:
            raise ValueError(f'Missing required file: {required}')
    for p in (package / 'backend/app').rglob('*.py'):
        ast.parse(p.read_bytes(), filename=str(p))
    if subset(package, GUARDS) != manifest['guards']:
        raise ValueError('Package dependency/migration guards differ')
    return manifest


def fetch(url):
    with urllib.request.urlopen(url, timeout=5) as response:
        return response.read()


class Host:
    def __init__(self, root=ROOT):
        self.root = root
        self.app = root / 'app'

    def control(self, action):
        subprocess.run(['systemctl', action, SERVICE], check=True, timeout=60)

    def layout(self):
        workdir = run('systemctl', 'show', SERVICE, '-p', 'WorkingDirectory', '--value')
        command = run('systemctl', 'show', SERVICE, '-p', 'ExecStart', '--value')
        if workdir != str(self.app / 'backend') or str(self.app / 'backend/.venv/bin/') not in command:
            raise ValueError('Unexpected systemd runtime layout')
        if '--port 8010' not in command or '--workers 1' not in command:
            raise ValueError('Unexpected backend port/worker settings')
        nginx = subprocess.check_output(['nginx', '-T'], stderr=subprocess.STDOUT, text=True)
        if not re.search(r'root\s+' + re.escape(str(self.app / 'web-dist')) + r'\s*;', nginx):
            raise ValueError('Expected nginx root not found')
        if run('systemctl', 'is-active', SERVICE) != 'active':
            raise ValueError('Backend is not active before release')
        python = str(self.app / 'backend/.venv/bin/python')
        current = run(python, '-m', 'alembic', 'current', cwd=self.app / 'backend')
        heads = run(python, '-m', 'alembic', 'heads', cwd=self.app / 'backend')
        pattern = r'(?m)^([a-zA-Z0-9_]+)\s+\(head\)'
        if not re.findall(pattern, current) or set(re.findall(pattern, current)) != set(re.findall(pattern, heads)):
            raise ValueError('Database is not at installed migration head; separate review required')

    def healthy(self):
        try:
            data = json.loads(fetch(HEALTH))['data']
            return data['status'] == 'up' and data['database'] == 'ok'
        except (ValueError, KeyError, OSError):
            return False

    def migrate(self):
        """用**新代码目录**里的 alembic 把数据库升到 head。

        只允许在"代码已替换、服务尚未启动"的窗口执行：此时旧进程已停，
        `.env` 未动，数据库连接仍指向原库。alembic 在 PostgreSQL 上以单事务
        跑完整条 upgrade；失败时数据库保持原版本，调用方的回滚只需恢复代码。
        """
        python = str(self.app / 'backend/.venv/bin/python')
        run(python, '-m', 'alembic', 'upgrade', 'head', cwd=self.app / 'backend')

    def wait_health(self):
        for _ in range(30):
            try:
                active = run('systemctl', 'is-active', SERVICE) == 'active'
            except subprocess.CalledProcessError:
                active = False
            if active and self.healthy():
                return
            time.sleep(1)
        raise RuntimeError('Backend health/database check failed')

    def public(self, web):
        index = (web / 'index.html').read_bytes()
        if fetch(PUBLIC + '/?release_check=' + str(time.time_ns())) != index:
            raise ValueError('Public index differs')
        # Check directly referenced entry scripts/styles/favicon, not SPA /health fallback.
        for path in set(re.findall(r'(?:src|href)=["\'](/[^"\']+)["\']', index.decode())):
            relative = path.split('?', 1)[0].lstrip('/')
            valid_path(relative)
            local = web / relative
            if not local.is_file() or fetch(PUBLIC + path) != local.read_bytes():
                raise ValueError(f'Public entry resource differs: {path}')


def expected_live_backend(manifest, preserve_live_hotfixes=()):
    expected = manifest['baseline_app'].copy()
    for name in preserve_live_hotfixes:
        package_digest = manifest['files'].get('backend/app/' + name)
        if not package_digest or package_digest == expected.get(name):
            raise ValueError(f'Preserved hotfix is missing or unchanged in release package: {name}')
        expected[name] = package_digest
    return expected


def check_baseline(manifest, host, preserve_live_hotfixes=()):
    baseline = manifest['baseline_commit']
    for name in RECORDS:
        p = host.app / name
        if p.is_symlink() or not p.is_file():
            raise ValueError(f'Missing/unsafe verified baseline record: {name}')
    if any((host.app / name).read_text().strip() != baseline for name in RECORDS[:2]):
        raise ValueError('Live version differs from package baseline; refusing stale release')
    record = json.loads((host.app / 'RELEASE.json').read_text())
    if record.get('status') != 'verified' or record.get('commit') != baseline:
        raise ValueError('Baseline release record is not verified for this commit')
    recorded = record.get('files', {})
    app_files = {name.removeprefix('backend/app/'): sha for name, sha in recorded.items()
                 if name.startswith('backend/app/')}
    web_files = {name.removeprefix('web/'): sha for name, sha in recorded.items()
                 if name.startswith('web/')}
    if app_files != manifest['baseline_app'] or 'index.html' not in web_files:
        raise ValueError('Baseline release record does not describe the expected backend/frontend')
    if files(host.app / 'backend/app') != expected_live_backend(manifest, preserve_live_hotfixes):
        raise ValueError('Live backend differs from baseline; refusing unknown overwrite')
    live_web = files(host.app / 'web-dist')
    if any(live_web.get(name) != sha for name, sha in web_files.items()):
        raise ValueError('Live frontend differs from verified baseline; refusing unknown overwrite')
    if subset(host.app, GUARDS) != manifest.get('baseline_guards', manifest['guards']):
        raise ValueError('Live dependency/migration/config differs; separate review required')


def preflight(package, manifest, host, preserve_live_hotfixes=()):
    host.layout()
    for path in (host.app, host.app / 'backend', host.app / 'backend/app', host.app / 'web-dist'):
        if path.is_symlink() or not path.is_dir():
            raise ValueError(f'Unexpected/symlinked live path: {path}')
    if (host.root / 'backup').is_symlink():
        raise ValueError('Symlinked backup directory refused')
    check_baseline(manifest, host, preserve_live_hotfixes)
    if not host.healthy():
        raise ValueError('Backend/database unhealthy before release')
    # Budget for payload, backup and failed tree retained during rollback.
    size = sum(p.stat().st_size for tree in (package, host.app / 'backend/app', host.app / 'web-dist')
               for p in tree.rglob('*') if p.is_file())
    if shutil.disk_usage(host.root).free < size * 3 + 128 * 1024 * 1024:
        raise ValueError('Insufficient disk space for safe backup/rollback')


def atomic_write(path, data):
    pending = path.with_name(path.name + '.release-tmp')
    # exclusive open also refuses an unexpected pre-existing file/link.
    out = pending.open('xb')
    try:
        with out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        pending.chmod(0o644)
        os.replace(pending, path)
    finally:
        pending.unlink(missing_ok=True)


def verify_live(package, manifest, host):
    if files(host.app / 'backend/app') != files(package / 'backend/app'):
        raise ValueError('Installed backend content differs')
    for name, sha in manifest['files'].items():
        target = host.app / ('web-dist/' + name[4:] if name.startswith('web/') else name)
        if target.is_symlink() or digest(target) != sha:
            raise ValueError(f'Installed content differs: {name}')
    host.wait_health()
    host.public(package / 'web')


def install(package, manifest, host, preserve_live_hotfixes=()):
    backups = host.root / 'backup'
    backups.mkdir(exist_ok=True)
    backup = Path(tempfile.mkdtemp(prefix='unified-' + manifest['commit'][:12] + '-', dir=backups))
    shutil.copytree(host.app / 'backend/app', backup / 'backend-app')
    shutil.copytree(host.app / 'web-dist', backup / 'web')
    expected_backend = expected_live_backend(manifest, preserve_live_hotfixes)
    if files(backup / 'backend-app') != expected_backend or files(host.app / 'backend/app') != expected_backend:
        raise ValueError(f'Backend changed during backup; refusing release; backup={backup}')
    if files(backup / 'web') != files(host.app / 'web-dist'):
        raise ValueError(f'Frontend changed during backup; refusing release; backup={backup}')
    records = {name: (host.app / name).read_bytes() if (host.app / name).exists() else None for name in RECORDS}
    (backup / 'records.json').write_text(json.dumps({k: v.decode() if v is not None else None for k, v in records.items()}))
    (backup / 'manifest.json').write_text(json.dumps(manifest, indent=2))
    # 迁移发布：guards（alembic 目录、requirements）也必须换到新包这一版，
    # 否则新代码启动后 alembic 看到的还是旧脚本树。先在服务运行中备份，
    # 回滚时原样恢复。
    guards_backup = backup / 'guards'
    if manifest.get('migration_change'):
        for name in GUARDS:
            source = host.app / name
            target = guards_backup / name
            if source.is_dir():
                shutil.copytree(source, target)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
    staged = backup / 'new-app'
    shutil.copytree(package / 'backend/app', staged)
    # Recheck after staging, while failure can still leave the live service untouched.
    check_baseline(manifest, host, preserve_live_hotfixes)
    try:
        host.control('stop')
        os.rename(host.app / 'backend/app', backup / 'previous-app')
        os.rename(staged, host.app / 'backend/app')
        if manifest.get('migration_change'):
            for name in GUARDS:
                source, target = package / name, host.app / name
                if target.is_dir():
                    shutil.rmtree(target)
                elif target.exists():
                    target.unlink()
                if source.is_dir():
                    shutil.copytree(source, target)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, target)
            # 迁移失败会抛错进入下面的回滚：代码与 guards 恢复旧版、服务重开。
            # 数据库因单事务保持旧版本，所以回滚后的旧代码仍能正常启动。
            host.migrate()
        host.control('start')
        host.wait_health()
        # Keep old hashed assets for already-open browser tabs; index is replaced last.
        for source in (package / 'web').rglob('*'):
            if source.is_dir():
                target_dir = host.app / 'web-dist' / source.relative_to(package / 'web')
                target_dir.mkdir(parents=True, exist_ok=True)
                target_dir.chmod(0o755)
            if source.is_file() and source != package / 'web/index.html':
                target = host.app / 'web-dist' / source.relative_to(package / 'web')
                target.parent.mkdir(parents=True, exist_ok=True)
                atomic_write(target, source.read_bytes())
        atomic_write(host.app / 'web-dist/index.html', (package / 'web/index.html').read_bytes())
        verify_live(package, manifest, host)
        for name in RECORDS[:2]:
            atomic_write(host.app / name, (manifest['commit'] + '\n').encode())
        atomic_write(host.app / 'RELEASE.json', json.dumps({
            'commit': manifest['commit'], 'status': 'verified', 'backup': str(backup),
            'verified_at_utc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
            'files': manifest['files'],
        }, indent=2).encode())
    except BaseException as failure:
        try:
            host.control('stop')
            # Retain failed contents and backup, never delete a production tree.
            if (host.app / 'backend/app').exists():
                os.rename(host.app / 'backend/app', backup / 'failed-app')
            shutil.copytree(backup / 'backend-app', host.app / 'backend/app')
            if manifest.get('migration_change') and guards_backup.is_dir():
                for name in GUARDS:
                    live, saved = host.app / name, guards_backup / name
                    if live.is_dir():
                        shutil.rmtree(live)
                    elif live.exists():
                        live.unlink()
                    if saved.is_dir():
                        shutil.copytree(saved, live)
                    elif saved.exists():
                        live.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(saved, live)
            os.rename(host.app / 'web-dist', backup / 'failed-web')
            shutil.copytree(backup / 'web', host.app / 'web-dist')
            for name, value in records.items():
                path = host.app / name
                if value is None:
                    path.unlink(missing_ok=True)
                else:
                    atomic_write(path, value)
            host.control('start')
            host.wait_health()
            if files(host.app / 'backend/app') != files(backup / 'backend-app') or files(host.app / 'web-dist') != files(backup / 'web'):
                raise RuntimeError('Rollback content mismatch')
            host.public(backup / 'web')
        except BaseException as rollback:
            raise RuntimeError(f'RELEASE FAILED AND ROLLBACK FAILED; backup={backup}; '
                               f'release={failure}; rollback={rollback}') from rollback
        raise RuntimeError(f'Release failed; rollback verified; backup={backup}; {failure}') from failure
    print(json.dumps({'status': 'verified', 'commit': manifest['commit'], 'backup': str(backup),
                      'migration_change': bool(manifest.get('migration_change'))}))


@contextlib.contextmanager
def lock(root):
    path = root / '.release.lock'
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'w') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def check_db_backup(path):
    """迁移发布的数据库备份闸门：备份必须在本次发布前由操作者完成并给出路径。

    工具自己不做数据库备份/回滚（见 RELEASE.md）：数据库回滚依赖这份外部备份。
    """
    if not path:
        raise ValueError('Migration release requires --db-backup taken before this run')
    backup = Path(path)
    if not backup.is_file() or backup.stat().st_size == 0:
        raise ValueError(f'Database backup missing or empty: {backup}')
    return backup


def deploy(args):
    bundle = Path(args.bundle).resolve()
    if digest(bundle) != args.sha256:
        raise ValueError('Bundle SHA256 mismatch')
    host = Host()
    with lock(host.root), tempfile.TemporaryDirectory(prefix='crm-release-', dir=host.root) as tmp:
        package = Path(tmp)
        with tarfile.open(bundle) as tar:
            required = sum(member.size for member in tar.getmembers())
        if shutil.disk_usage(host.root).free < required * 3 + 128 * 1024 * 1024:
            raise ValueError('Insufficient disk space to stage package safely')
        unpack(bundle, package)
        manifest = verify_package(package)
        if args.apply and manifest.get('migration_change'):
            check_db_backup(args.db_backup)
        preserve_live_hotfixes = getattr(args, 'preserve_live_hotfix', ())
        preflight(package, manifest, host, preserve_live_hotfixes)
        if args.apply:
            install(package, manifest, host, preserve_live_hotfixes)
        else:
            print(json.dumps({'status': 'preflight_only', 'commit': manifest['commit'],
                              'migration_change': bool(manifest.get('migration_change'))}))


def main():
    def interrupted(signum, frame):
        raise RuntimeError(f'Release interrupted by signal {signum}')

    signal.signal(signal.SIGTERM, interrupted)
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    pack = commands.add_parser('build')
    pack.add_argument('--ref', required=True)
    pack.add_argument('--baseline', required=True, help='Git commit of verified live backend')
    pack.add_argument('--public-baseline', help='Code-identical public ancestor without private notes')
    pack.add_argument('--output', required=True)
    pack.add_argument('--allow-downloads', action='store_true', help='Fetch missing lockfile-pinned dependencies')
    pack.add_argument('--test-python', default=sys.executable, help='Python with the locked backend test dependencies')
    pack.add_argument('--allow-migration-change', action='store_true',
                      help='Explicitly allow dependency/migration/config changes (requires a separately approved upgrade plan)')
    pack.set_defaults(func=build)
    release = commands.add_parser('deploy')
    release.add_argument('--bundle', required=True)
    release.add_argument('--sha256', required=True)
    release.add_argument('--preserve-live-hotfix', action='append', default=[], metavar='APP_RELATIVE_PATH',
                         help='Allow a reviewed live hotfix only when the release contains identical bytes')
    release.add_argument('--apply', action='store_true', help='Actually change production and restart')
    release.add_argument('--db-backup', help='Path on this host to the database backup taken before a migration release')
    release.set_defaults(func=deploy)
    args = parser.parse_args()
    args.func(args)


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        print(f'ERROR: {exc}', file=sys.stderr)
        sys.exit(1)
