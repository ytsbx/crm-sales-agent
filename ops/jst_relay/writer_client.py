#!/usr/bin/python3 -I
"""Forward the formal quote writer request with a separate forced-command key."""
from pathlib import Path
import subprocess
import sys

CONFIG = Path("/etc/crm-jst-writer")


def main():
    if sys.argv[1:] == ["--probe"]:
        command = "probe"
    elif (len(sys.argv) == 4 and Path(sys.argv[1]).name == "jst_quote_upload.py"
            and sys.argv[3] == "/open/jushuitan/orders/upload"):
        command = "write"
    else:
        return 1
    host = (CONFIG / "host").read_text().strip()
    return subprocess.run([
        "/usr/bin/ssh", "-F", "/dev/null", "-T", "-oBatchMode=yes", "-oIdentitiesOnly=yes",
        "-oStrictHostKeyChecking=yes", f"-oUserKnownHostsFile={CONFIG / 'known_hosts'}",
        "-oConnectTimeout=5", "-i", str(CONFIG / "id"), f"crm-jst-writer@{host}", command,
    ], timeout=22, stderr=subprocess.DEVNULL).returncode


if __name__ == "__main__":
    sys.exit(main())
