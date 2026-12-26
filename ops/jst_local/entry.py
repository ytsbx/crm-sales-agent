"""Fixed entry point for a collection-only SSH key. Never evaluate a supplied command."""
import os
from pathlib import Path
import sys


def main():
    directory=Path('/opt/crm-jst-local')
    if os.environ.get('SSH_ORIGINAL_COMMAND')!='/usr/bin/python3 -B /opt/crm-jst-local/dispatch.py':
        return 64
    if not (directory/'enabled').is_file():
        return 0
    os.chdir(directory)
    os.execve('/usr/bin/python3',['/usr/bin/python3','-B','-E','-s',str(directory/'dispatch.py')],
              {'PATH':'/usr/sbin:/usr/bin:/sbin:/bin','LANG':'C.UTF-8','HOME':'/root','TZ':'Asia/Shanghai'})


if __name__=='__main__':
    sys.exit(main())
