#!/usr/bin/python3 -I
"""Local, fixed CRM helpers. No user-provided executable paths or automatic retry."""
from pathlib import Path
import subprocess
import sys

BASE = Path('/opt/crm-sales-agent/app/backend')
LIB = Path('/usr/local/lib/crm-jst-direct')
ACTIONS = {'/open/jushuitan/orders/upload': 'write',
           '/open/jushuitan/orders/cancel': 'cancel'}


def main():
    sys.path.insert(0, str(LIB))
    from reader import READERS, validate
    name = Path(sys.argv[0]).name
    args = sys.argv[1:]
    env = {'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8', 'TZ': 'Asia/Shanghai'}
    if name == 'crm-jst-client' and args:
        helper = Path(args.pop(0)).name
        if not validate(helper, args):
            return 1
        module = READERS[helper]
        timeout = 55
    elif name == 'crm-jst-writer':
        if args == ['--probe']:
            action = 'probe'
        elif len(args) == 3 and Path(args[0]).name == 'jst_quote_upload.py' and args[2] in ACTIONS:
            action = ACTIONS[args[2]]
        else:
            return 1
        env['SSH_ORIGINAL_COMMAND'] = action
        module, helper, args, timeout = 'quote', 'jst_quote_upload.py', [], 22
    else:
        return 1
    return subprocess.run([str(BASE / '.venv/bin/python'), '-I', '-B',
                           str(BASE / 'app/modules' / module / helper), *args],
                          cwd='/', env=env, timeout=timeout, stderr=subprocess.DEVNULL).returncode


if __name__ == '__main__':
    sys.exit(main())
