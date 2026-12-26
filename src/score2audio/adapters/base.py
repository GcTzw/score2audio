"""Safe cross-platform subprocess runner with process-tree timeout cleanup."""
from __future__ import annotations

import os
from pathlib import Path
import platform
import signal
import subprocess

from score2audio.errors import Score2AudioError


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
                check=False,
            )
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass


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
    is_win = platform.system().lower() == "windows"
    if not is_win:
        kwargs["start_new_session"] = True
        popen_args: list[str] | str = cmd
    else:
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        if cmd and Path(cmd[0]).suffix.lower() in (".bat", ".cmd"):
            # Use cmd.exe /d /s /c "..." so spaces in both executable and arguments are preserved.
            popen_args = f'cmd.exe /d /s /c "{subprocess.list2cmdline(cmd)}"'
        else:
            popen_args = cmd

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
