"""Aegis watchdog — keeps aegis.py alive forever.

Runs hidden (pythonw). If Aegis exits for ANY reason — crash, kill,
accidental close — it is restarted after 3 seconds.

Run: pythonw G:\\OpenJarvis-app\\aegis-daemon.py
"""

import os
import subprocess
import sys
import time


def _relaunch_hidden() -> None:
    """pythonw.exe is only a shim — it spawns a real python.exe that gets a
    VISIBLE console window. Closing that window kills us. Relaunch once
    with no console at all, then exit."""
    if os.environ.get("AEGIS_HIDDEN") == "1":
        return
    os.environ["AEGIS_HIDDEN"] = "1"
    py = os.path.join(os.path.dirname(sys.executable), "python.exe")
    if not os.path.exists(py):
        py = sys.executable
    subprocess.Popen(
        [py, os.path.abspath(__file__)],
        cwd=os.path.dirname(os.path.abspath(__file__)),
        env=os.environ.copy(),
        creationflags=(
            subprocess.CREATE_NO_WINDOW
            | subprocess.CREATE_NEW_PROCESS_GROUP
        ),
        close_fds=True,
    )
    sys.exit(0)


_relaunch_hidden()

import ctypes

_u32 = ctypes.windll.user32
VK_INSERT = 0x2D
VK_CONTROL = 0x11


def ptt_down() -> bool:
    ins = _u32.GetAsyncKeyState(VK_INSERT) & 0x8000
    ctl = _u32.GetAsyncKeyState(VK_CONTROL) & 0x8000
    return bool(ins and ctl)


PYDIR = os.path.dirname(sys.executable)
PY = os.path.join(PYDIR, "python.exe")
if not os.path.exists(PY):
    PY = sys.executable
_ROOT = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(_ROOT, "aegis.py")
CWD = _ROOT
LOG = os.path.join(_ROOT, "daemon.log")
STOP_FLAG = os.path.join(_ROOT, "aegis.stop")
HIDDEN_FLAGS = (
    subprocess.CREATE_NO_WINDOW
    | subprocess.CREATE_NEW_PROCESS_GROUP
)


def log(msg: str) -> None:
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(f"{time.strftime('%H:%M:%S')} {msg}\n")


OLLAMA_EXE = r"G:\ollama\app\ollama.exe"


def ensure_ollama() -> None:
    """Make sure the Ollama backend is serving on :11434 — hidden, no window.
    If it's already up (ollama app, manual serve) this is a no-op."""
    import socket
    try:
        with socket.create_connection(("127.0.0.1", 11434), timeout=1):
            return
    except OSError:
        pass
    import shutil
    exe = OLLAMA_EXE if os.path.exists(OLLAMA_EXE) else shutil.which("ollama")
    if not exe:
        cand = os.path.expandvars(
            r"%LOCALAPPDATA%\Programs\Ollama\ollama.exe")
        exe = cand if os.path.exists(cand) else None
    if not exe:
        log("ollama exe not found — skipping")
        return
    try:
        subprocess.Popen([exe, "serve"], cwd=os.path.dirname(exe) or CWD,
                         creationflags=HIDDEN_FLAGS, close_fds=True)
        log("ollama serve started (hidden)")
        time.sleep(2)
    except Exception as exc:
        log(f"ollama start failed: {exc}")


def main() -> None:
    log("watchdog started")
    ensure_ollama()
    while True:
        ensure_ollama()
        env = os.environ.copy()
        env["AEGIS_HIDDEN"] = "1"
        proc = subprocess.Popen([PY, SCRIPT], cwd=CWD, env=env,
                                creationflags=HIDDEN_FLAGS, close_fds=True)
        log(f"aegis started pid={proc.pid}")
        proc.wait()
        if os.path.exists(STOP_FLAG):
            # Aegis was stopped on purpose — go dormant instead of exiting.
            # Press Ctrl+Insert anytime to wake it back up.
            log("aegis stopped — dormant, Ctrl+Insert to wake")
            while os.path.exists(STOP_FLAG):
                if ptt_down():
                    try:
                        os.remove(STOP_FLAG)
                    except OSError:
                        pass
                    log("wake key pressed — restarting aegis")
                    break
                time.sleep(0.05)
        log(f"aegis exited code={proc.returncode} — restarting in 3s")
        time.sleep(3)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        import traceback

        with open(LOG, "a", encoding="utf-8") as f:
            f.write(traceback.format_exc())
        sys.exit(1)
