#!/usr/bin/python3
"""Relay an existing CRM read helper invocation, without shell arguments."""
import json
from pathlib import Path
import subprocess
import sys

HOME = Path('/etc/crm-jst-reader')


def main():
    name = Path(sys.argv[1]).name
    data = sys.stdin.read() if name == 'jst_stock_read.py' else ''
    reply = subprocess.run([
        '/usr/bin/ssh', '-F', '/dev/null', '-T', '-oBatchMode=yes', '-oIdentitiesOnly=yes',
        '-oStrictHostKeyChecking=yes', f'-oUserKnownHostsFile={HOME}/known_hosts',
        '-oConnectTimeout=8', '-oServerAliveInterval=15', '-oServerAliveCountMax=3',
        '-i', str(HOME / 'id'), 'crm-jst-reader@39.106.183.48', 'read',
    ], input=json.dumps([name, sys.argv[2:], data]).encode(), stdout=subprocess.PIPE)
    if reply.returncode:
        return 1
    sys.stdout.buffer.write(reply.stdout)
    return 0


if __name__ == '__main__':
    sys.exit(main())
