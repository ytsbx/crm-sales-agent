"""One read-only preflight with the installed mount, transport and CRM user.

The operator supplies a single known internal ID in a private file. No CRM write.
"""
import fcntl
import json
import os
import pwd
import re
import socket
import struct
import subprocess
import sys
from dispatch import ROOT, SOCK, DIR, MARK, now, window, serve, report


def main():
    os.umask(0o077)
    if not window(now()) or not MARK.exists() or (DIR/'enabled').exists():
        raise RuntimeError('preflight only')
    oid=(ROOT/'edge-proof-id').read_text().strip()
    if not re.fullmatch('[1-9][0-9]{0,15}',oid):
        raise ValueError('scope')
    owner='crm-jst-browser'
    uid=pwd.getpwnam(owner).pw_uid
    with (ROOT/'writer.lock').open() as lock, socket.socket(socket.AF_UNIX) as server:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        server.bind(str(SOCK))
        try:
            os.chown(SOCK,uid,-1)
            server.listen(1)
            server.settimeout(16)
            cmd=['systemd-run','--unit=crm-jst-supply-read-0-'+str(os.getpid()),
                 '--collect','--wait','--pipe','--quiet','--property=RuntimeMaxSec=210',
                 '/usr/sbin/runuser','-u',owner,'--','/usr/bin/node',
                 '/opt/crm-jst-browser-login/outbound_cost.cjs',oid]
            with subprocess.Popen(cmd,stdout=subprocess.PIPE,stdin=subprocess.DEVNULL) as p:
                with server.accept()[0] as conn:
                    if struct.unpack('3i',conn.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))[1]!=uid:
                        raise ValueError('credential')
                    if serve(conn,sys.stdin.buffer,sys.stdout.buffer):
                        raise ValueError('query')
                raw,_=p.communicate(timeout=10)
                if p.returncode:
                    raise RuntimeError('proxy')
                ((key,formula),)=json.loads(raw)
                if key!=oid or not re.fullmatch(r'-?[\d.]+\([\d.]+-[\d.]+-[\d.]+\)',formula):
                    raise ValueError('proof')
                report(phase='verified')
        finally:
            SOCK.unlink(missing_ok=True)


if __name__=='__main__':
    main()
