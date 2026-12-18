#!/usr/bin/python3 -I
"""Forward only the approved quote writer operations to the fixed SSH account."""
from pathlib import Path
import subprocess
import sys

CONFIG = Path("/etc/crm-jst-writer")
COMMANDS = {
    "/open/jushuitan/orders/upload": "write",
    "/open/jushuitan/orders/cancel": "cancel",
}


def main():
    if sys.argv[1:] == ["--probe"]:
        command = "probe"
    elif len(sys.argv) == 4 and Path(sys.argv[1]).name == "jst_quote_upload.py":
        command = COMMANDS.get(sys.argv[3])
    else:
        command = None
    if not command:
        return 1
    host = (CONFIG / "host").read_text().strip()
    return subprocess.run([
        "/usr/bin/ssh", "-F", "/dev/null", "-T", "-oBatchMode=yes", "-oIdentitiesOnly=yes",
        "-oStrictHostKeyChecking=yes", f"-oUserKnownHostsFile={CONFIG / 'known_hosts'}",
        "-oConnectTimeout=5", "-i", str(CONFIG / "id"), f"crm-jst-writer@{host}", command,
    ], timeout=22, stderr=subprocess.DEVNULL).returncode


if __name__ == "__main__":
    sys.exit(main())
