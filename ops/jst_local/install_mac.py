"""Install the user's schedule after prepare.cjs. --load registers it, without running a job."""
import argparse
import hashlib
import os
from pathlib import Path
import plistlib
import stat
import subprocess
import tempfile


LABEL = "cn.mandla.crm-jst-local"
PACKAGE = Path("Library/Application Support/CRM-JST-Local")
LAUNCHCTL = "/bin/launchctl"


def agent(home):
    base = home / PACKAGE
    # launchd uses the Mac's local calendar. client.py checks Beijing time
    # again, including when macOS coalesces missed calendar events on wake.
    spec = {
        "Label": LABEL,
        "ProgramArguments": ["/usr/bin/python3", "-B", str(base / "client.py")],
        "WorkingDirectory": str(base),
        "EnvironmentVariables": {
            "PATH": f"/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:{home}/.local/bin",
            "PYTHONNOUSERSITE": "1",
            "TZ": "Asia/Shanghai",
        },
        "StandardOutPath": str(base / "worker.log"),
        "StandardErrorPath": str(base / "worker.err.log"),
        "Umask": 0o077,
        "ProcessType": "Background",
        "RunAtLoad": False,
        "KeepAlive": False,
        "StartCalendarInterval": [
            {"Weekday": day, "Hour": minute // 60, "Minute": minute % 60}
            for day in range(1, 7)
            for minute in range(9 * 60, 18 * 60 + 30, 15)
        ],
    }
    # A separate write-only invocation may already have updated the file.
    # Compare the *loaded* configuration without restarting an active worker.
    spec["EnvironmentVariables"]["CRM_JST_SCHEDULE"] = hashlib.sha256(plistlib.dumps(spec)).hexdigest()
    return spec


def _check(path, directory=False, private=True):
    info = path.lstat()
    expected = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    if not expected or info.st_uid != os.getuid() or info.st_mode & (0o077 if private else 0o022):
        raise PermissionError(f"请检查文件类型、所有者和权限 {path.name}")
    return stat.S_IMODE(info.st_mode)


def _load(path, spec):
    domain = f"gui/{os.getuid()}"
    target = f"{domain}/{LABEL}"
    result = subprocess.run([LAUNCHCTL, "print", target], capture_output=True, text=True, timeout=15)
    if not result.returncode:
        lines = {line.strip() for line in result.stdout.splitlines()}
        if f"path = {path}" not in lines:
            raise RuntimeError("同名任务使用其他配置，未重新加载")
        if spec["EnvironmentVariables"]["CRM_JST_SCHEDULE"] in result.stdout:
            return
        if "state = running" in lines or any(line.startswith("pid = ") for line in lines):
            raise RuntimeError("补查正在运行，待结束后再加载新配置")
        subprocess.run([LAUNCHCTL, "bootout", target], check=True, timeout=30)
    elif result.returncode not in (3, 113) and "Could not find service" not in result.stderr:
        result.check_returncode()
    subprocess.run([LAUNCHCTL, "bootstrap", domain, str(path)], check=True, timeout=30)


def install(home, *, load=False):
    if not home.is_absolute() or ".." in home.parts or ":" in str(home):
        raise ValueError("用户目录无效")
    base = home / PACKAGE
    for parent in (home, home / "Library", base.parent):
        _check(parent, directory=True, private=False)
    _check(base, directory=True)
    for name in ("client.py", "collect.py", "browser.cjs", "quiet.cjs", "edge.json"):
        _check(base / name)
    spec = agent(home)
    for key in ("StandardOutPath", "StandardErrorPath"):
        try:
            _check(Path(spec[key]))
        except FileNotFoundError:
            pass  # launchd will create the log with the private umask.
    agents = home / "Library/LaunchAgents"
    agents.mkdir(mode=0o700, exist_ok=True)
    _check(agents, directory=True, private=False)
    path = agents / f"{LABEL}.plist"
    data = plistlib.dumps(spec)
    try:
        mode = _check(path, private=False)
        old = path.read_bytes()
        if plistlib.loads(old).get("Label") != LABEL:
            raise ValueError("配置文件已用于其他任务")
    except FileNotFoundError:
        mode, old = None, None
    if mode != 0o600 or old != data:
        with tempfile.NamedTemporaryFile(dir=agents, prefix=f".{LABEL}.", delete=False) as tmp:
            staged = Path(tmp.name)
            try:
                os.fchmod(tmp.fileno(), 0o600)
                tmp.write(data)
                tmp.flush()
                os.fsync(tmp.fileno())
                os.replace(staged, path)
            finally:
                staged.unlink(missing_ok=True)
    if load:
        _load(path, spec)
    return path


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="安装当前用户的聚水潭后台补查日程")
    parser.add_argument("--load", action="store_true", help="同时加载日程，从下一个时段执行")
    args = parser.parse_args()
    if os.getuid() == 0:
        parser.error("请以当前登录的 Mac 用户运行")
    print(install(Path.home(), load=args.load))
