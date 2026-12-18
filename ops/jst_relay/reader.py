#!/usr/bin/python3 -I
"""Only fixed read programs are callable. No SSH arguments are executed."""
import json
from pathlib import Path
import subprocess
import sys

ROOT = '/opt/jst-erp-bridge'
MODULES = Path('/opt/crm-sales-agent/app/backend/app/modules')
READERS = {'jst_order_read.py': 'order', 'jst_drp_read.py': 'order',
           'jst_outbound_read.py': 'shipment', 'jst_stock_read.py': 'product',
           'jst_catalog_read.py': 'product'}


def validate(name, args):
    if not isinstance(args, list) or not all(isinstance(s, str) for s in args):
        return False
    if name not in READERS:
        return False
    if name in ('jst_catalog_read.py', 'jst_outbound_read.py'):
        allowed = {'--params'} if name == 'jst_outbound_read.py' else {'--begin','--end','--page','--kind','--style-ids','--check-codes'}
        return (args[:2] == ['--bridge-root', ROOT] and len(args) % 2 == 0
                and set(args[2::2]) <= allowed and not any(s.startswith('-') for s in args[3::2]))
    return args[:1] == [ROOT] and len(args) <= 3


def main():
    name, args, data = json.loads(sys.stdin.buffer.read(200001))
    if not validate(name, args):
        return 1
    return subprocess.run(['/usr/bin/python3.10', str(MODULES / READERS[name] / name), *args],
                          input=data.encode(), timeout=55).returncode


if __name__ == '__main__':
    sys.exit(main())
