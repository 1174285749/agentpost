"""Host-level setup: `doctor` diagnostics and the launchd watchdog installer."""
from __future__ import annotations

import hashlib
import os
import plistlib
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from .team import TeamError

Runner = Callable[..., subprocess.CompletedProcess]


def default_runner(command, **kwargs):
    kwargs.setdefault("stdout", subprocess.PIPE)
    kwargs.setdefault("stderr", subprocess.STDOUT)
    kwargs.setdefault("text", True)
    return subprocess.run(command, **kwargs)


class Check:
    def __init__(self, ok: bool, label: str, fix: str = ""):
        self.ok = ok
        self.label = label
        self.fix = fix


def shim_text(python_executable: str) -> str:
    return "#!/bin/sh\nexec %s -m agentpost \"$@\"\n" % shlex.quote(python_executable)


def pick_shim_dir(path_value: str, home: Path) -> Optional[Path]:
    """Pick a directory already on PATH to hold the agentpost shim.

    Preference order: ~/.local/bin when it is on PATH (created if missing),
    then writable directories inside the user's home, then any writable
    directory on PATH. Returns None when nothing qualifies.
    """

    home = Path(home)
    entries: List[Path] = []
    for raw in path_value.split(os.pathsep):
        if raw.strip():
            entries.append(Path(raw).expanduser())
    preferred = home / ".local" / "bin"
    if preferred in entries:
        return preferred
    home_owned: List[Path] = []
    writable_other: List[Path] = []
    for entry in entries:
        try:
            if not entry.is_dir():
                continue
        except OSError:
            continue
        if not os.access(str(entry), os.W_OK):
            continue
        if entry == home or home in entry.parents:
            home_owned.append(entry)
        else:
            writable_other.append(entry)
    if home_owned:
        return home_owned[0]
    if writable_other:
        return writable_other[0]
    return None


def install_path_shim(
    path_value: Optional[str] = None,
    home: Optional[Path] = None,
    python_executable: Optional[str] = None,
    out: Callable[[str], None] = print,
) -> Optional[Path]:
    """Write an `agentpost` shim into a directory that is already on PATH.

    Wheels cannot run post-install logic, so `pip install --user` can leave
    the entry point in a bin directory PATH does not cover. The shim uses the
    interpreter agentpost is currently running under, which is guaranteed to
    have the package importable.
    """

    home = home or Path.home()
    path_value = os.environ.get("PATH", "") if path_value is None else path_value
    python_executable = python_executable or sys.executable
    target_dir = pick_shim_dir(path_value, home)
    if target_dir is None:
        out("no writable directory found on PATH; add one manually, e.g.:")
        out("  mkdir -p ~/.local/bin && echo 'export PATH=\"$HOME/.local/bin:$PATH\"' >> ~/.zshrc")
        return None
    target_dir.mkdir(parents=True, exist_ok=True)
    shim = target_dir / "agentpost"
    shim.write_text(shim_text(python_executable), encoding="utf-8")
    os.chmod(str(shim), 0o755)
    out("installed shim %s (%s -m agentpost)" % (shim, python_executable))
    return shim


def doctor_checks(
    runner: Runner = default_runner,
    devin_executable: Optional[str] = None,
    which: Callable[[str], Optional[str]] = shutil.which,
) -> List[Check]:
    checks: List[Check] = []

    version = sys.version_info
    checks.append(
        Check(
            version >= (3, 9),
            "python %d.%d (need >= 3.9)" % (version[0], version[1]),
            "install Python 3.9 or newer, e.g. 'brew install python@3.11'",
        )
    )

    if which("agentpost"):
        checks.append(Check(True, "agentpost command found on PATH"))
    else:
        checks.append(
            Check(
                False,
                "'agentpost' is not on PATH; only 'python3 -m agentpost' works",
                "run '%s -m agentpost doctor --fix' to install a shim into a PATH directory" % sys.executable,
            )
        )

    executable = devin_executable or which("devin")
    if not executable:
        checks.append(Check(False, "devin CLI not found on PATH", "install the Devin CLI and make sure 'devin' is on PATH"))
        return checks
    checks.append(Check(True, "devin CLI found: %s" % executable))

    try:
        proc = runner([executable, "list", "--format", "json"], timeout=30)
        if proc.returncode == 0:
            checks.append(Check(True, "devin CLI responds to 'list' (logged in)"))
        else:
            tail = (proc.stdout or "").strip().splitlines()
            detail = tail[-1] if tail else "rc=%d" % proc.returncode
            checks.append(Check(False, "devin CLI list failed: %s" % detail, "run 'devin login' or check your Devin credentials"))
    except (OSError, subprocess.TimeoutExpired, TypeError) as exc:
        checks.append(Check(False, "devin CLI could not run: %s" % exc, "check the Devin CLI installation"))

    if sys.platform == "darwin":
        if shutil.which("osascript"):
            try:
                proc = runner(["osascript", "-e", 'tell application "Terminal" to count windows'], timeout=15)
                if proc.returncode == 0:
                    checks.append(Check(True, "Terminal automation allowed (windows can be opened)"))
                else:
                    checks.append(
                        Check(
                            False,
                            "Terminal automation is not allowed",
                            "grant access in System Settings > Privacy & Security > Automation, "
                            "then rerun 'agentpost doctor'",
                        )
                    )
            except (OSError, subprocess.TimeoutExpired, TypeError) as exc:
                checks.append(Check(False, "osascript failed: %s" % exc, ""))
        else:
            checks.append(Check(False, "osascript not found", "Terminal window opening needs macOS osascript"))
    else:
        checks.append(Check(True, "non-macOS host: 'up' prints launch commands instead of opening windows"))

    return checks


def run_doctor(
    out: Callable[[str], None] = print,
    runner: Runner = default_runner,
    devin_executable: Optional[str] = None,
    fix: bool = False,
    which: Callable[[str], Optional[str]] = shutil.which,
) -> int:
    checks = doctor_checks(runner=runner, devin_executable=devin_executable, which=which)
    failures = 0
    path_check_failed = False
    for check in checks:
        mark = "ok  " if check.ok else "FAIL"
        out("[%s] %s" % (mark, check.label))
        if not check.ok:
            failures += 1
            if "not on PATH" in check.label:
                path_check_failed = True
            if check.fix:
                out("       fix: %s" % check.fix)
    if fix and path_check_failed:
        out("")
        shim = install_path_shim(out=out)
        if shim is not None:
            out("PATH repair applied; open a new shell or hash -r, then 'agentpost doctor' should pass")
            failures -= 1
        else:
            out("PATH repair could not be applied automatically; see the instructions above")
    if failures:
        out("")
        out("%d check(s) failed" % failures)
        return 1
    out("all checks passed")
    out("next step: agentpost new <team-dir> — or read the manual with 'agentpost guide'")
    return 0


def launchd_label(root: Path) -> str:
    digest = hashlib.sha256(str(root).encode("utf-8")).hexdigest()[:8]
    return "com.agentpost.%s" % digest


def launchd_plist_path(root: Path) -> Path:
    return Path.home() / "Library" / "LaunchAgents" / (launchd_label(root) + ".plist")


def watchdog_command(root: Path) -> List[str]:
    executable = shutil.which("agentpost")
    if executable:
        return [executable, "--root", str(root), "watch", "--once"]
    return [sys.executable, "-m", "agentpost", "--root", str(root), "watch", "--once"]


def build_launchd_plist(root: Path, interval: int = 120) -> dict:
    log_path = str(Path(root) / "state" / "watchdog.log")
    return {
        "Label": launchd_label(root),
        "ProgramArguments": watchdog_command(root),
        "StartInterval": interval,
        "RunAtLoad": True,
        "StandardOutPath": log_path,
        "StandardErrorPath": log_path,
    }


def install_watchdog(
    root: Path,
    interval: int = 120,
    runner: Runner = default_runner,
    out: Callable[[str], None] = print,
) -> Path:
    if sys.platform != "darwin":
        raise TeamError("watchdog install currently supports macOS launchd only; run 'agentpost watch' directly instead")
    root = Path(root).expanduser().resolve()
    plist_path = launchd_plist_path(root)
    plist_path.parent.mkdir(parents=True, exist_ok=True)
    with plist_path.open("wb") as handle:
        plistlib.dump(build_launchd_plist(root, interval), handle)
    runner(["launchctl", "unload", str(plist_path)], timeout=15)  # ignore result: may not be loaded
    proc = runner(["launchctl", "load", str(plist_path)], timeout=15)
    if proc.returncode != 0:
        raise TeamError(
            "launchctl load failed: %s" % (proc.stdout or "").strip() or "unknown error"
        )
    out("installed %s (every %ds)" % (plist_path, interval))
    out("uninstall with: agentpost --root %s watchdog uninstall" % root)
    return plist_path


def uninstall_watchdog(
    root: Path,
    runner: Runner = default_runner,
    out: Callable[[str], None] = print,
) -> bool:
    root = Path(root).expanduser().resolve()
    plist_path = launchd_plist_path(root)
    if not plist_path.exists():
        out("no launchd watchdog installed for %s" % root)
        return False
    runner(["launchctl", "unload", str(plist_path)], timeout=15)
    plist_path.unlink()
    out("removed %s" % plist_path)
    return True


def watchdog_install_status(root: Path) -> str:
    root = Path(root).expanduser().resolve()
    plist_path = launchd_plist_path(root)
    if plist_path.exists():
        return "launchd installed (%s)" % plist_path
    return "no launchd installation"
