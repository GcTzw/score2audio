"""Safe cross-platform subprocess runner with process-tree timeout cleanup."""
from __future__ import annotations

import os
from pathlib import Path
import platform
import re
import signal
import subprocess
import sys

from score2audio.errors import ExitCode, Score2AudioError

_CMD_METACHAR_RE = re.compile(r'[&|<>^%!\r\n"]')
_SAFE_LABEL_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _kill_process_tree(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    system = platform.system().lower()
    try:
        if system == "windows":
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=True,
            )
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        try:
            proc.kill()
        except OSError:
            pass


def build_popen_args(cmd: list[str]) -> list[str] | str:
    """Handle Windows .py and .bat/.cmd executables safely while blocking command injection."""
    for arg in cmd:
        if "\x00" in arg:
            raise Score2AudioError(ExitCode.INPUT_ERROR, "外部工具參數包含不合法的 NUL 字元。")
    if platform.system().lower() == "windows" and cmd:
        suffix = Path(cmd[0]).suffix.lower()
        if suffix == ".py":
            return [sys.executable, "-X", "utf8", *cmd]
        if suffix in (".bat", ".cmd"):
            for arg in cmd:
                if _CMD_METACHAR_RE.search(arg):
                    raise Score2AudioError(
                        ExitCode.INPUT_ERROR,
                        "Windows 批次執行檔（.bat/.cmd）拒絕含 shell 中繼字元（& | < > ^ % ! \" 或換行）的參數；請改用 .exe 或安全的檔案路徑。",
                    )
            return f'cmd.exe /d /s /c "{subprocess.list2cmdline(cmd)}"'
    return cmd


def run_external_tool(
    cmd: list[str],
    *,
    cwd: Path,
    log_dir: Path,
    label: str,
    timeout: int,
    error_code: int,
    extra_env: dict[str, str] | None = None,
) -> None:
    """Execute an external binary safely without shell interpolation and write stdout/stderr logs."""
    if not label or not _SAFE_LABEL_RE.fullmatch(label) or label in (".", ".."):
        raise Score2AudioError(ExitCode.INPUT_ERROR, f"無效的日誌標籤名稱：{label!r}")
    log_dir.mkdir(parents=True, exist_ok=True)
    stdout_path = log_dir / f"{label}.stdout.log"
    stderr_path = log_dir / f"{label}.stderr.log"
    env = dict(os.environ)
    if extra_env:
        env.update(extra_env)

    kwargs: dict = {
        "cwd": str(cwd),
        "stdin": subprocess.DEVNULL,
        "env": env,
    }
    if platform.system().lower() != "windows":
        kwargs["start_new_session"] = True
    else:
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    popen_args = build_popen_args(cmd)

    with stdout_path.open("wb") as out_f, stderr_path.open("wb") as err_f:
        try:
            proc = subprocess.Popen(popen_args, stdout=out_f, stderr=err_f, **kwargs)
        except OSError as exc:
            raise Score2AudioError(error_code, f"無法啟動 {label}：{exc}") from exc

        try:
            rc = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            _kill_process_tree(proc)
            proc.wait(timeout=5)
            raise Score2AudioError(error_code, f"{label} 執行超時（{timeout} 秒）。") from exc
        except KeyboardInterrupt:
            _kill_process_tree(proc)
            raise

    if rc != 0:
        raise Score2AudioError(error_code, f"{label} 失敗（退出代碼 {rc}）。請檢查 {stderr_path.name}。")
