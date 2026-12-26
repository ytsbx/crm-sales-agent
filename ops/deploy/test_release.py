"""Isolated filesystem/service simulation: no SSH, production DB or real restart."""
import importlib.util
import io
import json
import shutil
from pathlib import Path
import tarfile
import tempfile
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch


spec = importlib.util.spec_from_file_location('release', Path(__file__).with_name('release.py'))
r = importlib.util.module_from_spec(spec)
spec.loader.exec_module(r)


def write(root, name, text):
    p = root / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)


class PublicBaselineTests(unittest.TestCase):
    def test_private_notes_only_and_exact_code_required(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            def git(*args):
                return r.run('git', '-C', tmp, '-c', 'user.name=Test',
                             '-c', 'user.email=test@example.invalid', '-c', 'commit.gpgsign=false', *args)
            def commit(parent=None):
                git('add', '.')
                return git('commit-tree', git('write-tree'), '-m', 'test',
                           *(['-p', parent] if parent else []))
            git('init', '-q')
            write(root, 'QUALITY_PROGRESS.md', 'shared')
            common = commit()
            write(root, 'backend/app/main.py', 'active')
            public = commit(common)
            write(root, 'docs/internal.md', 'internal')
            write(root, 'QUALITY_PROGRESS.md', 'private')
            live = commit(common)
            self.assertEqual(r.public_baseline(root, live, public), public)
            write(root, 'docs/internal.md', 'other private note')
            with self.assertRaisesRegex(ValueError, 'shared documentation'):
                r.public_baseline(root, live, commit(common))
            git('read-tree', public)
            git('restore', '--worktree', '--source', public, '--', 'QUALITY_PROGRESS.md')
            (root / 'docs/internal.md').unlink()
            write(root, 'ops/job.py', 'other')
            with self.assertRaisesRegex(ValueError, 'differs from deployed source'):
                r.public_baseline(root, live, commit(common))
            with self.assertRaisesRegex(ValueError, 'shared baseline'):
                r.public_baseline(root, live, commit(public))


class FakeHost(r.Host):
    def __init__(self, root):
        super().__init__(root)
        self.events = []
        self.health_failures = 0
        self.public_failures = 0
        self.starts_fail = False
        self.migrate_fails = False

    def layout(self):
        self.events.append('layout')

    def control(self, action):
        self.events.append(action)
        if action == 'start' and self.starts_fail:
            raise RuntimeError('simulated start failure')

    def healthy(self):
        return True

    def wait_health(self):
        self.events.append('health')
        if self.health_failures:
            self.health_failures -= 1
            raise RuntimeError('simulated health failure')

    def public(self, web):
        self.events.append('public')
        if self.public_failures:
            self.public_failures -= 1
            raise ValueError('simulated public mismatch')

    def migrate(self):
        self.events.append('migrate')
        if self.migrate_fails:
            raise RuntimeError('simulated migration failure')


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='crm-release-test-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.host = FakeHost(self.root / 'host')
        self.package = self.root / 'package'
        self.package.mkdir()
        write(self.host.app, 'backend/app/main.py', 'version = "old"\n')
        write(self.host.app, 'backend/.env', 'PRIVATE=preserve\n')
        write(self.host.app, 'backend/uploads/original.txt', 'business file\n')
        write(self.host.app, 'backend/requirements.txt', 'fastapi==1\n')
        write(self.host.app, 'backend/alembic.ini', '[alembic]\n')
        write(self.host.app, 'backend/alembic/versions/a.py', 'revision = "a"\n')
        write(self.host.app, 'web-dist/index.html', '<html>old</html>')
        write(self.host.app, 'web-dist/assets/old-hash.js', 'old asset')
        write(self.host.app, 'DEPLOYED_COMMIT', 'a' * 40 + '\n')
        write(self.host.app, 'WEB_DEPLOYED_COMMIT', 'a' * 40 + '\n')
        record_files = {'backend/app/' + k: v for k, v in r.files(self.host.app / 'backend/app').items()}
        record_files.update({'web/' + k: v for k, v in r.files(self.host.app / 'web-dist').items()})
        write(self.host.app, 'RELEASE.json', json.dumps({
            'commit': 'a' * 40, 'status': 'verified', 'files': record_files,
        }))
        write(self.package, 'backend/app/main.py', 'version = "new"\n')
        write(self.package, 'backend/requirements.txt', 'fastapi==1\n')
        write(self.package, 'backend/alembic.ini', '[alembic]\n')
        write(self.package, 'backend/alembic/versions/a.py', 'revision = "a"\n')
        write(self.package, 'web/index.html', '<script src="/assets/new-hash.js"></script>')
        write(self.package, 'web/assets/new-hash.js', 'new asset')
        self.manifest = {
            'schema': 1, 'commit': 'b' * 40, 'baseline_commit': 'a' * 40,
            'files': r.files(self.package),
            'baseline_app': r.files(self.host.app / 'backend/app'),
            'guards': r.subset(self.host.app, r.GUARDS),
        }
        self.save_manifest()

    def save_manifest(self):
        write(self.package, 'manifest.json', json.dumps(self.manifest))

    def test_build_rejects_target_without_baseline_before_install_or_tests(self):
        args = SimpleNamespace(output=str(self.root / 'bundle.tar.gz'), ref='old', baseline='new')
        with patch.object(r, 'run', return_value=str(self.root)), \
             patch.object(r, 'snapshot', side_effect=['b' * 40, 'a' * 40]), \
             patch.object(r.subprocess, 'run', return_value=SimpleNamespace(returncode=1)) as command, \
             patch.object(r, 'check_critical_regressions') as regressions:
            with self.assertRaisesRegex(ValueError, 'does not include the baseline'):
                r.build(args)
        self.assertEqual(command.call_count, 1)
        self.assertIn('merge-base', command.call_args.args[0])
        regressions.assert_not_called()
        self.assertFalse(Path(args.output).exists())

    def test_failed_critical_regressions_prevent_frontend_build_and_package(self):
        args = SimpleNamespace(output=str(self.root / 'bundle.tar.gz'), ref='new', baseline='old',
                               test_python=sys.executable, allow_migration_change=False)
        def snapshot(repo, ref, target):
            shutil.copytree(self.host.app, target)
            return ('b' if ref == 'new' else 'a') * 40
        with patch.object(r, 'run', return_value=str(self.root)), \
             patch.object(r, 'snapshot', side_effect=snapshot), \
             patch.object(r.subprocess, 'run', return_value=SimpleNamespace(returncode=0)) as command, \
             patch.object(r, 'check_critical_regressions', side_effect=subprocess.CalledProcessError(1, 'pytest')):
            with self.assertRaises(subprocess.CalledProcessError):
                r.build(args)
        self.assertEqual(command.call_count, 1)  # ancestry only; no pnpm/build
        self.assertFalse(Path(args.output).exists())

    def test_build_excludes_cache_created_by_regressions(self):
        args = SimpleNamespace(output=str(self.root / 'bundle.tar.gz'), ref='new', baseline='old',
                               test_python=sys.executable, allow_migration_change=False, allow_downloads=False)
        def snapshot(repo, ref, target):
            shutil.copytree(self.host.app, target)
            write(target, 'frontend/dist/index.html', '<html>built</html>')
            return ('b' if ref == 'new' else 'a') * 40
        def tests(source, python):
            write(source, 'backend/app/__pycache__/main.cpython-312.pyc', 'cache')
        with patch.object(r, 'run', return_value=str(self.root)), \
             patch.object(r, 'snapshot', side_effect=snapshot), \
             patch.object(r.subprocess, 'run', return_value=SimpleNamespace(returncode=0)), \
             patch.object(r, 'check_critical_regressions', side_effect=tests):
            r.build(args)
        extracted = self.root / 'built-package'
        extracted.mkdir()
        r.unpack(Path(args.output), extracted)
        r.verify_package(extracted)
        self.assertFalse(list(extracted.rglob('*.pyc')))
        self.assertFalse(list(extracted.rglob('__pycache__')))

    def test_regression_catalog_cannot_be_empty_or_point_outside_tests(self):
        for selectors in ([], ['../production.py'], ['tests/../../production.py']):
            write(self.root, 'ops/deploy/critical_regressions.json', json.dumps([{'tests': selectors}]))
            with self.assertRaisesRegex(ValueError, 'Invalid/empty critical'):
                r.check_critical_regressions(self.root, sys.executable)

    def apply(self):
        manifest = r.verify_package(self.package)
        r.preflight(self.package, manifest, self.host)
        r.install(self.package, manifest, self.host)

    def test_success_two_versions_match_and_keep_business_files_and_old_assets(self):
        self.apply()
        for name in r.RECORDS[:2]:
            self.assertEqual((self.host.app / name).read_text(), 'b' * 40 + '\n')
        record = json.loads((self.host.app / 'RELEASE.json').read_text())
        self.assertEqual(record['status'], 'verified')
        self.assertTrue(Path(record['backup']).is_dir())
        self.assertEqual((self.host.app / 'backend/.env').read_text(), 'PRIVATE=preserve\n')
        self.assertEqual((self.host.app / 'backend/uploads/original.txt').read_text(), 'business file\n')
        self.assertTrue((self.host.app / 'web-dist/assets/old-hash.js').is_file())
        self.assertEqual(self.host.events.count('start'), 1)

    def test_health_failure_restores_code_web_and_old_records(self):
        before = r.files(self.host.app)
        self.host.health_failures = 1
        with self.assertRaisesRegex(RuntimeError, 'rollback verified'):
            self.apply()
        self.assertEqual(r.files(self.host.app), before)
        self.assertEqual(self.host.events.count('start'), 2)

    def test_public_failure_after_web_switch_restores_both(self):
        before = r.files(self.host.app)
        self.host.public_failures = 1
        with self.assertRaisesRegex(RuntimeError, 'rollback verified'):
            self.apply()
        self.assertEqual(r.files(self.host.app), before)

    def test_failed_rollback_reports_failure_and_keeps_backup(self):
        self.host.starts_fail = True
        with self.assertRaisesRegex(RuntimeError, 'ROLLBACK FAILED'):
            self.apply()
        self.assertTrue(list((self.host.root / 'backup').glob('unified-*/backend-app/main.py')))
        self.assertEqual(json.loads((self.host.app / 'RELEASE.json').read_text())['commit'], 'a' * 40)

    def test_tampered_or_missing_payload_refused_before_service_stop(self):
        for mode in ('tampered', 'missing'):
            with self.subTest(mode=mode):
                p = self.package / 'backend/app/main.py'
                if mode == 'tampered':
                    p.write_text('changed')
                else:
                    p.unlink()
                with self.assertRaisesRegex(ValueError, 'hash/set mismatch'):
                    self.apply()
                self.assertNotIn('stop', self.host.events)

    def test_unknown_hotfix_refused(self):
        write(self.host.app, 'backend/app/hotfix.py', 'important = True')
        with self.assertRaisesRegex(ValueError, 'differs from baseline'):
            self.apply()
        self.assertNotIn('stop', self.host.events)

    def test_live_hotfix_requires_explicit_path_and_identical_package_content(self):
        write(self.host.app, 'backend/app/main.py', 'version = "unexpected"\n')
        with self.assertRaisesRegex(ValueError, 'differs from baseline'):
            r.preflight(self.package, self.manifest, self.host, ['main.py'])
        write(self.host.app, 'backend/app/main.py', 'version = "new"\n')
        with self.assertRaisesRegex(ValueError, 'differs from baseline'):
            r.preflight(self.package, self.manifest, self.host)
        r.preflight(self.package, self.manifest, self.host, ['main.py'])
        r.install(self.package, self.manifest, self.host, ['main.py'])
        self.assertEqual((self.host.app / 'backend/app/main.py').read_text(), 'version = "new"\n')

    def test_unknown_frontend_hotfix_or_missing_lazy_asset_refused(self):
        for name in ('web-dist/index.html', 'web-dist/assets/old-hash.js'):
            with self.subTest(name=name):
                p = self.host.app / name
                before = p.read_bytes()
                p.write_text('important newer frontend fix')
                with self.assertRaisesRegex(ValueError, 'Live frontend differs'):
                    self.apply()
                self.assertEqual(p.read_text(), 'important newer frontend fix')
                self.assertNotIn('stop', self.host.events)
                p.write_bytes(before)
        (self.host.app / 'web-dist/assets/old-hash.js').unlink()
        with self.assertRaisesRegex(ValueError, 'Live frontend differs'):
            self.apply()
        self.assertNotIn('stop', self.host.events)

    def test_old_package_rejected_even_when_backend_is_unchanged(self):
        for name in r.RECORDS[:2]:
            write(self.host.app, name, 'c' * 40 + '\n')
        with self.assertRaisesRegex(ValueError, 'refusing stale release'):
            self.apply()
        self.assertNotIn('stop', self.host.events)

    def test_missing_unverified_or_inconsistent_records_refused(self):
        original = (self.host.app / 'RELEASE.json').read_text()
        for mode in ('missing', 'unverified', 'wrong_commit', 'wrong_backend', 'no_frontend'):
            with self.subTest(mode=mode):
                record = json.loads(original)
                if mode == 'missing':
                    (self.host.app / 'RELEASE.json').unlink()
                else:
                    if mode == 'unverified': record['status'] = 'pending'
                    if mode == 'wrong_commit': record['commit'] = 'c' * 40
                    if mode == 'wrong_backend': record['files']['backend/app/main.py'] = '0' * 64
                    if mode == 'no_frontend': record['files'].pop('web/index.html')
                    write(self.host.app, 'RELEASE.json', json.dumps(record))
                with self.assertRaises(ValueError):
                    self.apply()
                self.assertNotIn('stop', self.host.events)
                write(self.host.app, 'RELEASE.json', original)

    def test_mixed_version_records_refused(self):
        write(self.host.app, 'WEB_DEPLOYED_COMMIT', 'c' * 40 + '\n')
        with self.assertRaisesRegex(ValueError, 'Live version differs'):
            self.apply()
        self.assertNotIn('stop', self.host.events)

    def test_frontend_change_after_preflight_refused_before_stop(self):
        r.preflight(self.package, self.manifest, self.host)
        write(self.host.app, 'web-dist/index.html', 'new frontend after preflight')
        with self.assertRaisesRegex(ValueError, 'Live frontend differs'):
            r.install(self.package, self.manifest, self.host)
        self.assertEqual((self.host.app / 'web-dist/index.html').read_text(), 'new frontend after preflight')
        self.assertNotIn('stop', self.host.events)

    def test_frontend_change_during_staging_refused_before_stop(self):
        copytree = r.shutil.copytree
        def stage_and_change(src, dst, *args, **kwargs):
            result = copytree(src, dst, *args, **kwargs)
            if Path(dst).name == 'new-app':
                write(self.host.app, 'web-dist/index.html', 'new frontend during staging')
            return result
        with patch.object(r.shutil, 'copytree', side_effect=stage_and_change):
            with self.assertRaisesRegex(ValueError, 'Live frontend differs'):
                self.apply()
        self.assertNotIn('stop', self.host.events)
        self.assertEqual((self.host.app / 'web-dist/index.html').read_text(), 'new frontend during staging')

    def test_old_unreferenced_assets_can_be_retained(self):
        write(self.host.app, 'web-dist/assets/ancient-hash.js', 'old tab compatibility')
        self.apply()
        self.assertEqual((self.host.app / 'web-dist/assets/ancient-hash.js').read_text(), 'old tab compatibility')

    def test_requirements_or_migration_changes_refused(self):
        for name in ('backend/requirements.txt', 'backend/alembic/versions/a.py'):
            with self.subTest(name=name):
                original = (self.host.app / name).read_text()
                write(self.host.app, name, 'changed')
                with self.assertRaisesRegex(ValueError, 'dependency/migration/config differs'):
                    self.apply()
                write(self.host.app, name, original)
        self.assertNotIn('stop', self.host.events)

    def test_symlink_destination_refused(self):
        (self.host.app / 'web-dist/escape').symlink_to(self.root)
        with self.assertRaisesRegex(ValueError, 'Symlink refused'):
            self.apply()

    def test_symlinked_backup_refused(self):
        (self.host.root / 'backup').symlink_to(self.root)
        with self.assertRaisesRegex(ValueError, 'Symlinked backup'):
            self.apply()

    def test_stale_bytecode_link_is_not_silently_followed_during_backup(self):
        (self.host.app / 'backend/app/__pycache__').symlink_to(self.root)
        with self.assertRaisesRegex(ValueError, 'Symlink refused'):
            self.apply()

    def test_insufficient_space_refused(self):
        with patch.object(r.shutil, 'disk_usage', return_value=type('Disk', (), {'free': 0})()):
            with self.assertRaisesRegex(ValueError, 'Insufficient disk'):
                self.apply()
        self.assertNotIn('stop', self.host.events)

    def test_concurrent_release_refused(self):
        with r.lock(self.host.root):
            with self.assertRaises(BlockingIOError):
                with r.lock(self.host.root):
                    self.fail('must not acquire second lock')

    def test_unexpected_or_secret_payload_refused_even_with_updated_hashes(self):
        for name in ('backend/app/.env', 'backend/._main.py', 'other/private.txt'):
            write(self.package, name, 'secret')
            self.manifest['files'] = {k: v for k, v in r.files(self.package).items() if k != 'manifest.json'}
            self.save_manifest()
            with self.assertRaises(ValueError):
                r.verify_package(self.package)
            (self.package / name).unlink()

    def test_archive_traversal_symlink_duplicates_refused(self):
        for kind in ('traversal', 'symlink', 'duplicate'):
            with self.subTest(kind=kind):
                archive = self.root / (kind + '.tar')
                with tarfile.open(archive, 'w') as tar:
                    item = tarfile.TarInfo('../escape' if kind == 'traversal' else 'file')
                    if kind == 'symlink':
                        item.type = tarfile.SYMTYPE
                        item.linkname = '/etc/passwd'
                    tar.addfile(item, io.BytesIO(b''))
                    if kind == 'duplicate':
                        tar.addfile(item, io.BytesIO(b''))
                dest = self.root / ('dest-' + kind)
                dest.mkdir()
                with self.assertRaises(ValueError):
                    r.unpack(archive, dest)
                self.assertEqual(list(dest.iterdir()), [])

    def test_public_spa_health_html_is_not_accepted_as_backend_health(self):
        with patch.object(r, 'fetch', return_value=b'<html>SPA</html>'):
            self.assertFalse(r.Host(self.host.root).healthy())

    def test_health_wait_retries_starting_service(self):
        host = r.Host(self.host.root)
        with patch.object(r, 'run', side_effect=[subprocess.CalledProcessError(3, 'systemctl'), 'active']), \
                patch.object(host, 'healthy', return_value=True), patch.object(r.time, 'sleep'):
            host.wait_health()

    def test_wrong_bundle_digest_refused(self):
        bundle = self.root / 'bad.tar.gz'
        bundle.write_bytes(b'not even an archive')
        args = type('Args', (), {'bundle': str(bundle), 'sha256': '0' * 64, 'apply': True})()
        with self.assertRaisesRegex(ValueError, 'Bundle SHA256 mismatch'):
            r.deploy(args)
        self.assertNotIn('stop', self.host.events)

    def test_public_html_and_entry_assets_both_checked(self):
        host = r.Host(self.host.root)
        web = self.package / 'web'
        with patch.object(r, 'fetch', side_effect=[(web / 'index.html').read_bytes(), b'wrong asset']):
            with self.assertRaisesRegex(ValueError, 'entry resource differs'):
                host.public(web)

    def test_missing_record_refused_before_stop(self):
        (self.host.app / 'WEB_DEPLOYED_COMMIT').unlink()
        before = r.files(self.host.app)
        self.host.public_failures = 1
        with self.assertRaisesRegex(ValueError, 'Missing/unsafe verified baseline record'):
            self.apply()
        self.assertEqual(r.files(self.host.app), before)
        self.assertNotIn('stop', self.host.events)

    def test_partial_version_write_failure_restores_original_records(self):
        before = r.files(self.host.app)
        replace = r.os.replace
        failed = False

        def fail_once(src, dst):
            nonlocal failed
            if Path(dst).name == 'WEB_DEPLOYED_COMMIT' and not failed:
                failed = True
                raise OSError('simulated version record write failure')
            return replace(src, dst)

        with patch.object(r.os, 'replace', side_effect=fail_once):
            with self.assertRaisesRegex(RuntimeError, 'rollback verified'):
                self.apply()
        self.assertEqual(r.files(self.host.app), before)

    def make_migration_manifest(self):
        """新包比线上多一个迁移：schema 2，guards 与 baseline_guards 不同。"""
        write(self.package, 'backend/alembic/versions/b.py', 'revision = "b"\n')
        pkg_files = r.files(self.package)
        pkg_files.pop('manifest.json', None)  # setUp 已写过旧 manifest.json
        self.manifest = {
            'schema': 2, 'commit': 'b' * 40, 'baseline_commit': 'a' * 40,
            'files': pkg_files,
            'baseline_app': r.files(self.host.app / 'backend/app'),
            'guards': r.subset(self.package, r.GUARDS),
            'baseline_guards': r.subset(self.host.app, r.GUARDS),
            'migration_change': True,
        }
        self.save_manifest()

    def test_migration_release_upgrades_after_swap_before_start(self):
        self.make_migration_manifest()
        self.apply()
        self.assertLess(self.host.events.index('migrate'), self.host.events.index('start'))
        self.assertEqual(self.host.events.index('migrate'), self.host.events.index('stop') + 1)
        self.assertEqual((self.host.app / 'backend/alembic/versions/b.py').read_text(), 'revision = "b"\n')
        self.assertEqual(json.loads((self.host.app / 'RELEASE.json').read_text())['status'], 'verified')

    def test_migration_failure_rolls_back_code_and_does_not_start_new_code(self):
        self.make_migration_manifest()
        before = r.files(self.host.app)
        self.host.migrate_fails = True
        with self.assertRaisesRegex(RuntimeError, 'rollback verified'):
            self.apply()
        self.assertEqual(r.files(self.host.app), before)
        # stop(发布) -> migrate(失败) -> stop(回滚) -> start(旧服务)
        self.assertEqual(self.host.events.count('start'), 1)

    def test_migration_manifest_must_be_explicit(self):
        self.make_migration_manifest()
        self.manifest.pop('migration_change')
        self.save_manifest()
        with self.assertRaisesRegex(ValueError, 'Invalid migration manifest'):
            r.verify_package(self.package)

    def test_migration_release_compares_live_against_baseline_guards(self):
        self.make_migration_manifest()
        write(self.host.app, 'backend/alembic/versions/a.py', 'changed')
        with self.assertRaisesRegex(ValueError, 'differs'):
            self.apply()
        self.assertNotIn('stop', self.host.events)

    def test_database_backup_required_for_migration_release(self):
        with self.assertRaisesRegex(ValueError, 'requires --db-backup'):
            r.check_db_backup(None)
        missing = self.root / 'missing.dump'
        with self.assertRaisesRegex(ValueError, 'missing or empty'):
            r.check_db_backup(str(missing))
        empty = self.root / 'empty.dump'
        empty.write_bytes(b'')
        with self.assertRaisesRegex(ValueError, 'missing or empty'):
            r.check_db_backup(str(empty))
        good = self.root / 'good.dump'
        good.write_bytes(b'PGDMP')
        self.assertEqual(r.check_db_backup(str(good)), good)

    def test_default_deploy_is_preflight_only(self):
        args = type('Args', (), {'bundle': str(self.root / 'bundle.tar.gz'), 'apply': False})()
        with tarfile.open(args.bundle, 'w:gz') as tar:
            for p in self.package.rglob('*'):
                tar.add(p, arcname=p.relative_to(self.package).as_posix(), recursive=False)
        args.sha256 = r.digest(Path(args.bundle))
        with patch.object(r, 'Host', return_value=self.host), patch.object(r, 'install') as install:
            r.deploy(args)
            install.assert_not_called()
        self.assertNotIn('stop', self.host.events)


if __name__ == '__main__':
    unittest.main()
