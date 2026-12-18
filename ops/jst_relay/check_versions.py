"""Read-only deployment check for both JST hosts. Run from the checkout being released."""
import argparse
import hashlib
from pathlib import Path
import shlex
import subprocess
import sys

from reader import READERS

ROOT = Path(__file__).resolve().parents[2]
BACKEND = Path('/opt/crm-sales-agent/app/backend')
PAID = Path('/opt/crm-jst-browser-login')
FREIGHT = Path('/opt/crm-jst-freight')


def manifests():
    helpers = {BACKEND / 'app/modules' / group / name: ROOT / 'backend/app/modules' / group / name
               for name, group in READERS.items()}
    reader = {**helpers, Path('/usr/local/bin/crm-jst-read'): ROOT / 'ops/jst_relay/reader.py'}
    reader[Path('/opt/jst-erp-bridge/crm_jst_budget.py')] = ROOT / 'ops/jst_relay/crm_jst_budget.py'
    crm = {
        **helpers,
        Path('/usr/local/bin/crm-jst-client'): ROOT / 'ops/jst_relay/client.py',
        BACKEND / 'scripts/import_jst_orders.py': ROOT / 'backend/scripts/import_jst_orders.py',
        PAID / 'jst_paid_preflight.py': ROOT / 'backend/scripts/jst_paid_preflight.py',
        FREIGHT / 'jst_freight_report.py': ROOT / 'backend/scripts/jst_freight_report.py',
    }
    for name in ('resource_guard.py', 'run.py', 'pending_scope.cjs', 'sales_report.cjs', 'check_cost.py', 'outbound_cost.cjs'):
        crm[PAID / name] = ROOT / 'ops/jst_paid' / name
    for name in ('run.py', 'report.cjs'):
        crm[FREIGHT / name] = ROOT / 'ops/jst_freight' / name
    for name in ('crm-jst-freight.service', 'crm-jst-freight.timer'):
        crm[Path('/etc/systemd/system') / name] = ROOT / 'ops/jst_freight' / name
    for name in ('crm-jst-paid-hourly.service', 'crm-jst-paid-hourly.timer'):
        crm[Path('/etc/systemd/system') / name] = ROOT / 'ops/jst_paid' / name
    return reader, crm


def check(host, files, identity=None):
    ssh = ['ssh', '-oBatchMode=yes', '-oConnectTimeout=8', '-oStrictHostKeyChecking=yes']
    if identity:
        ssh += ['-i', identity]
    result = subprocess.run([*ssh, '--', host, shlex.join(['sha256sum', '--', *map(str, files)])],
                            capture_output=True, text=True, timeout=30)
    if result.returncode == 255:
        print(f'{host} SSH 连接失败，无法核验', file=sys.stderr)
        return False
    lines = set(result.stdout.splitlines())
    ok = not result.returncode
    for remote, local in files.items():
        digest = hashlib.sha256(local.read_bytes()).hexdigest()
        if f'{digest}  {remote}' not in lines:
            print(f'{host} 文件缺失或版本不一致 {remote}', file=sys.stderr)
            ok = False
    if ok:
        print(f'{host} {len(files)} 项一致')
    return ok


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--reader', required=True)
    parser.add_argument('--crm', required=True)
    parser.add_argument('--crm-key')
    args = parser.parse_args()
    old, new = manifests()
    results = [check(args.reader, old), check(args.crm, new, args.crm_key)]
    sys.exit(0 if all(results) else 1)
