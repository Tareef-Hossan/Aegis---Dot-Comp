"""Aegis — push-to-talk voice assistant for Windows.

Hold Ctrl+Insert to talk, release to send. Aegis transcribes, acts with
full PC permissions via the Aegis agent, and replies by voice.

Run:  pythonw G:\\Aegis\\aegis.py   (autostarted at login)
Logs: G:\\Aegis\\aegis.log
Stop: say "stop" / "go to sleep", or end the pythonw process.
"""

from __future__ import annotations

import ctypes
import difflib
import io
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import urllib.parse
import wave
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

_ROOT = os.path.dirname(os.path.abspath(__file__))
def _j(p: str) -> str:
    return os.path.join(_ROOT, p.replace("/", os.sep))
os.environ.setdefault("AEGIS_HOME", _ROOT)
os.environ.setdefault("HF_HOME", _j(".hf-cache"))


def _relaunch_hidden() -> None:
    """pythonw.exe is only a shim — it spawns a real python.exe that gets a
    VISIBLE console window. Closing that window kills Aegis. Relaunch once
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

import numpy as np
import soundfile as sf
import sounddevice as sd

# Always log to file; also mirror to console when one exists (pythonw has a
# bogus stdout handle, so writes are guarded).
_log = open(_j("aegis.log"), "a", encoding="utf-8", buffering=1)


class _Tee:
    def __init__(self, *streams):
        self._streams = [s for s in streams if s is not None]

    def write(self, data):
        for s in self._streams:
            try:
                s.write(data)
            except Exception:
                pass
        return len(data)

    def flush(self):
        for s in self._streams:
            try:
                s.flush()
            except Exception:
                pass


if sys.stdout is not None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    sys.stdout = _Tee(sys.stdout, _log)
else:
    sys.stdout = _log
sys.stderr = _log

SAMPLE_RATE = 16000
CHUNK = 512  # samples per read (~32 ms)
WORDLIST_PATH = _j("special-wordlist.txt")
MEMORY_PATH = _j("aegis-memory.txt")
SILENCE_THRESHOLD = 500   # RMS below this -> silence
SILENCE_SECONDS = 1.0     # auto-send after this much silence
MAX_SECONDS = 30.0        # hard cap per command

# --- Push-to-talk: hold Ctrl+Insert ---
_u32 = ctypes.windll.user32
VK_INSERT = 0x2D
VK_CONTROL = 0x11


def ptt_down() -> bool:
    """True while Ctrl+Insert are both held."""
    ins = _u32.GetAsyncKeyState(VK_INSERT) & 0x8000
    ctl = _u32.GetAsyncKeyState(VK_CONTROL) & 0x8000
    return bool(ins and ctl)


KEYEVENTF_KEYUP = 0x0002


def tap_key(vk: int) -> None:
    _u32.keybd_event(vk, 0, 0, 0)
    _u32.keybd_event(vk, 0, KEYEVENTF_KEYUP, 0)


def combo(mods: list, key: int) -> None:
    for m in mods:
        _u32.keybd_event(m, 0, 0, 0)
    tap_key(key)
    for m in reversed(mods):
        _u32.keybd_event(m, 0, KEYEVENTF_KEYUP, 0)


VK_SHIFT = 0x10


def _paste_text(text_to_type: str, delay: float = 3.0, press_enter: bool = False) -> None:
    """Paste text into whatever window is focused, then optionally Enter."""
    def _p() -> None:
        time.sleep(delay)
        try:
            subprocess.run(
                ["powershell", "-NoProfile", "-Command", "$input | Set-Clipboard"],
                input=text_to_type, text=True, capture_output=True,
                creationflags=CREATE_NO_WINDOW, timeout=15,
            )
            time.sleep(0.4)
            combo([0x11], 0x56)  # Ctrl+V
            if press_enter:
                time.sleep(0.3)
                tap_key(0x0D)  # Enter
        except Exception as exc:
            print(f"[paste error] {exc}", flush=True)
    threading.Thread(target=_p, daemon=True).start()


def gui_hotkey_down() -> bool:
    """True while Ctrl+Shift+Insert are all held (console toggle)."""
    ins = _u32.GetAsyncKeyState(VK_INSERT) & 0x8000
    ctl = _u32.GetAsyncKeyState(VK_CONTROL) & 0x8000
    shf = _u32.GetAsyncKeyState(VK_SHIFT) & 0x8000
    return bool(ins and ctl and shf)


def _viewer_pids() -> list:
    """PIDs of the log-viewer processes (cmd running show-log.cmd and its
    powershell tail). Matched by command line, not window title."""
    try:
        r = subprocess.run(
            [
                "powershell", "-NoProfile", "-Command",
                "(Get-CimInstance Win32_Process | Where-Object "
                "{$_.CommandLine -match 'show-log|aegis\\.log'} | "
                "ForEach-Object {$_.ProcessId}) -join ','",
            ],
            capture_output=True, text=True, timeout=15,
            creationflags=CREATE_NO_WINDOW,
        )
        return [int(x) for x in r.stdout.replace(" ", "").split(",") if x.strip().isdigit()]
    except Exception:
        return []


def console_open() -> bool:
    return bool(_viewer_pids())


def toggle_console() -> None:
    """Toggle the log console. Opened via ShellExecute so it's a normal
    independent window — closing it can never affect Aegis."""
    pids = _viewer_pids()
    if pids:
        for pid in pids:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True, creationflags=CREATE_NO_WINDOW,
            )
        return
    try:
        os.startfile(_j("show-log.cmd"))
    except OSError:
        subprocess.Popen(
            ["cmd", "/c", "start", "", _j("show-log.cmd")],
            creationflags=CREATE_NO_WINDOW,
        )


# --- Instant commands: no LLM, reply in ~1 second ---
OPERA = r"C:\Users\HS\AppData\Local\Programs\Opera\opera.exe"
OPERA_GX = r"C:\Users\HS\AppData\Local\Programs\Opera GX\opera.exe"
STEAM = r"D:\DeliveryOptimization\New folder\steam.exe"
VSCODE = r"C:\Users\HS\AppData\Local\Programs\Microsoft VS Code\Code.exe"
CURSOR = r"D:\cursor\Cursor.exe"
DEVIN = r"D:\Devin\Devin.exe"
BLUESTACKS = r"C:\Program Files\BlueStacks_nxt\HD-Player.exe"
WHATSAPP = r"explorer.exe shell:AppsFolder\5319275A.WhatsAppDesktop_cv1g1gvanyjgm!App"

_CLAUDE_EXE_CACHE = None


def _find_claude_exe() -> str:
    """Claude desktop is an MSIX app — exe path contains a version number that
    changes on update, and WindowsApps can't be listed directly. Resolve via
    Get-AppxPackage (cached after first call)."""
    global _CLAUDE_EXE_CACHE
    if _CLAUDE_EXE_CACHE:
        return _CLAUDE_EXE_CACHE
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "(Get-AppxPackage -Name Claude).InstallLocation"],
            capture_output=True, text=True, timeout=15,
            creationflags=CREATE_NO_WINDOW)
        loc = r.stdout.strip()
        if loc:
            exe = os.path.join(loc, "app", "claude.exe")
            if os.path.exists(exe):
                _CLAUDE_EXE_CACHE = exe
                return exe
    except Exception:
        pass
    return r"explorer.exe shell:AppsFolder\Claude_pzs8sxrjxfjjc!Claude"


FAST_APPS = {
    "notepad": "notepad",
    "calculator": "calc", "calc": "calc",
    "paint": "mspaint",
    "file explorer": "explorer", "explorer": "explorer", "files": "explorer",
    "command prompt": "cmd", "cmd": "cmd", "terminal": "cmd",
    "powershell": "powershell",
    "vscode": VSCODE, "vs code": VSCODE, "visual studio code": VSCODE, "code": VSCODE,
    "cursor": CURSOR,
    "devin": DEVIN,
    "opera": OPERA, "opera gx": OPERA_GX,
    "steam": STEAM,
    "whatsapp": WHATSAPP,
    "bluestacks": BLUESTACKS,
    "chrome": r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    "edge": r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    "spotify": r"C:\Users\HS\AppData\Roaming\Spotify\Spotify.exe",
    "zoom": "zoommtg:",
    "claude": _find_claude_exe(),
    "claude ai": _find_claude_exe(),
    "cloud": _find_claude_exe(),
    "lord": _find_claude_exe(),
    "utorrent": r"C:\Users\HS\AppData\Roaming\uTorrent\uTorrent.exe",
    "winrar": r"C:\Program Files\WinRAR\WinRAR.exe",
    "malwarebytes": r"C:\Program Files\Malwarebytes\Anti-Malware\Malwarebytes.exe",
    "task manager": "taskmgr",
    "snipping tool": "snippingtool",
    "settings": "ms-settings:",
    "control panel": "control",
    "special wordlist": 'notepad "' + WORDLIST_PATH + '"',
    "special word list": 'notepad "' + WORDLIST_PATH + '"',
    "wordlist": 'notepad "' + WORDLIST_PATH + '"',
    "word list": 'notepad "' + WORDLIST_PATH + '"',
    "dictionary": 'notepad "' + WORDLIST_PATH + '"',
}

FAST_SITES = {
    "youtube": "https://www.youtube.com",
    "google": "https://www.google.com",
    "gmail": "https://mail.google.com",
    "chatgpt": "https://chatgpt.com",
    "facebook": "https://www.facebook.com",
    "instagram": "https://www.instagram.com",
    "twitter": "https://x.com", "x": "https://x.com",
    "reddit": "https://www.reddit.com",
    "netflix": "https://www.netflix.com",
    "spotify web": "https://open.spotify.com",
    "claude web": "https://claude.ai",
    "maps": "https://maps.google.com",
    "whatsapp web": "https://web.whatsapp.com",
    "github": "https://github.com",
    "stack overflow": "https://stackoverflow.com",
    "linkedin": "https://www.linkedin.com",
    "tiktok": "https://www.tiktok.com",
}

SEARCH_URLS = {
    "google": "https://www.google.com/search?q={q}",
    "youtube": "https://www.youtube.com/results?search_query={q}",
    "amazon": "https://www.amazon.com/s?k={q}",
    "ebay": "https://www.ebay.com/sch/i.html?_nkw={q}",
    "wikipedia": "https://en.wikipedia.org/wiki/Special:Search?search={q}",
    "wiki": "https://en.wikipedia.org/wiki/Special:Search?search={q}",
    "reddit": "https://www.reddit.com/search/?q={q}",
    "pinterest": "https://www.pinterest.com/search/pins/?q={q}",
    "imdb": "https://www.imdb.com/find/?q={q}",
    "maps": "https://www.google.com/maps/search/{q}",
    "google maps": "https://www.google.com/maps/search/{q}",
    "linkedin": "https://www.linkedin.com/search/results/all/?keywords={q}",
    "twitter": "https://x.com/search?q={q}",
    "x": "https://x.com/search?q={q}",
    "tiktok": "https://www.tiktok.com/search?q={q}",
    "facebook": "https://www.facebook.com/search/top?q={q}",
    "instagram": "https://www.instagram.com/web/search/topsearch/?q={q}",
    "twitch": "https://www.twitch.tv/search?term={q}",
    "github": "https://github.com/search?q={q}",
    "stack overflow": "https://stackoverflow.com/search?q={q}",
    "chatgpt": "https://chatgpt.com/?q={q}",
    "claude web": "https://claude.ai/new?q={q}",
    "claude": "https://claude.ai/new?q={q}",
    "netflix": "https://www.netflix.com/search?q={q}",
    "spotify web": "https://open.spotify.com/search/{q}",
    "goodreads": "https://www.goodreads.com/search?q={q}",
    "quora": "https://www.quora.com/search?q={q}",
    "medium": "https://medium.com/search?q={q}",
    "etsy": "https://www.etsy.com/search?q={q}",
    "aliexpress": "https://www.aliexpress.com/wholesale?SearchText={q}",
    "shein": "https://www.shein.com/pdsearch/{q}/",
}

PROMPT_TARGETS = {
    "claude": ("app", FAST_APPS["claude"]),
    "devin": ("app", DEVIN),
    "chatgpt": ("web", "https://chatgpt.com"),
    "gemini": ("web", "https://gemini.google.com/app"),
    "copilot": ("web", "https://copilot.microsoft.com"),
    "perplexity": ("web", "https://www.perplexity.ai"),
}

STOP_PHRASES = (
    "stop", "go to sleep", "shut down", "shutdown", "exit", "quit",
    "that's all", "thats all", "goodbye", "bye", "go away",
)

# Canned replies for normal talk — instant, no LLM needed
FAST_QA = {
    "can you hear me": "Yes, I hear you loud and clear.",
    "do you hear me": "Yes, I hear you loud and clear.",
    "are you there": "Yes, I'm here.",
    "you there": "Yes, I'm here.",
    "how are you": "Running smooth. What do you need?",
    "what's up": "Not much — ready when you are.",
    "whats up": "Not much — ready when you are.",
    "thank you": "Anytime.",
    "thanks": "Anytime.",
    "who are you": "I'm Aegis, your personal assistant.",
    "what's your name": "I'm Aegis.",
    "whats your name": "I'm Aegis.",
    "what is your name": "I'm Aegis.",
    "what can you do": "I can open apps and websites, run commands, manage files, search the web, and control your PC. Just hold Ctrl+Insert and tell me.",
    "help": "Hold Ctrl+Insert and tell me what you need. Say common things like open YouTube, what time is it, or create a file.",
}

CREATE_NO_WINDOW = 0x08000000
CONFIG_PATH = _j("config.toml")


def set_config_value(key: str, value: str) -> bool:
    """Rewrite `key = value` in config.toml. Returns True if changed."""
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            src = f.read()
        new = re.sub(rf"^{re.escape(key)}\s*=.*$", f"{key} = {value}", src, flags=re.M)
        if new == src:
            return False
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            f.write(new)
        return True
    except OSError:
        return False


def beep(freq: float = 880.0, duration: float = 0.15, volume: float = 0.5) -> None:
    t = np.linspace(0, duration, int(24000 * duration), endpoint=False)
    sd.play(np.sin(2 * np.pi * freq * t).astype(np.float32) * volume, 24000)
    sd.wait()


def _rms(data: bytes) -> float:
    arr = np.frombuffer(data, dtype=np.int16).astype(np.float32)
    if arr.size == 0:
        return 0.0
    return float(np.sqrt(np.mean(arr * arr)))


def load_wordlist() -> list[str]:
    """Words/phrases Aegis should recognize — one per line in special-wordlist.txt."""
    try:
        with open(WORDLIST_PATH, encoding="utf-8") as f:
            return [
                ln.strip() for ln in f
                if ln.strip() and not ln.startswith("=")
                and not ln.strip().endswith(":") and len(ln.strip()) <= 45
            ]
    except OSError:
        return []


def load_memory() -> list:
    """Facts Aegis remembers about the user — one per line."""
    try:
        with open(MEMORY_PATH, encoding="utf-8") as f:
            return [ln.strip() for ln in f if ln.strip()]
    except OSError:
        return []


def save_memory(lines: list) -> None:
    with open(MEMORY_PATH, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + ("\n" if lines else ""))


def add_memory(fact: str) -> str:
    """Store a fact. Returns the stored line."""
    fact = fact.strip().rstrip(".")
    m = re.match(r"^my name is\s+(.+)$", fact, re.I)
    if m:
        fact = f"The user's name is {m.group(1).strip().rstrip('.')}"
    lines = load_memory()
    low = fact.lower()
    if "name is" in low:
        lines = [ln for ln in lines if "name is" not in ln.lower()]
    if low not in [ln.lower() for ln in lines]:
        lines.append(fact)
        save_memory(lines)
    return fact


def forget_memory(term: str) -> int:
    """Remove memory lines containing term. Returns count removed."""
    lines = load_memory()
    kept = [ln for ln in lines if term.lower() not in ln.lower()]
    removed = len(lines) - len(kept)
    if removed:
        save_memory(kept)
    return removed


# ---------------- Contacts ----------------
CONTACTS_PATH = _j("aegis-contacts.txt")


def _contacts_load() -> list:
    """[(name, number)] from 'name = +123...' lines."""
    out = []
    try:
        with open(CONTACTS_PATH, encoding="utf-8") as f:
            for ln in f:
                ln = ln.strip()
                if not ln or ln.startswith("#"):
                    continue
                m = re.match(r"^(.+?)(?:=|:)\s*([+\d][\d\s\-()]{5,})\s*$", ln)
                if m:
                    num = re.sub(r"[^\d+]", "", m.group(2))
                    if len(re.sub(r"\D", "", num)) >= 6:
                        out.append((m.group(1).strip(), num))
    except OSError:
        pass
    return out


def _contacts_save(entries: list) -> None:
    with open(CONTACTS_PATH, "w", encoding="utf-8") as f:
        f.write("# Aegis contacts — one per line:  name = +countrycode number\n")
        for name, num in entries:
            f.write(f"{name} = {num}\n")


def _contact_find(name: str):
    """Exact then fuzzy match. Returns (name, number) or None."""
    entries = _contacts_load()
    low = name.strip().lower().strip(".")
    for n, num in entries:
        if n.lower() == low:
            return n, num
    for n, num in entries:
        if low in n.lower() or n.lower() in low:
            return n, num
    return None


# ---------------- Named links ----------------
LINKS_PATH = _j("aegis-links.txt")


def _links_load() -> list:
    """[(name, url)] from 'name = https://...' lines."""
    out = []
    try:
        with open(LINKS_PATH, encoding="utf-8") as f:
            for ln in f:
                ln = ln.strip()
                if not ln or ln.startswith("#"):
                    continue
                m = re.match(r"^(.+?)(?:=|:)\s*(https?://\S+|www\.\S+)\s*$", ln)
                if m:
                    out.append((m.group(1).strip(), m.group(2).strip()))
    except OSError:
        pass
    return out


def _links_save(entries: list) -> None:
    with open(LINKS_PATH, "w", encoding="utf-8") as f:
        f.write("# Aegis links — one per line:  name = https://address\n")
        for name, url in entries:
            f.write(f"{name} = {url}\n")


def _link_find(name: str):
    """Exact then fuzzy match. Returns (name, url) or None."""
    entries = _links_load()
    low = name.strip().lower().strip(".")
    for n, u in entries:
        if n.lower() == low:
            return n, u
    for n, u in entries:
        if low in n.lower() or n.lower() in low:
            return n, u
    return None


def _norm_spoken_url(raw: str) -> str:
    """Turn 'https colon slash slash x dot com' into 'https://x.com'."""
    u = " " + raw.strip().lower() + " "
    u = u.replace(" colon slash slash ", "://")
    u = u.replace(" colon slash ", ":/")
    u = u.replace(" colon ", ":")
    u = u.replace(" slash slash ", "//")
    u = u.replace(" slash ", "/")
    u = u.replace(" dot ", ".")
    u = u.replace(" dash ", "-").replace(" underscore ", "_")
    u = u.replace(" ", "")
    u = u.replace("http//", "http://").replace("https//", "https://")
    if u.startswith("www."):
        u = "http://" + u
    if not re.match(r"^https?://", u):
        u = "https://" + u
    return u


def _whatsapp_call(number: str, video: bool = False) -> str:
    """Open the WhatsApp chat for a number, then auto-click the call button.
    Returns 'calling' | 'chat' | 'fail'."""
    digits = re.sub(r"\D", "", number)
    if len(digits) < 6:
        return "fail"
    opened = False
    for uri in (f"whatsapp://send?phone={digits}", f"https://wa.me/{digits}"):
        try:
            os.startfile(uri)
            opened = True
            break
        except Exception:
            continue
    if not opened:
        return "fail"
    threading.Thread(target=_wa_click_call, args=(video,), daemon=True).start()
    return "calling"


def _wa_click_call(video: bool) -> None:
    """After a WhatsApp chat opens, find and click the call/video icon.
    Vision grid-locate first (icons have no text), OCR fallback."""
    time.sleep(6)  # let the chat window load
    target = ("the video call camera icon in the WhatsApp chat header"
              if video else
              "the voice call phone icon in the WhatsApp chat header")
    hit = None
    if _vlm_available():
        try:
            v = _vision_locate(target)
            if v:
                hit = (v[0], v[1], "call")
        except Exception as exc:
            print(f"[wa call vision error] {exc}", flush=True)
    if not hit:
        for label in (("video call", "video") if video else ("voice call", "call", "phone")):
            hit = _ocr_find(label)
            if hit:
                break
    if hit:
        _click(hit[0], hit[1])
        print(f"[wa] clicked {'video ' if video else ''}call at {hit[0]},{hit[1]}", flush=True)


# ---------------- Volume + Bluetooth ----------------
def _master_volume():
    try:
        from pycaw.pycaw import AudioUtilities
        return AudioUtilities.GetSpeakers().EndpointVolume
    except Exception:
        return None


def _ep_volume(device):
    try:
        from ctypes import POINTER, cast
        from pycaw.api.endpointvolume import IAudioEndpointVolume
        return cast(device.EndpointVolume, POINTER(IAudioEndpointVolume))
    except Exception:
        return None


def _audio_devices(flow: int):
    """flow: 0 = render (speakers), 1 = capture (mics). Active devices only."""
    try:
        from pycaw.pycaw import AudioUtilities
        return AudioUtilities.GetAllDevices(data_flow=flow, device_state=1)
    except Exception:
        return []


def _default_audio_device(flow: int):
    """Default active endpoint: flow 0 = render, 1 = capture. Returns AudioDevice."""
    try:
        from pycaw.pycaw import AudioUtilities
        enum = AudioUtilities.GetDeviceEnumerator()
        imm = enum.GetDefaultAudioEndpoint(flow, 0)  # eConsole role
        return AudioUtilities.CreateDevice(imm)
    except Exception:
        devs = _audio_devices(flow)
        return devs[0] if devs else None


def _default_capture():
    return _default_audio_device(1)


def _default_render():
    try:
        from pycaw.pycaw import AudioUtilities
        return AudioUtilities.GetSpeakers()
    except Exception:
        return _default_audio_device(0)


def _set_audio_default(device) -> bool:
    try:
        from pycaw.pycaw import AudioUtilities
        AudioUtilities.SetDefaultDevice(device.id)
        return True
    except Exception:
        return False


def _audio_device_names(flow: int) -> list[str]:
    out = []
    for d in _audio_devices(flow):
        try:
            out.append(d.FriendlyName)
        except Exception:
            pass
    return out


def _find_audio_device(query: str, flow: int):
    """Fuzzy-match a spoken device name against active endpoints."""
    q = re.sub(r"[^a-z0-9 ]", "", query.lower())
    qwords = [w for w in q.split() if w]
    if not qwords:
        return None
    best, best_score = None, 0
    for d in _audio_devices(flow):
        try:
            name = d.FriendlyName.lower()
        except Exception:
            continue
        score = sum(1 for w in qwords if w in name)
        # penalize headset/hands-free variants unless asked for
        if score > best_score:
            best, best_score = d, score
    return best if best_score > 0 else None


def _mic_mute(muted: bool):
    dev = _default_capture()
    if dev is None:
        return False
    vol = _ep_volume(dev)
    if vol is None:
        return False
    vol.SetMute(1 if muted else 0, None)
    return True


def _speaker_mute(muted: bool):
    vol = _master_volume()
    if vol is None:
        return False
    vol.SetMute(1 if muted else 0, None)
    return True


def _bt_paired(name: str) -> str | None:
    """Find a paired Bluetooth device by name fragment. Returns FriendlyName."""
    try:
        safe = name.replace("'", "''")
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             f"Get-PnpDevice -Class Bluetooth | Where-Object {{$_.FriendlyName -match '{safe}' -and $_.FriendlyName -notmatch 'Transport|RFCOMM|Enumerator|Radio|LE '}} | Select-Object -First 1 -ExpandProperty FriendlyName"],
            capture_output=True, text=True, timeout=15,
            creationflags=CREATE_NO_WINDOW,
        )
        lines = [ln.strip() for ln in out.stdout.splitlines() if ln.strip()]
        return lines[-1] if lines else None
    except Exception:
        return None


# ---------------- Opera GX side profiles (stations) ----------------
OPERA_GX_EXE = r"C:\Users\HS\AppData\Local\Programs\Opera GX\opera.exe"
_GX_PROFILES_DIR = os.path.join(
    os.environ.get("APPDATA", ""), "Opera Software", "Opera GX Stable", "_side_profiles"
)


BT_TOGGLE_PS1 = _j("bt-toggle.ps1")


# ---------------- Timers / notes / macros / files ----------------
NOTES_PATH = _j("aegis-notes.txt")
MACROS_PATH = _j("aegis-macros.txt")
TIMERS: list = []
_STOPWATCH: dict = {}
_MACRO_DEPTH = 0
_SPEAK_FN = None  # set inside main() once speak() exists
_RECORDING = threading.Event()
_SPEAKING_EV = threading.Event()
_CANCEL = threading.Event()        # set on interrupt — long ops poll this
_BARGE = threading.Event()         # set to kill TTS playback externally
_ACTIVE_JOBS: list = []            # live agent jobs, for wake-word cancel


def _say(text: str) -> None:
    print_say(text)
    fn = _SPEAK_FN
    if fn:
        try:
            fn(text)
        except Exception:
            pass


_NUM_WORDS = {"zero": 0, "one": 1, "a": 1, "an": 1, "two": 2, "three": 3,
              "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
              "nine": 9, "ten": 10, "eleven": 11, "twelve": 12,
              "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16,
              "seventeen": 17, "eighteen": 18, "nineteen": 19, "twenty": 20,
              "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60,
              "seventy": 70, "eighty": 80, "ninety": 90, "hundred": 100}


def _spoken_num(text: str):
    total = 0
    for w in text.split():
        if w.isdigit():
            total += int(w)
        elif w in _NUM_WORDS:
            total += _NUM_WORDS[w]
        else:
            return None
    return total if total > 0 else None


def _notes_add(text: str) -> None:
    with open(NOTES_PATH, "a", encoding="utf-8") as f:
        f.write(f"{datetime.now():%Y-%m-%d %H:%M} — {text}\n")


def _notes_list() -> list:
    try:
        with open(NOTES_PATH, encoding="utf-8") as f:
            return [ln.strip() for ln in f if ln.strip()]
    except OSError:
        return []


def _macros_load() -> dict:
    out = {}
    try:
        with open(MACROS_PATH, encoding="utf-8") as f:
            for ln in f:
                ln = ln.rstrip("\n")
                if "=" in ln:
                    k, v = ln.split("=", 1)
                    out[k.strip().lower()] = v.strip()
    except OSError:
        pass
    return out


def _macros_save(d: dict) -> None:
    with open(MACROS_PATH, "w", encoding="utf-8") as f:
        for k, v in d.items():
            f.write(f"{k}={v}\n")


def _find_user_file(query: str) -> str | None:
    """Search Desktop/Documents/Downloads/Pictures for a filename fragment."""
    q = query.lower().strip()
    roots = []
    for env in ("USERPROFILE",):
        base = os.environ.get(env, "")
        if base:
            roots += [os.path.join(base, d) for d in
                      ("Desktop", "Documents", "Downloads", "Pictures")]
    best = None
    for root in roots:
        if not os.path.isdir(root):
            continue
        for dirpath, _dirs, files in os.walk(root):
            # prune deep/system dirs to stay fast
            depth = dirpath[len(root):].count(os.sep)
            if depth > 6:
                _dirs[:] = []
                continue
            for fn in files:
                low = fn.lower()
                if q in low or q in os.path.splitext(low)[0]:
                    p = os.path.join(dirpath, fn)
                    # prefer shallowest + shortest name
                    score = (depth, len(p))
                    if best is None or score < best[0]:
                        best = (score, p)
            if best is not None and best[0][0] == 0:
                break
    return best[1] if best else None


def _known_folder(name: str) -> str | None:
    return {
        "desktop": "shell:Desktop", "documents": "shell:Personal",
        "downloads": "shell:Downloads", "pictures": "shell:My Pictures",
        "music": "shell:My Music", "videos": "shell:My Video",
    }.get(name)


# ---------------- Window management (ctypes, no pywin32) ----------------
WM_CLOSE = 0x0010
SW_MINIMIZE, SW_MAXIMIZE, SW_RESTORE = 6, 3, 9


def _fg_hwnd() -> int:
    return _u32.GetForegroundWindow()


def _win_title(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(512)
    _u32.GetWindowTextW(hwnd, buf, 512)
    return buf.value


def _fg_title() -> str:
    return _win_title(_fg_hwnd())


def _win_list() -> list:
    out = []
    WNDENUM = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    def _cb(hwnd, _lp):
        if _u32.IsWindowVisible(hwnd):
            t = _win_title(hwnd)
            if t.strip():
                out.append((hwnd, t))
        return True

    _u32.EnumWindows(WNDENUM(_cb), 0)
    return out


def _focus_hwnd(hwnd: int) -> bool:
    if _u32.IsIconic(hwnd):
        _u32.ShowWindowAsync(hwnd, SW_RESTORE)
    cur = _u32.GetForegroundWindow()
    if cur == hwnd:
        return True
    fg_tid = _u32.GetWindowThreadProcessId(cur, None)
    my_tid = _u32.GetWindowThreadProcessId(hwnd, None)
    _u32.AttachThreadInput(my_tid, fg_tid, True)
    _u32.keybd_event(0x12, 0, 0, 0)  # ALT unlocks SetForegroundWindow
    _u32.keybd_event(0x12, 0, KEYEVENTF_KEYUP, 0)
    ok = bool(_u32.SetForegroundWindow(hwnd))
    _u32.AttachThreadInput(my_tid, fg_tid, False)
    return ok


def _switch_to_window(fragment: str) -> str | None:
    frag = fragment.lower()
    for hwnd, title in _win_list():
        if frag in title.lower():
            if _focus_hwnd(hwnd):
                return title
    return None


def _clipboard_get() -> str:
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-Command", "Get-Clipboard -Raw"],
            capture_output=True, text=True, timeout=8,
            creationflags=CREATE_NO_WINDOW)
        return (r.stdout or "").strip()
    except Exception:
        return ""


# ---------------- Weather / stats / DND / screenshot ----------------
def _weather(city: str = "") -> str:
    import urllib.request
    url = "https://wttr.in/" + (urllib.parse.quote(city) if city else "") + "?format=j1"
    try:
        import json as _json
        req = urllib.request.Request(url, headers={"User-Agent": "curl/8"})
        with urllib.request.urlopen(req, timeout=12) as r:
            data = _json.loads(r.read().decode("utf-8", "replace"))
        cur = data["current_condition"][0]
        desc = cur.get("weatherDesc", [{}])[0].get("value", "unknown")
        area = data.get("nearest_area", [{}])[0].get("areaName", [{}])[0].get("value", city or "your area")
        return (f"{area}: {desc}, {cur.get('temp_C','?')} degrees, "
                f"feels like {cur.get('FeelsLikeC','?')}. "
                f"Humidity {cur.get('humidity','?')} percent, "
                f"wind {cur.get('windspeedKmph','?')} kilometers per hour.")
    except Exception as exc:
        return f"I couldn't get the weather ({exc})."


def _pc_stats() -> str:
    try:
        import psutil
        cpu = psutil.cpu_percent(interval=0.4)
        mem = psutil.virtual_memory().percent
        disk = psutil.disk_usage("C:\\").percent
        parts = [f"CPU at {cpu:.0f} percent", f"memory at {mem:.0f} percent",
                 f"C drive at {disk:.0f} percent used"]
        bat = psutil.sensors_battery()
        if bat is not None:
            parts.append(f"battery at {bat.percent:.0f} percent" +
                         (" and charging" if bat.power_plugged else " and discharging"))
        else:
            parts.append("no battery detected")
        return ". ".join(parts) + "."
    except Exception as exc:
        return f"I couldn't read system stats ({exc})."


def _dnd_set(on: bool) -> bool:
    try:
        import winreg
        key = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"SOFTWARE\Microsoft\Windows\CurrentVersion\PushNotifications",
            0, winreg.KEY_SET_VALUE)
        winreg.SetValueEx(key, "ToastEnabled", 0, winreg.REG_DWORD, 0 if on else 1)
        winreg.CloseKey(key)
        return True
    except Exception:
        return False


def _screenshot() -> str | None:
    try:
        from PIL import ImageGrab
        d = _j("screenshots")
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, datetime.now().strftime("aegis_%Y%m%d_%H%M%S.png"))
        ImageGrab.grab().save(p)
        return p
    except Exception:
        return None


# ---------------- Wake word: "hey aegis" popup ----------------
_POPUP_Q: queue.Queue = queue.Queue()
_WAKE = {"on": True, "model": None, "thread": None}
# Armed command: after "hey aegis", the listener keeps capturing the NEXT
# thing you say — pressing Ctrl+Insert then runs that text instantly.
_ARMED = {"awaiting": False, "until": 0.0, "pcm": []}
_DICTATION = {"on": False}  # voice-typing mode: PTT transcribes → types text
_WAKE_STREAM_OPEN = threading.Event()  # set while wake listener holds the mic


def _dictation_type(text: str) -> bool:
    """Dictation mode: type the transcript into the focused window instead of
    running it as a command. Returns True if it consumed the utterance."""
    if not _DICTATION["on"]:
        return False
    if re.match(r"^(?:dictation\s+(?:off|stop)|stop\s+dictation|exit\s+dictation|"
                r"turn\s+off\s+dictation|disable\s+dictation)\b",
                text.strip().lower()):
        return False  # let the command handler switch dictation off
    typed = re.sub(r"\s+", " ", text).strip()
    typed = re.sub(r"\bnew\s+line\b", "\n", typed)
    typed = re.sub(r"\bnew\s+paragraph\b", "\n\n", typed)
    if not typed:
        return True
    _paste_text(typed + " ", delay=0.2, press_enter=False)
    print(f"[dictation] typed: {typed[:80]}", flush=True)
    return True


# ---------------- Rem reminders: persistent spoken alerts ----------------
_REM_PATH = _j("aegis-reminders.json")
_rem_lock = threading.Lock()


def _rem_load() -> list:
    try:
        with open(_REM_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return []


def _rem_save(items: list) -> None:
    try:
        with open(_REM_PATH, "w", encoding="utf-8") as f:
            json.dump(items, f)
    except Exception:
        pass


def _next_clock(h: int, mi: int, force_tomorrow: bool = False) -> float:
    now = datetime.now()
    cand = now.replace(hour=h, minute=mi, second=0, microsecond=0)
    if force_tomorrow or cand.timestamp() <= time.time():
        cand = cand.fromtimestamp(cand.timestamp() + 86400)
    return cand.timestamp()


def _rem_next_daily(clock_hhmm: str):
    try:
        hh, mm = clock_hhmm.split(":")
        return _next_clock(int(hh), int(mm))
    except Exception:
        return None


def _rem_schedule(item: dict) -> None:
    delay = max(1.0, float(item.get("fire_at", 0)) - time.time())
    tm = threading.Timer(delay, _rem_fire, args=(dict(item),))
    tm.daemon = True
    tm.start()


def _rem_fire(item: dict) -> None:
    _say(f"Reminder: {item.get('text', '')}.")
    try:
        beep(1200, 0.25, 0.5)
    except Exception:
        pass
    with _rem_lock:
        items = [i for i in _rem_load()
                 if not (i.get("id") == item.get("id") and abs(i.get("fire_at", 0) - item.get("fire_at", 0)) < 2)]
        if item.get("repeat") == "daily":
            nxt = _rem_next_daily(item.get("clock", "09:00"))
            if nxt:
                item["fire_at"] = nxt
                items.append(item)
                _rem_save(items)
                _rem_schedule(item)
                return
        _rem_save(items)


def _rem_add(text: str, fire_at: float, repeat=None, clock=None) -> dict:
    with _rem_lock:
        items = _rem_load()
        item = {"id": int(time.time() * 1000) % 1000000, "text": text,
                "fire_at": fire_at, "repeat": repeat, "clock": clock}
        items.append(item)
        _rem_save(items)
    _rem_schedule(item)
    return item


def _rem_boot() -> None:
    for item in _rem_load():
        if item.get("repeat") == "daily":
            nxt = _rem_next_daily(item.get("clock", "09:00"))
            if nxt:
                item["fire_at"] = nxt
        _rem_schedule(item)


def _rem_cancel(match: str = "") -> int:
    with _rem_lock:
        items = _rem_load()
        if match:
            kept = [i for i in items if match not in i.get("text", "").lower()]
        else:
            kept = []
        n = len(items) - len(kept)
        _rem_save(kept)
    return n


def _parse_duration(t: str):
    t = t.strip().lower()
    if "half" in t and "hour" in t:
        return 5400
    m = re.match(r"(.+?)\s*(hours?|hrs?|minutes?|mins?|seconds?|secs?)\b", t)
    if not m:
        return None
    num = _spoken_num(m.group(1).strip())
    if num is None:
        return None
    u = m.group(2)
    return num * (3600 if u.startswith("h") else 60 if u.startswith("m") else 1)


def _rem_parse_when(tail: str):
    """'in 10 minutes' / 'at 8pm' / 'tomorrow at 9' / 'every day at 8am'
    → dict(fire_at, repeat, clock) or None."""
    tail = tail.strip().lower().strip(".")
    m = re.match(r"^in\s+(.+)$", tail)
    if m:
        secs = _parse_duration(m.group(1))
        if secs:
            return {"fire_at": time.time() + secs}
    secs = _parse_duration(tail)
    if secs:
        return {"fire_at": time.time() + secs}
    daily = bool(re.match(r"^(?:every\s+day|daily|every\s+morning|every\s+night|each\s+day)\b", tail))
    tt = re.sub(r"^(?:every\s+day|daily|every\s+morning|every\s+night|each\s+day)\s*", "", tail)
    tomorrow = "tomorrow" in tt
    tt = tt.replace("tomorrow", "")
    if "noon" in tt:
        h, mi, ap = 12, 0, ""
    elif "midnight" in tt:
        h, mi, ap = 0, 0, ""
    else:
        m = re.search(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm|a\.m\.|p\.m\.)?", tt)
        if not m:
            return None
        h, mi = int(m.group(1)), int(m.group(2) or 0)
        ap = (m.group(3) or "").replace(".", "")
        if not (0 <= h <= 23 and 0 <= mi <= 59):
            return None
        if ap == "pm" and h < 12:
            h += 12
        elif ap == "am" and h == 12:
            h = 0
    fire = _next_clock(h, mi, force_tomorrow=tomorrow)
    return {"fire_at": fire, "repeat": "daily" if daily else None,
            "clock": f"{h:02d}:{mi:02d}"}


def _fmt_when(ts: float) -> str:
    dt = datetime.fromtimestamp(ts)
    today = datetime.now().date() == dt.date()
    day = "today" if today else "tomorrow" if (dt.date() - datetime.now().date()).days == 1 else dt.strftime("%a")
    return f"{day} at {dt.strftime('%I:%M %p').lstrip('0')}"


def _http_json(url: str, headers=None, timeout: int = 10):
    import urllib.request
    req = urllib.request.Request(url, headers=headers or {"User-Agent": "Aegis/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def _speak_later(text: str, chunk: int = 700) -> None:
    """Speak long text in the background, chopped into TTS-friendly pieces."""
    def _run():
        fn = _SAY_FN
        if not fn:
            return
        for i in range(0, len(text), chunk):
            try:
                fn(text[i:i + chunk])
            except Exception:
                pass
            time.sleep(0.3)
    threading.Thread(target=_run, daemon=True).start()


# ---------------- Form automation (web portals, logbooks, etc.) ----------------
def _form_fill_pos(pos, value: str, side: str = "below") -> bool:
    """Click the control at `pos` (label center) offset toward the input,
    then paste `value`. side='below' → input under label; 'right' → cell."""
    dx, dy = (0, 38) if side == "below" else (150, 0)
    _click(pos[0] + dx, pos[1] + dy)
    time.sleep(0.7)
    try:
        combo([0x11], 0x41)          # Ctrl+A — select existing text
        time.sleep(0.15)
        _set_clipboard(value)
        time.sleep(0.2)
        combo([0x11], 0x56)          # Ctrl+V
    except Exception as exc:
        print(f"[form fill error] {exc}", flush=True)
        return False
    return True


def _form_select_pos(pos, option: str) -> bool:
    """Open the dropdown under label `pos`, then click `option` in the list."""
    _click(pos[0], pos[1] + 38)      # dropdown control sits under its label
    time.sleep(1.2)
    opt = _ocr_find(option)
    if not opt and _vlm_available():
        try:
            v = _vision_locate(
                f"the dropdown menu option '{option}' that just opened")
            if v:
                opt = (v[0], v[1], option)
        except Exception:
            pass
    if not opt:
        return False
    _click(opt[0], opt[1])
    return True


_SAY_FN = None  # set alongside _SPEAK_FN for module-level long speech

_CITY_TZ = {
    "london": "Europe/London", "uk": "Europe/London", "england": "Europe/London",
    "new york": "America/New_York", "nyc": "America/New_York", "new york city": "America/New_York",
    "los angeles": "America/Los_Angeles", "la": "America/Los_Angeles", "san francisco": "America/Los_Angeles",
    "chicago": "America/Chicago", "toronto": "America/Toronto", "vancouver": "America/Vancouver",
    "dhaka": "Asia/Dhaka", "bangladesh": "Asia/Dhaka", "karachi": "Asia/Karachi", "pakistan": "Asia/Karachi",
    "delhi": "Asia/Kolkata", "mumbai": "Asia/Kolkata", "kolkata": "Asia/Kolkata", "india": "Asia/Kolkata",
    "singapore": "Asia/Singapore", "dubai": "Asia/Dubai", "uae": "Asia/Dubai",
    "paris": "Europe/Paris", "berlin": "Europe/Berlin", "france": "Europe/Paris", "germany": "Europe/Berlin",
    "tokyo": "Asia/Tokyo", "japan": "Asia/Tokyo", "seoul": "Asia/Seoul", "korea": "Asia/Seoul",
    "sydney": "Australia/Sydney", "australia": "Australia/Sydney", "melbourne": "Australia/Melbourne",
    "moscow": "Europe/Moscow", "russia": "Europe/Moscow", "istanbul": "Europe/Istanbul", "turkey": "Europe/Istanbul",
    "cairo": "Africa/Cairo", "egypt": "Africa/Cairo", "lagos": "Africa/Lagos", "nigeria": "Africa/Lagos",
    "saudi": "Asia/Riyadh", "riyadh": "Asia/Riyadh", "doha": "Asia/Qatar", "qatar": "Asia/Qatar",
}

_STOCK_MAP = {
    "apple": "aapl", "aapl": "aapl", "tesla": "tsla", "tsla": "tsla",
    "google": "googl", "alphabet": "googl", "microsoft": "msft", "msft": "msft",
    "amazon": "amzn", "netflix": "nflx", "meta": "meta", "facebook": "meta",
    "nvidia": "nvda", "amd": "amd", "intel": "intc", "samsung": "ssnlf",
    "sony": "sonyf", "toyota": "tm", "disney": "dis", "nike": "nke",
    "starbucks": "sbux", "coca cola": "ko", "coke": "ko", "pepsi": "pep",
    "jpmorgan": "jpm", "goldman": "gs", "visa": "v", "mastercard": "ma",
    "ibm": "ibm", "oracle": "orcl", "salesforce": "crm", "adobe": "adbe",
    "spotify": "spot", "shopify": "shop", "airbnb": "abnb", "uber": "uber",
}

_LANG_MAP = {
    "bengali": "bn", "bangla": "bn", "bn": "bn",
    "spanish": "es", "es": "es", "french": "fr", "fr": "fr", "français": "fr",
    "german": "de", "de": "de", "arabic": "ar", "ar": "ar",
    "hindi": "hi", "hi": "hi", "urdu": "ur", "ur": "ur",
    "chinese": "zh-CN", "mandarin": "zh-CN", "japanese": "ja", "ja": "ja",
    "korean": "ko", "ko": "ko", "portuguese": "pt", "pt": "pt",
    "russian": "ru", "ru": "ru", "turkish": "tr", "tr": "tr",
    "italian": "it", "it": "it", "dutch": "nl", "nl": "nl",
    "swedish": "sv", "sv": "sv", "polish": "pl", "pl": "pl",
    "thai": "th", "th": "th", "vietnamese": "vi", "vi": "vi",
}

_FX_CACHE = {"rates": None, "ts": 0.0}


def _fx_rates():
    if _FX_CACHE["rates"] and time.time() - _FX_CACHE["ts"] < 3600:
        return _FX_CACHE["rates"]
    data = _http_json("https://open.er-api.com/v6/latest/USD", timeout=10)
    rates = data.get("rates")
    if rates:
        _FX_CACHE["rates"] = rates
        _FX_CACHE["ts"] = time.time()
    return rates


def _popup_show() -> None:
    try:
        _POPUP_Q.put_nowait("show")
    except Exception:
        pass


def _popup_hide() -> None:
    try:
        _POPUP_Q.put_nowait("hide")
    except Exception:
        pass


def _popup_text(msg: str) -> None:
    try:
        _POPUP_Q.put_nowait(("text", msg))
    except Exception:
        pass


def _popup_thread() -> None:
    try:
        import tkinter as tk
        root = tk.Tk()
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        root.configure(bg="#0b0e14")

        CARD = "#0b0e14"
        TXT = "#e8eef7"
        DIM = "#8b98ad"

        border = tk.Frame(root, bg="#1a2233")
        border.pack()
        card = tk.Frame(border, bg=CARD)
        card.pack()

        # Siri-style: big glowing orb centered, wordmark + status below
        ORB = 120
        orb = tk.Canvas(card, width=ORB, height=ORB, bg=CARD,
                        highlightthickness=0)
        orb.pack(pady=(16, 4))
        title = tk.Label(card, text="AEGIS", fg="#38e1ff", bg=CARD,
                         font=("Segoe UI", 15, "bold"))
        title.pack()
        status = tk.Label(card, text="Listening…", fg=TXT, bg=CARD,
                          font=("Segoe UI", 10))
        status.pack()
        hint = tk.Label(card, text="tap Insert or hold Ctrl+Insert",
                        fg=DIM, bg=CARD, font=("Segoe UI", 8))
        hint.pack(pady=(0, 14))

        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight() - 140
        root.geometry(f"+{sw//2}+{sh}")
        root.withdraw()
        visible = {"v": False}

        def place():
            root.update_idletasks()
            w = root.winfo_width()
            root.geometry(f"+{(sw - w)//2}+{sh}")

        place()

        import math as _math
        CX = CY = ORB / 2

        def _beat(phase: float) -> float:
            """Heartbeat envelope 0..1: lub-dub over one ~1.1s cycle."""
            p = phase % 1.0
            lub = _math.exp(-(((p - 0.13) / 0.05) ** 2))
            dub = 0.55 * _math.exp(-(((p - 0.34) / 0.045) ** 2))
            return min(1.0, lub + dub)

        def draw_orb(t: float) -> None:
            orb.delete("all")
            # Siri-ish breathing + heartbeat
            breathe = 0.5 + 0.5 * _math.sin(t * 2.1)
            beat = _beat(t)
            env = 0.55 + 0.45 * beat
            r = 26 + 14 * env + 4 * breathe
            cx, cy = CX, CY
            # outer glow layers (dark -> cyan -> bright core)
            layers = [
                (r * 1.75, "#0a2f4a"),
                (r * 1.45, "#0e4a6e"),
                (r * 1.18, "#1495b8"),
                (r, "#38e1ff"),
                (r * 0.72, "#8ff0ff"),
                (r * 0.45, "#e6fdff"),
            ]
            for lr, col in layers:
                orb.create_oval(cx - lr, cy - lr, cx + lr, cy + lr,
                                fill=col, outline="")
            # specular highlight drifting slowly
            hx = cx + r * 0.35 * _math.cos(t * 0.9)
            hy = cy - r * 0.38 + r * 0.12 * _math.sin(t * 1.7)
            hr = r * 0.22
            orb.create_oval(hx - hr, hy - hr, hx + hr, hy + hr,
                            fill="#ffffff", outline="")

        beat_t0 = [None]

        def pulse(n=0):
            if visible["v"]:
                if beat_t0[0] is None:
                    beat_t0[0] = time.monotonic()
                t = time.monotonic() - beat_t0[0]
                draw_orb(t)
                root.after(50, lambda: pulse(n + 1))

        def show_popup():
            visible["v"] = True
            place()
            root.deiconify()
            pulse(0)

        def drain():
            try:
                while True:
                    cmd = _POPUP_Q.get_nowait()
                    if isinstance(cmd, tuple) and cmd[0] == "text":
                        status.configure(text=cmd[1])
                        if not visible["v"]:
                            show_popup()
                    elif cmd == "show" and not visible["v"]:
                        status.configure(text="Listening…")
                        show_popup()
                    elif cmd == "hide" and visible["v"]:
                        visible["v"] = False
                        root.withdraw()
            except queue.Empty:
                pass
            root.after(40, drain)

        drain()
        root.mainloop()
    except Exception as exc:
        print(f"[popup error] {exc}", flush=True)


def _wake_listener() -> None:
    """Background: transcribe mic in 3s chunks with a tiny Whisper model;
    on 'hey/hello aegis' show the Siri-style popup."""
    global _WAKE
    try:
        from faster_whisper import WhisperModel
        model = WhisperModel("tiny", device="cpu", compute_type="int8")
        _WAKE["model"] = model
        print("[wake] listener model ready", flush=True)
    except Exception as exc:
        print(f"[wake] model load failed: {exc}", flush=True)
        return
    def _aegis_word(w: str) -> bool:
        w = w.lower()
        if w in ("aegis", "egis"):
            return True
        # 'gis' deliberately excluded — Whisper hears it constantly in
        # normal speech ("this is", "yes") and it false-triggers the wake word.
        return len(w) >= 4 and difflib.SequenceMatcher(None, w, "aegis").ratio() >= 0.6

    def _wake_hit(text: str, require_greeting: bool = False) -> bool:
        """Strict: greeting+name, or a short utterance that IS the name.
        Kills hallucinated 'Aegis' inside long unrelated transcripts.
        require_greeting=True while Aegis speaks — stops self-trigger."""
        if not text:
            return False
        low = text.lower().strip()
        words = re.findall(r"[a-z]+", low)
        if not words:
            return False
        squashed = re.sub(r"[^a-z]", "", low)
        name_hit = ("aegis" in squashed or
                    any(_aegis_word(w) for w in words))
        # merged mishearings: "a gis"→agis, "a guest"→aguest, "age us"→ageus
        if not name_hit:
            _MERGED = {"agis", "aguest", "agist", "ageus", "ayegis", "hegus",
                       "hegus", "egas", "aegas", "hayes"}
            for i in range(len(words) - 1):
                if words[i] + words[i + 1] in _MERGED:
                    name_hit = True
                    break
        if not name_hit:
            return False
        greeted = bool(re.match(r"^(?:hey|hello|hi|yo|ok|okay|say|listen)\b", low))
        if require_greeting:
            return greeted
        # "hey aegis ..." always fires; bare/embedded name only if short
        return greeted or len(words) <= 3

    frames_per_chunk = int(3.5 * SAMPLE_RATE / CHUNK)
    cooldown = 0.0
    while True:
        if not _WAKE["on"]:
            time.sleep(1.0)
            continue
        # Accumulate one chunk, then RELEASE the mic before transcribing —
        # a second open input stream starves record_while_held and commands
        # come out empty ("didn't catch that").
        frames: list = []
        try:
            _WAKE_STREAM_OPEN.set()
            with sd.RawInputStream(samplerate=SAMPLE_RATE, channels=1,
                                   dtype="int16", blocksize=CHUNK) as stream:
                while len(frames) < frames_per_chunk:
                    # While armed we're EXPECTED to hear the command even
                    # with insert held — only real recording/TTS pauses us.
                    ptt_block = _ptt_busy() and not _ARMED["awaiting"]
                    if not _WAKE["on"] or _RECORDING.is_set() or ptt_block:
                        frames = []
                        break
                    raw, _ = stream.read(CHUNK)
                    b = bytes(raw)
                    frames.append(b)
                    # Feed the armed buffer per-chunk so insert press gets
                    # near-real-time audio (no 3.5s tail loss).
                    if _ARMED["awaiting"] and time.time() < _ARMED["until"]:
                        _ARMED["pcm"].append(b)
                        if len(_ARMED["pcm"]) > 640:  # ~19s cap
                            del _ARMED["pcm"][:-600]
            _WAKE_STREAM_OPEN.clear()
        except Exception as exc:
            _WAKE_STREAM_OPEN.clear()
            print(f"[wake] stream error: {exc}", flush=True)
            time.sleep(0.5)
            continue
        if not frames:
            # Mic is busy (PTT recording / TTS) — stay closed until it's free
            # instead of churning open/close cycles.
            while (_WAKE["on"] and (_RECORDING.is_set() or
                   (_ptt_busy() and not _ARMED["awaiting"]))):
                time.sleep(0.3)
            continue
        # Armed: pcm was already fed per-chunk above — just keep looping
        # (or expire the window). Skip wake transcription entirely.
        if _ARMED["awaiting"]:
            if time.time() < _ARMED["until"]:
                continue
            _ARMED.update({"awaiting": False, "pcm": []})
        now = time.time()
        ptt_block = _ptt_busy() and not _ARMED["awaiting"]
        if now < cooldown or _RECORDING.is_set() or ptt_block:
            continue
        try:
            pcm = np.frombuffer(b"".join(frames), dtype=np.int16).astype(np.float32) / 32768.0
            # Energy gate: skip Whisper entirely on silence — the listener
            # was transcribing every 3.5s around the clock and eating a full
            # CPU core, which is what made the whole PC lag.
            rms = float(np.sqrt(np.mean(pcm * pcm))) if pcm.size else 0.0
            peak = float(np.max(np.abs(pcm))) if pcm.size else 0.0
            if rms < 0.005 and peak < 0.08:
                continue
            segs, _ = model.transcribe(pcm, beam_size=1, vad_filter=True,
                                       vad_parameters={"threshold": 0.2},
                                       hotwords="hey aegis hello",
                                       condition_on_previous_text=False)
            segs_list = list(segs)
            text = " ".join(s.text for s in segs_list).strip()
        except Exception:
            continue
        speaking = _SPEAKING_EV.is_set()
        if _wake_hit(text, require_greeting=speaking):
            cooldown = time.time() + 12.0
            _ARMED["until"] = time.time() + 25.0
            _ARMED["awaiting"] = True
            _ARMED["pcm"] = []
            # Interrupt whatever Aegis is doing — stop speech, cancel
            # running jobs, abort long operations — then listen.
            _CANCEL.set()
            _BARGE.set()
            for j in list(_ACTIVE_JOBS):
                j["cancelled"] = True
            _ACTIVE_JOBS.clear()
            try:
                import sounddevice as _sd
                _sd.stop()
            except Exception:
                pass
            print(f"[wake] heard: {text!r} (interrupt)", flush=True)
            _popup_show()
            beep(1568, 0.15, 0.35)
            threading.Timer(15.0, _popup_hide).start()
            # "hey aegis open spotify" — command spoken in the same breath:
            # seed the buffer isn't possible retroactively, so just note it —
            # the next chunk will capture the command naturally.


def _ptt_busy() -> bool:
    try:
        return bool(_u32.GetAsyncKeyState(VK_INSERT) & 0x8000)
    except Exception:
        return False


def _bt_radio(state: str) -> str:
    """Toggle/query the Bluetooth radio via WinRT Radio API.
    state: 'On' | 'Off' | 'Query'. Returns script output."""
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
             "-File", BT_TOGGLE_PS1, "-State", state],
            capture_output=True, text=True, timeout=25,
            creationflags=CREATE_NO_WINDOW)
        return (r.stdout or "").strip()
    except Exception as exc:
        return f"error: {exc}"


def _bt_connect_click(dev: str) -> None:
    """Open Bluetooth settings, OCR the device row, click its Connect button."""
    try:
        os.startfile("ms-settings:bluetooth")
    except OSError:
        return
    time.sleep(4.5)
    global _OCR_ENGINE
    try:
        from PIL import ImageGrab
        import numpy as np
        from rapidocr_onnxruntime import RapidOCR

        img = ImageGrab.grab()
        w, _h = img.size
        scale = min(1.0, 1600 / w)
        if scale < 1.0:
            img = img.resize((int(w * scale), int(img.size[1] * scale)))
        if _OCR_ENGINE is None:
            _OCR_ENGINE = RapidOCR()
        result, _ = _OCR_ENGINE(np.array(img))
        if not result:
            return
        items = []
        for box, text, _score in result:
            t = (text or "").strip()
            if not t:
                continue
            cx = sum(p[0] for p in box) / 4 / scale
            cy = sum(p[1] for p in box) / 4 / scale
            items.append((t, cx, cy))
        dlow = dev.lower()
        dev_words = [w2 for w2 in re.split(r"\W+", dlow) if len(w2) > 2]
        name_hit = None
        for t, x, y in items:
            tl = t.lower()
            if dlow in tl or (dev_words and all(w2 in tl for w2 in dev_words)) or tl in dlow:
                name_hit = (x, y)
                break
        connects = [(t, x, y) for t, x, y in items if t.lower() in ("connect", "connect.", "")]
        connected = [(t, x, y) for t, x, y in items
                     if "connected" in t.lower() and (name_hit is None or abs(y - name_hit[1]) < 60)]
        if connected:
            print(f"[bt] {dev} already shows connected", flush=True)
            return
        if name_hit and connects:
            # Connect button sits on the same row, to the right of the name
            same_row = [c for c in connects if abs(c[2] - name_hit[1]) < 50 and c[1] > name_hit[0]]
            pick = same_row[0] if same_row else min(connects, key=lambda c: abs(c[2] - name_hit[1]))
        elif connects:
            pick = connects[0]
        else:
            print("[bt] no Connect button found on settings page", flush=True)
            return
        _click(pick[1], pick[2])
        print(f"[bt] clicked Connect for {dev}", flush=True)
    except Exception as exc:
        print(f"[bt connect error] {exc}", flush=True)


def _gx_profiles() -> dict:
    """{station_name_lower: profile_id} from Opera GX side profiles."""
    out = {}
    try:
        for d in os.listdir(_GX_PROFILES_DIR):
            dpath = os.path.join(_GX_PROFILES_DIR, d)
            if not os.path.isdir(dpath):
                continue
            for f in os.listdir(dpath):
                if f.endswith("_sideprofile.json"):
                    try:
                        with open(os.path.join(dpath, f), encoding="utf-8") as fh:
                            name = json.load(fh).get("name", "").strip()
                        if name:
                            out[name.lower()] = d
                    except Exception:
                        pass
    except OSError:
        pass
    return out


CDP_PORT = 9333


def _gx_launch(profile_id: str, url: str | None = None) -> bool:
    args = [OPERA_GX_EXE, "--side-profile-name=" + profile_id,
            "--with-feature:side-profiles", "--no-default-browser-check",
            f"--remote-debugging-port={CDP_PORT}"]
    if url:
        args.append(url)
    try:
        subprocess.Popen(args, creationflags=CREATE_NO_WINDOW)
        return True
    except OSError:
        return False


def _open_url(url: str) -> bool:
    """Open a web URL in the Opera GX 'tareef' station — the default
    browser for everything Aegis opens. Falls back to os.startfile."""
    try:
        gx = _gx_profiles()
        pid = gx.get("tareef") or next(
            (v for k, v in gx.items() if "tareef" in k), None)
        if pid and _gx_launch(pid, url):
            return True
    except Exception:
        pass
    try:
        os.startfile(url)
        return True
    except OSError:
        return False


# ---------------- Saved logins ----------------
CREDENTIALS_PATH = _j("aegis-credentials.txt")
LOGIN_SITES = {
    "instagram": "https://www.instagram.com/accounts/login/",
    "insta": "https://www.instagram.com/accounts/login/",
    "ig": "https://www.instagram.com/accounts/login/",
    "gmail": "https://accounts.google.com/ServiceLogin?service=mail&continue=https://mail.google.com/mail/",
    "google": "https://accounts.google.com/",
    "google mail": "https://accounts.google.com/ServiceLogin?service=mail&continue=https://mail.google.com/mail/",
    "facebook": "https://www.facebook.com/login",
    "fb": "https://www.facebook.com/login",
    "messenger": "https://www.messenger.com/",
    "fb messenger": "https://www.messenger.com/",
    "twitter": "https://x.com/i/flow/login",
    "x": "https://x.com/i/flow/login",
    "tiktok": "https://www.tiktok.com/login",
    "snapchat": "https://accounts.snapchat.com/accounts/login",
    "discord": "https://discord.com/login",
    "reddit": "https://www.reddit.com/login/",
    "linkedin": "https://www.linkedin.com/login",
    "github": "https://github.com/login",
    "spotify": "https://accounts.spotify.com/en/login",
    "netflix": "https://www.netflix.com/login",
    "amazon": "https://www.amazon.com/ap/signin",
    "outlook": "https://login.live.com/",
    "hotmail": "https://login.live.com/",
    "whatsapp web": "https://web.whatsapp.com/",
    "paypal": "https://www.paypal.com/signin",
}

LOGOUT_URLS = {
    "instagram": "https://www.instagram.com/accounts/logout/",
    "insta": "https://www.instagram.com/accounts/logout/",
    "ig": "https://www.instagram.com/accounts/logout/",
    "gmail": "https://accounts.google.com/Logout",
    "google": "https://accounts.google.com/Logout",
    "google mail": "https://accounts.google.com/Logout",
    "facebook": "https://www.facebook.com/logout.php",
    "fb": "https://www.facebook.com/logout.php",
    "messenger": "https://www.facebook.com/logout.php",
    "fb messenger": "https://www.facebook.com/logout.php",
    "twitter": "https://x.com/logout",
    "x": "https://x.com/logout",
    "tiktok": "https://www.tiktok.com/logout",
    "snapchat": "https://accounts.snapchat.com/accounts/logout",
    "reddit": "https://www.reddit.com/logout",
    "linkedin": "https://www.linkedin.com/uas/logout",
    "github": "https://github.com/logout",
    "spotify": "https://www.spotify.com/logout/",
    "amazon": "https://www.amazon.com/gp/flex/sign-out.html",
    "outlook": "https://login.live.com/logout.srf",
    "hotmail": "https://login.live.com/logout.srf",
    "whatsapp web": "https://web.whatsapp.com/logout",
    "paypal": "https://www.paypal.com/signout",
}


def _creds_load() -> dict:
    """{site_lower: (username, password)} from 'site = user = pass' lines."""
    out = {}
    try:
        with open(CREDENTIALS_PATH, encoding="utf-8") as f:
            for ln in f:
                ln = ln.strip()
                if not ln or ln.startswith("#") or "=" not in ln:
                    continue
                parts = [p.strip() for p in ln.split("=", 2)]
                if len(parts) == 3 and parts[1] and parts[2]:
                    out[parts[0].lower()] = (parts[1], parts[2])
    except OSError:
        pass
    return out


def _creds_save(creds: dict) -> None:
    with open(CREDENTIALS_PATH, "w", encoding="utf-8") as f:
        f.write("# Aegis saved logins — site = username = password\n")
        for site, (user, pw) in creds.items():
            f.write(f"{site} = {user} = {pw}\n")


def _creds_find(site: str):
    creds = _creds_load()
    low = site.lower().strip()
    if low in creds:
        return creds[low]
    for k, v in creds.items():
        if low in k or k in low:
            return v
    return None


def _ask_credentials(site: str, user: str = "", pw: str = ""):
    """Popup asking for site credentials. Returns {'user','pw'} or None."""
    q: queue.Queue = queue.Queue()

    def _ui() -> None:
        try:
            import tkinter as tk
        except Exception as exc:
            print(f"[tkinter error] {exc}", flush=True)
            q.put(None)
            return
        try:
            root = tk.Tk()
            root.title(f"Aegis — {site} login")
            root.attributes("-topmost", True)
            root.geometry("380x220")
            result = {}

            tk.Label(root, text=f"{site} — username/email").pack(pady=(12, 0))
            eu = tk.Entry(root, width=40, font=("Segoe UI", 11))
            eu.insert(0, user)
            eu.pack(padx=15)
            tk.Label(root, text="password").pack(pady=(8, 0))
            ep = tk.Entry(root, width=40, font=("Segoe UI", 11), show="*")
            ep.insert(0, pw)
            ep.pack(padx=15)

            def save(_e=None):
                result["user"] = eu.get().strip()
                result["pw"] = ep.get()
                root.destroy()

            def cancel():
                root.destroy()

            bf = tk.Frame(root)
            bf.pack(pady=12)
            tk.Button(bf, text="Save", width=10, command=save).pack(side="left", padx=6)
            tk.Button(bf, text="Cancel", width=10, command=cancel).pack(side="left", padx=6)
            eu.focus_set()
            ep.bind("<Return>", save)
            root.protocol("WM_DELETE_WINDOW", cancel)
            root.mainloop()
            q.put(result if result.get("user") and result.get("pw") else None)
        except Exception as exc:
            print(f"[cred popup error] {exc}", flush=True)
            q.put(None)

    threading.Thread(target=_ui, daemon=True).start()
    return q.get()


def _contacts_gui() -> None:
    """Modeless contacts manager popup — add/edit/remove saved contacts."""
    def _ui() -> None:
        try:
            import tkinter as tk
        except Exception as exc:
            print(f"[tkinter error] {exc}", flush=True)
            return
        try:
            root = tk.Tk()
            root.title("Aegis — Contacts")
            root.attributes("-topmost", True)
            root.geometry("480x400")

            lb = tk.Listbox(root, font=("Segoe UI", 10))
            lb.pack(fill="both", expand=True, padx=10, pady=(10, 4))

            def refresh() -> None:
                lb.delete(0, "end")
                for n, num in _contacts_load():
                    lb.insert("end", f"{n}  —  {num}")

            def selected():
                sel = lb.curselection()
                entries = _contacts_load()
                return entries[sel[0]] if sel and sel[0] < len(entries) else (None, None)

            def on_select(_e=None) -> None:
                n, num = selected()
                if n is None:
                    return
                en_name.delete(0, "end")
                en_name.insert(0, n)
                en_num.delete(0, "end")
                en_num.insert(0, num)

            def save_contact() -> None:
                name = en_name.get().strip()
                num = re.sub(r"[^\d+]", "", en_num.get())
                if not name or len(re.sub(r"\D", "", num)) < 6:
                    return
                entries = [(x, y) for x, y in _contacts_load()
                           if x.lower() != name.lower()]
                entries.append((name, num))
                _contacts_save(entries)
                refresh()

            def remove_contact() -> None:
                n, _ = selected()
                if n is None:
                    return
                _contacts_save([(x, y) for x, y in _contacts_load()
                                if x.lower() != n.lower()])
                refresh()
                en_name.delete(0, "end")
                en_num.delete(0, "end")

            frm = tk.Frame(root)
            frm.pack(fill="x", padx=10, pady=4)
            tk.Label(frm, text="Name").grid(row=0, column=0, sticky="w")
            en_name = tk.Entry(frm, width=22, font=("Segoe UI", 10))
            en_name.grid(row=0, column=1, padx=4)
            tk.Label(frm, text="Number").grid(row=0, column=2, sticky="w")
            en_num = tk.Entry(frm, width=18, font=("Segoe UI", 10))
            en_num.grid(row=0, column=3, padx=4)

            bf = tk.Frame(root)
            bf.pack(pady=8)
            tk.Button(bf, text="Add / Update", width=12,
                      command=save_contact).pack(side="left", padx=4)
            tk.Button(bf, text="Remove", width=10,
                      command=remove_contact).pack(side="left", padx=4)
            tk.Button(bf, text="Done", width=10,
                      command=root.destroy).pack(side="left", padx=4)

            lb.bind("<<ListboxSelect>>", on_select)
            en_name.bind("<Return>", lambda _e: save_contact())
            en_num.bind("<Return>", lambda _e: save_contact())
            refresh()
            root.mainloop()
        except Exception as exc:
            print(f"[contacts gui error] {exc}", flush=True)

    threading.Thread(target=_ui, daemon=True).start()


def _set_clipboard(text: str) -> None:
    subprocess.run(
        ["powershell", "-NoProfile", "-Command", "$input | Set-Clipboard"],
        input=text, text=True, capture_output=True,
        creationflags=CREATE_NO_WINDOW, timeout=15,
    )


_LOGIN_FILL_JS = r"""
(u, p) => {
  const vis = e => { const r = e.getBoundingClientRect(); const s = getComputedStyle(e);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const txt = e => ((e.innerText || e.value || e.getAttribute('aria-label') || e.placeholder || '') + '').trim();
  const all = s => [...document.querySelectorAll(s)].filter(vis);
  // "Use another account" / account-chooser screens
  const sw = all('a,button,[role="button"],li,[role="link"]').find(e =>
    txt(e).length > 0 && txt(e).length < 90 &&
    /use another|another account|switch account|log ?in to another|add account|different account|not you|use a different/i.test(txt(e)));
  if (sw) { sw.click(); return 'switch'; }
  const set = (el, v) => {
    const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    Object.getOwnPropertyDescriptor(proto, 'value').set.call(el, v);
    el.dispatchEvent(new Event('input', { bubbles: true }));
    el.dispatchEvent(new Event('change', { bubbles: true }));
  };
  const user = all('input[name="username"],input[name="email"],input[name="userid"],input[id="email"],input[type="email"],input[autocomplete="username"],input[autocomplete="username webauthn"],input[type="text"]')
    .find(e => !e.readOnly);
  const pass = all('input[type="password"]')[0];
  const btnFor = re => all('button,[role="button"],input[type="submit"],input[type="button"],a')
    .find(e => re.test(txt(e)));
  if (user && pass) {
    user.focus(); set(user, u); pass.focus(); set(pass, p);
    const b = btnFor(/log ?in|sign ?in|next|continue|submit/i) || document.querySelector('button[type="submit"],input[type="submit"]');
    if (b) { b.click(); return 'submitted'; }
    return 'filled';
  }
  if (pass) {
    pass.focus(); set(pass, p);
    const b = btnFor(/log ?in|sign ?in|next|continue|submit/i);
    if (b) { b.click(); return 'pass-submitted'; }
    return 'pass-filled';
  }
  if (user) {
    user.focus(); set(user, u);
    const b = btnFor(/next|continue|log ?in|sign ?in/i);
    if (b) { b.click(); return 'user-submitted'; }
    return 'user-filled';
  }
  return 'no-form';
}
"""


def _site_domain(url: str) -> str:
    parts = re.sub(r"^https?://(www\.)?", "", url or "").split("/")[0].lower().split(".")
    return ".".join(parts[-2:]) if len(parts) >= 2 else ""


def _cdp_clear_site(domain: str, timeout: float = 10.0) -> bool:
    """Log out a site by wiping its cookies + web storage via CDP on the
    matching open tab. Returns False if CDP/page unavailable."""
    try:
        import urllib.request
        import websocket
    except Exception:
        return False
    try:
        targets = json.loads(urllib.request.urlopen(
            f"http://localhost:{CDP_PORT}/json/list", timeout=3).read())
    except Exception:
        return False
    page = next(
        (t for t in targets
         if t.get("type") == "page" and _host_match(t.get("url", ""), domain)),
        None,
    )
    if not page:
        return False
    ws = None
    try:
        ws = websocket.create_connection(
            page["webSocketDebuggerUrl"], timeout=6, suppress_origin=True)
        mid = 0

        def _send(method: str, params: dict | None = None):
            nonlocal mid
            mid += 1
            ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
            while True:
                msg = json.loads(ws.recv())
                if msg.get("id") == mid:
                    return msg.get("result", {})

        page_url = page.get("url", "")
        _send("Network.enable")
        cookies = _send("Network.getCookies", {"urls": [page_url]}).get("cookies", [])
        for c in cookies:
            try:
                _send("Network.deleteCookies", {
                    "name": c.get("name"), "domain": c.get("domain"),
                    "path": c.get("path", "/"),
                })
            except Exception:
                pass
        _send("Runtime.evaluate", {
            "expression": "try{localStorage.clear();sessionStorage.clear()}catch(e){}"})
        _send("Page.reload")
        return True
    except Exception as exc:
        print(f"[logout error] {exc}", flush=True)
        return False
    finally:
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass


def _host_match(url: str, domain: str) -> bool:
    try:
        from urllib.parse import urlparse
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return False
    return host == domain or host.endswith("." + domain)


def _cdp_fill_login(url_hint: str, user: str, pw: str, timeout: float = 30.0) -> bool:
    """Drive the login page through Chrome DevTools Protocol — raw CDP over
    websocket to Opera's --remote-debugging-port. Returns True if a matching
    page was found and handled; False means CDP is unavailable (fallback)."""
    try:
        import urllib.request
        import websocket
    except Exception:
        return False
    parts = re.sub(r"^https?://(www\.)?", "", url_hint or "").split("/")[0].lower().split(".")
    domain = ".".join(parts[-2:]) if len(parts) >= 2 else ""
    deadline = time.time() + timeout
    ws = None
    try:
        # wait for the login page target to appear in /json/list
        ws_url = None
        while time.time() < deadline and ws_url is None:
            try:
                raw = urllib.request.urlopen(
                    f"http://localhost:{CDP_PORT}/json/list", timeout=3).read()
                targets = json.loads(raw)
            except Exception:
                targets = []
            page = next(
                (t for t in targets
                 if t.get("type") == "page"
                 and domain and _host_match(t.get("url", ""), domain)),
                None,
            )
            if page:
                ws_url = page.get("webSocketDebuggerUrl")
            else:
                time.sleep(1.0)
        if not ws_url:
            return False
        ws = websocket.create_connection(ws_url, timeout=6, suppress_origin=True)
        mid = 0

        def _eval(expr: str):
            nonlocal mid
            mid += 1
            ws.send(json.dumps({
                "id": mid, "method": "Runtime.evaluate",
                "params": {"expression": expr, "returnByValue": True},
            }))
            while True:
                msg = json.loads(ws.recv())
                if msg.get("id") == mid:
                    return msg.get("result", {}).get("result", {}).get("value")

        call = f"({_LOGIN_FILL_JS})({json.dumps(user)},{json.dumps(pw)})"
        acted = False
        noform = 0
        while time.time() < deadline:
            try:
                state = _eval(call)
            except Exception:
                state = "error"
            if state not in ("no-form", "error"):
                acted = True
                noform = 0
            elif acted:
                noform += 1
                if noform >= 3:
                    break  # form gone after acting -> logged in / moved on
            time.sleep(0.8)
        return True
    except Exception as exc:
        print(f"[cdp autofill error] {exc}", flush=True)
        return False
    finally:
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass


def _autofill_login(user: str, pw: str, delay: float = 5.0,
                    url: str | None = None) -> None:
    """Fill + submit the login form — via CDP when Opera was launched with
    --remote-debugging-port, else clipboard paste fallback."""
    def _p() -> None:
        time.sleep(delay)
        if url and _cdp_fill_login(url, user, pw):
            return
        try:
            _set_clipboard(user)
            time.sleep(0.3)
            combo([0x11], 0x56)   # Ctrl+V username
            time.sleep(0.4)
            tap_key(0x09)         # Tab -> password field
            time.sleep(0.3)
            _set_clipboard(pw)
            time.sleep(0.3)
            combo([0x11], 0x56)   # Ctrl+V password
            time.sleep(0.4)
            tap_key(0x0D)         # Enter = submit
        except Exception as exc:
            print(f"[autofill error] {exc}", flush=True)

    threading.Thread(target=_p, daemon=True).start()


def _whatsapp_message(number: str, message: str) -> str:
    """Open the WhatsApp chat, type the message, press Enter to send.
    Returns 'sent' | 'fail'."""
    digits = re.sub(r"\D", "", number)
    if len(digits) < 6 or not message.strip():
        return "fail"
    try:
        os.startfile(f"whatsapp://send?phone={digits}")
    except Exception:
        try:
            _open_url(f"https://wa.me/{digits}")
        except Exception:
            return "fail"

    def _p() -> None:
        time.sleep(3.5)  # let WhatsApp open and focus the chat
        try:
            subprocess.run(
                ["powershell", "-NoProfile", "-Command", "$input | Set-Clipboard"],
                input=message, text=True, capture_output=True,
                creationflags=CREATE_NO_WINDOW, timeout=15,
            )
            time.sleep(0.4)
            combo([0x11], 0x56)  # Ctrl+V
            time.sleep(0.5)
            tap_key(0x0D)        # Enter = send
        except Exception as exc:
            print(f"[wa send error] {exc}", flush=True)

    threading.Thread(target=_p, daemon=True).start()
    return "sent"


STARTAPPS_CACHE = _j("aegis-startapps.json")


def load_start_apps() -> dict:
    """Cached wrapper — the Start Menu index barely changes, so reuse it for
    7 days instead of spawning PowerShell on every boot."""
    try:
        if os.path.exists(STARTAPPS_CACHE) and time.time() - os.path.getmtime(STARTAPPS_CACHE) < 7 * 86400:
            with open(STARTAPPS_CACHE, encoding="utf-8") as f:
                return {k: tuple(v) for k, v in json.load(f).items()}
    except Exception:
        pass
    apps = _start_apps_query()
    if apps:
        try:
            with open(STARTAPPS_CACHE, "w", encoding="utf-8") as f:
                json.dump({k: list(v) for k, v in apps.items()}, f)
        except Exception:
            pass
    return apps


def _start_apps_query() -> dict:
    """Enumerate every installed app via Get-StartApps.

    Returns {normalized_name: (kind, target)} where kind is 'uwp' (Store app,
    launched via shell:AppsFolder) or 'path' (exe/lnk/url, launched directly).
    """
    try:
        out = subprocess.run(
            [
                "powershell", "-NoProfile", "-Command",
                "Get-StartApps | ConvertTo-Json -Compress",
            ],
            capture_output=True, text=True, timeout=60,
            creationflags=CREATE_NO_WINDOW,
        )
        data = json.loads(out.stdout or "[]")
        if isinstance(data, dict):
            data = [data]
        apps = {}
        for a in data:
            name = (a.get("Name") or "").strip()
            appid = (a.get("AppID") or "").strip()
            if not name or not appid:
                continue
            key = re.sub(r"[^a-z0-9]+", " ", name.lower()).strip()
            if not key:
                continue
            kind = "uwp" if "!" in appid else "path"
            apps.setdefault(key, (kind, appid))
        return apps
    except Exception as exc:
        print(f"[startapps error] {exc}", flush=True)
        return {}


def _norm_name(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", s.lower())).strip()


def _wl_pairs() -> list:
    """Wordlist as (match_text, canonical) pairs.
    Supports 'alias = canonical' lines so mishearings map to the real word:
    'cyan = Sayaan' makes Whisper's 'cyan' become 'Sayaan'."""
    pairs = []
    for ln in load_wordlist():
        if "=" in ln:
            alias, canon = ln.split("=", 1)
            alias, canon = alias.strip(), canon.strip()
            if alias and canon:
                pairs.append((alias, canon))
        else:
            pairs.append((ln, ln))
    return pairs


def correct_with_wordlist(text: str) -> str:
    """Fuzzy-fix transcript against special-wordlist.txt entries.

    Phrase-level: "opera g x" / "opra gx" -> "Opera GX",
    "tarif" / "tareef" -> "Tareef". Compares squashed alphanumeric
    forms so spacing/punctuation differences don't matter.
    """
    def _skeleton(s: str) -> str:
        """Consonant skeleton — catches phonetic variants:
        tareef / tarif / tariff all -> 'trf'."""
        s = re.sub(r"[aeiou]", "", s)
        return re.sub(r"(.)\1+", r"\1", s)

    entries = []
    for match_text, canon in _wl_pairs():
        squashed = re.sub(r"[^a-z0-9]", "", match_text.lower())
        if len(squashed) >= 3:
            entries.append((squashed, canon, _skeleton(squashed)))
    if not entries or not text:
        return text
    # Longest entries first so "Opera GX" wins over "Opera"
    entries.sort(key=lambda e: -len(e[0]))
    # Command/function words must never be absorbed into a match —
    # otherwise "open whatsapp" becomes "WhatsApp" (open eaten).
    STOP = {
        "a", "an", "the", "my", "your", "his", "her", "our", "their",
        "is", "are", "was", "were", "be", "been", "am", "i", "you",
        "he", "she", "it", "we", "they", "me", "him", "us", "them",
        "what", "whats", "who", "whom", "whose", "when", "where",
        "why", "how", "which", "that", "this", "these", "those",
        "and", "or", "but", "if", "then", "for", "to", "of", "in",
        "on", "at", "by", "with", "from", "as", "into", "about",
        "up", "down", "out", "off", "over", "under", "all", "any",
        "can", "will", "just", "should", "now", "do", "does", "did",
        "open", "please", "play", "pause", "stop", "search", "go",
        "goto", "visit", "browse", "launch", "start", "run", "show",
        "read", "tell", "give", "get", "set", "change", "use",
        "switch", "make", "create", "add", "remove", "delete",
        "forget", "remember", "list", "say", "ask", "done", "yes",
        "no", "hey", "hi", "hello", "ok", "okay", "thanks", "thank",
        "youtube", "google", "video", "song", "music", "first",
        "next", "previous", "last", "new", "close", "tab", "page",
    }
    toks = text.split()
    out = []
    i = 0
    while i < len(toks):
        if toks[i].strip(".,!?").lower() in STOP or len(toks[i].strip(".,!?")) < 2:
            out.append(toks[i])
            i += 1
            continue
        best = None  # (ratio, canonical, n_tokens)
        for e_squash, canon, e_skel in entries[:80]:
            for n in range(1, 5):
                if i + n > len(toks):
                    break
                window = re.sub(
                    r"[^a-z0-9]", "",
                    "".join(t.strip(".,!?") for t in toks[i:i + n]).lower(),
                )
                if len(window) < 3:
                    continue
                r = difflib.SequenceMatcher(None, window, e_squash).ratio()
                win_skel = _skeleton(window)
                if win_skel == e_skel and len(win_skel) >= 3:
                    r = max(r, 0.95)  # phonetic match
                if r >= 0.8 and (best is None or r > best[0]):
                    best = (r, canon, n)
        if best:
            out.append(best[1])
            i += best[2]
        else:
            out.append(toks[i])
            i += 1
    return " ".join(out)


def record_while_held() -> bytes:
    """Record until Ctrl+Insert released or 30s max.
    (No silence cutoff — holding the key means keep listening,
    so pauses mid-sentence don't cut you off.)"""
    frames: list[bytes] = []
    chunks_per_second = SAMPLE_RATE / CHUNK
    max_chunks = int(MAX_SECONDS * chunks_per_second)
    up_count = 0

    _RECORDING.set()
    # Wait for the wake listener to release the mic — this device only
    # serves one capture client; overlapping streams record silence.
    _w = 0.0
    while _WAKE_STREAM_OPEN.is_set() and _w < 2.0:
        time.sleep(0.05)
        _w += 0.05
    try:
        with sd.RawInputStream(
            samplerate=SAMPLE_RATE, channels=1, dtype="int16", blocksize=CHUNK
        ) as stream:
            for _ in range(max_chunks):
                raw, _ = stream.read(CHUNK)
                frames.append(bytes(raw))
                if ptt_down():
                    up_count = 0
                else:
                    up_count += 1
                    if up_count >= 5:  # ~150ms of key-up = real release;
                        break           # injected Ctrl keystrokes can't cut it
    finally:
        _RECORDING.clear()

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(b"".join(frames))
    return buf.getvalue()


def yt_page_results(query: str, latest: bool = False, n: int = 12) -> list:
    """Fetch YouTube's results page via yt-dlp — returns
    [(title, url, kind)] where kind is 'channel' or 'video'.
    Channels appear before videos, matching what you see on youtube.com.
    latest=True adds YouTube's upload-date sort."""
    url = "https://www.youtube.com/results?search_query=" + urllib.parse.quote_plus(query)
    if latest:
        url += "&sp=CAI%253D"
    for attempt in range(2):  # YouTube rate-limits sometimes — retry once
        try:
            r = subprocess.run(
                [sys.executable, "-m", "yt_dlp", url, "--flat-playlist",
                 "--no-warnings", "--playlist-end", str(n),
                 "--print", "%(title)s ||| %(webpage_url)s ||| %(ie_key)s"],
                capture_output=True, text=True, timeout=45,
                creationflags=CREATE_NO_WINDOW,
            )
            out = []
            for ln in r.stdout.splitlines():
                if " ||| " not in ln:
                    continue
                parts = ln.split(" ||| ")
                if len(parts) < 3:
                    continue
                title, link, ie = parts[0].strip(), parts[1].strip(), parts[2].strip()
                kind = ("channel" if ("/channel/" in link or "/@" in link
                                     or ie == "YoutubeTab") else "video")
                out.append((title, link, kind))
            if out:
                return out
        except Exception as exc:
            print(f"[yt error] {exc}", flush=True)
    return []


_YT_ORD = {"first": 0, "1st": 0, "top": 0, "second": 1, "2nd": 1,
           "third": 2, "3rd": 2, "fourth": 3, "4th": 3, "fifth": 4,
           "5th": 4, "sixth": 5, "6th": 5}


def _yt_pick(results: list, t: str):
    """Pick (chosen, pool) from yt results using ordinal/channel/video
    words in the command. Ordinals only count next to result nouns so
    'search second episode' doesn't shift the pick."""
    if not results:
        return None
    kind = ("channel" if re.search(r"\bchannels?\b", t)
            else "video" if re.search(r"\bvideos?\b", t) else None)
    pool = [r for r in results if kind is None or r[2] == kind] or results
    m = re.search(
        r"\b(first|1st|second|2nd|third|3rd|fourth|4th|fifth|5th|sixth|6th|top)"
        r"\s+(?:video|channel|result|one|link)s?\b", t)
    idx = _YT_ORD.get(m.group(1).lower(), 0) if m else 0
    return pool[min(idx, len(pool) - 1)], pool


def yt_search(query: str, n: int = 3) -> list:
    """Return [(title, url)] for a YouTube search via yt-dlp."""
    try:
        r = subprocess.run(
            [sys.executable, "-m", "yt_dlp", f"ytsearch{n}:{query}",
             "--flat-playlist", "--no-warnings",
             "--print", "%(title)s ||| %(webpage_url)s"],
            capture_output=True, text=True, timeout=45,
            creationflags=CREATE_NO_WINDOW,
        )
        out = []
        for ln in r.stdout.splitlines():
            if " ||| " in ln:
                title, url = ln.split(" ||| ", 1)
                out.append((title.strip(), url.strip()))
        return out
    except Exception as exc:
        print(f"[yt-dlp error] {exc}", flush=True)
        return []


_typed_queue: queue.Queue = queue.Queue()


def open_text_input() -> None:
    """Open a small always-on-top text box. Whatever is typed + Enter
    is fed into the command pipeline like a voice command."""
    def _ui() -> None:
        try:
            import tkinter as tk
        except Exception as exc:
            print(f"[tkinter error] {exc}", flush=True)
            return
        try:
            root = tk.Tk()
            root.title("Aegis — type a command, press Enter")
            root.attributes("-topmost", True)
            root.geometry("640x120")
            ent = tk.Entry(root, font=("Segoe UI", 12))
            ent.pack(fill="both", expand=True, padx=10, pady=10)
            ent.focus_set()
            result: dict = {}

            def on_enter(_event=None) -> None:
                result["text"] = ent.get().strip()
                root.destroy()

            ent.bind("<Return>", on_enter)
            root.protocol("WM_DELETE_WINDOW", root.destroy)
            root.mainloop()
            if result.get("text"):
                _typed_queue.put(result["text"])
        except Exception as exc:
            print(f"[text input error] {exc}", flush=True)

    threading.Thread(target=_ui, daemon=True).start()


_OCR_ENGINE = None


def screen_text() -> str:
    """Screenshot the screen and OCR all visible text, top-to-bottom."""
    global _OCR_ENGINE
    try:
        from PIL import ImageGrab
        import numpy as np
        from rapidocr_onnxruntime import RapidOCR

        img = ImageGrab.grab()
        w, _h = img.size
        scale = min(1.0, 1600 / w)
        if scale < 1.0:
            img = img.resize((int(w * scale), int(img.size[1] * scale)))
        if _OCR_ENGINE is None:
            _OCR_ENGINE = RapidOCR()
        result, _ = _OCR_ENGINE(np.array(img))
        if not result:
            return ""
        rows = []
        for box, text, _score in result:
            y = min(p[1] for p in box)
            x = min(p[0] for p in box)
            if rows and abs(rows[-1][0] - y) < 14:
                rows[-1][1].append((x, text))
            else:
                rows.append([y, [(x, text)]])
        lines = []
        for _y, items in rows:
            items.sort()
            lines.append(" ".join(t for _x, t in items))
        return "\n".join(lines)
    except Exception as exc:
        print(f"[ocr error] {exc}", flush=True)
        return ""


# ---------------- Auto-allow rules (e.g. always allow Devin prompts) ----------------
AUTORULES_PATH = _j("aegis-autorules.txt")


def _autorules_load() -> list:
    """[(action, keyword)] from 'action|keyword' lines."""
    out = []
    try:
        with open(AUTORULES_PATH, encoding="utf-8") as f:
            for ln in f:
                ln = ln.strip()
                if ln and not ln.startswith("#") and "|" in ln:
                    a, k = ln.split("|", 1)
                    if a.strip() and k.strip():
                        out.append((a.strip().lower(), k.strip().lower()))
    except OSError:
        pass
    return out


def _autorules_save(rules: list) -> None:
    with open(AUTORULES_PATH, "w", encoding="utf-8") as f:
        f.write("# Aegis auto rules — action|app keyword per line\n")
        for a, k in rules:
            f.write(f"{a}|{k}\n")


def _click(x: int, y: int, button: str = "left", times: int = 1) -> None:
    u = ctypes.windll.user32
    down, up = (0x0002, 0x0004) if button == "left" else (0x0008, 0x0010)
    for _ in range(max(1, times)):
        u.SetCursorPos(int(x), int(y))
        time.sleep(0.05)
        u.mouse_event(down, 0, 0, 0, 0)
        time.sleep(0.05)
        u.mouse_event(up, 0, 0, 0, 0)
        time.sleep(0.09)


_ALLOW_RE = re.compile(
    r"always allow|allow (?:for )?(?:this|the )?(?:session|once|always)|"
    r"allow|approve|permit", re.I)
_ALLOW_PRIORITY = ["always allow", "allow for", "allow", "approve", "permit"]


def _autoallow_scan() -> bool:
    """Screenshot + OCR; click the best 'allow' button found.
    Returns True if something was clicked."""
    global _OCR_ENGINE
    try:
        from PIL import ImageGrab
        import numpy as np
        from rapidocr_onnxruntime import RapidOCR

        img = ImageGrab.grab()
        w, _h = img.size
        scale = min(1.0, 1600 / w)
        if scale < 1.0:
            img = img.resize((int(w * scale), int(img.size[1] * scale)))
        if _OCR_ENGINE is None:
            _OCR_ENGINE = RapidOCR()
        result, _ = _OCR_ENGINE(np.array(img))
        if not result:
            return False
        hits = []
        for box, text, _score in result:
            t = (text or "").strip()
            if not t or len(t) > 40 or not _ALLOW_RE.search(t):
                continue
            cx = sum(p[0] for p in box) / 4 / scale
            cy = sum(p[1] for p in box) / 4 / scale
            hits.append((t.lower(), cx, cy))
        if not hits:
            return False
        def _rank(h):
            txt = h[0]
            for i, pat in enumerate(_ALLOW_PRIORITY):
                if pat in txt:
                    return i
            return len(_ALLOW_PRIORITY)
        hits.sort(key=_rank)
        _click(hits[0][1], hits[0][2])
        print(f"[autoallow] clicked '{hits[0][0]}'", flush=True)
        return True
    except Exception as exc:
        print(f"[autoallow error] {exc}", flush=True)
        return False


def _ocr_find(query: str):
    """Screenshot + OCR; return (x, y, matched_text) screen coords or None."""
    global _OCR_ENGINE
    try:
        from PIL import ImageGrab
        import numpy as np
        from rapidocr_onnxruntime import RapidOCR

        img = ImageGrab.grab()
        w, _h = img.size
        scale = min(1.0, 1600 / w)
        if scale < 1.0:
            img = img.resize((int(w * scale), int(img.size[1] * scale)))
        if _OCR_ENGINE is None:
            _OCR_ENGINE = RapidOCR()
        result, _ = _OCR_ENGINE(np.array(img))
        if not result:
            return None
        q = query.lower().strip()
        qwords = [w2 for w2 in q.split() if len(w2) > 2]
        best, best_score = None, 0
        for box, text, _score in result:
            tl = (text or "").strip().lower()
            if not tl:
                continue
            if q in tl:
                s = 100 + len(q)
                # word-boundary bonus: "age" must beat "manage-ment" etc.
                if re.search(rf"(?<![a-z]){re.escape(q)}(?![a-z])", tl):
                    s += 60
            elif qwords and all(w in tl for w in qwords):
                s = 60 + len(qwords)
            elif qwords and any(w in tl for w in qwords):
                s = 15
            else:
                continue
            cx = sum(p[0] for p in box) / 4 / scale
            cy = sum(p[1] for p in box) / 4 / scale
            if s > best_score:
                best_score, best = s, (cx, cy, text.strip())
        return best
    except Exception as exc:
        print(f"[ocr find error] {exc}", flush=True)
        return None


def _scroll(clicks: int) -> None:
    """Mouse-wheel scroll at the current cursor position. + = down."""
    u = ctypes.windll.user32
    remaining = abs(clicks)
    delta = 120 if clicks > 0 else -120
    while remaining > 0:
        u.mouse_event(0x0800, 0, 0, delta, 0)  # MOUSEEVENTF_WHEEL
        remaining -= 1
        time.sleep(0.03)


def _screen_pos_desc(x: float, y: float) -> str:
    u = ctypes.windll.user32
    sw, sh = u.GetSystemMetrics(0), u.GetSystemMetrics(1)
    v = "top" if y < sh * 0.33 else ("bottom" if y > sh * 0.66 else "middle")
    h = "left" if x < sw * 0.33 else ("right" if x > sw * 0.66 else "center")
    return f"{v} {h}" if h != "center" else v


# ---------------- Vision: screen understanding via local VLM ----------------
_VLM_MODEL = "qwen2.5vl:3b"
_VLM_TIMEOUT = 240
_VLM_RESOLVED = {"name": None}


def _vlm_available() -> bool:
    """True if a qwen2.5vl tag is installed; caches the exact tag name."""
    if _VLM_RESOLVED["name"]:
        return True
    try:
        import json
        import urllib.request
        tags = json.loads(urllib.request.urlopen(
            "http://localhost:11434/api/tags", timeout=3))
        names = [m.get("name", "") for m in tags.get("models", [])]
        exact = _VLM_MODEL if _VLM_MODEL in names else None
        prefix = _VLM_MODEL.split(":")[0]
        pick = exact or next((n for n in names
                              if n.split(":")[0] == prefix), None)
        if pick:
            _VLM_RESOLVED["name"] = pick
            return True
    except Exception:
        pass
    return False


def _screen_grab(max_w: int = 1280):
    """Full-screen PIL image, downscaled so the longest side <= max_w."""
    from PIL import ImageGrab
    img = ImageGrab.grab()
    w, h = img.size
    scale = min(1.0, max_w / max(w, h))
    if scale < 1.0:
        img = img.resize((int(w * scale), int(h * scale)))
    return img


def _img_b64(img) -> str:
    import base64
    import io
    buf = io.BytesIO()
    img.convert("RGB").save(buf, "JPEG", quality=85)
    return base64.b64encode(buf.getvalue()).decode()


def _vlm_request(prompt: str, image, max_tokens: int) -> str:
    import json
    import urllib.request
    payload = {
        "model": _VLM_RESOLVED["name"] or _VLM_MODEL,
        "prompt": prompt,
        "stream": False,
        "keep_alive": "5m",
        "options": {"temperature": 0.2, "num_predict": max_tokens},
    }
    if image is not None:
        payload["images"] = [_img_b64(image)]
    req = urllib.request.Request(
        "http://localhost:11434/api/generate",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=_VLM_TIMEOUT) as r:
        return json.loads(r.read()).get("response", "").strip()


def _vlm_ask(prompt: str, image=None, max_tokens: int = 300) -> str:
    """Ask the local vision model. Runs the HTTP call on a thread and polls
    _CANCEL so a hotkey press interrupts even a 60s inference — returns ""
    when cancelled (callers treat empty as 'say nothing')."""
    box: dict = {}

    def _run() -> None:
        try:
            box["text"] = _vlm_request(prompt, image, max_tokens)
        except Exception as exc:
            box["err"] = exc

    th = threading.Thread(target=_run, daemon=True)
    th.start()
    while th.is_alive():
        if _CANCEL.is_set():
            return ""
        th.join(0.15)
    if "err" in box:
        raise box["err"]
    return box.get("text", "")


def _vision_describe() -> str:
    img = _screen_grab()
    return _vlm_ask(
        "Describe this computer screen concisely in at most 3 sentences: "
        "what app is open, what the user is looking at, and anything notable.",
        img, max_tokens=220)


def _vision_answer(question: str) -> str:
    img = _screen_grab()
    return _vlm_ask(
        f"Look at this computer screen and answer briefly in 2-3 sentences: {question}",
        img, max_tokens=260)


def _vision_locate(target: str):
    """Overlay a labeled coordinate grid on the screenshot, ask the VLM which
    pixel holds `target`. Returns screen-space (x, y) or None."""
    from PIL import Image, ImageDraw, ImageFont
    u = ctypes.windll.user32
    sw, sh = u.GetSystemMetrics(0), u.GetSystemMetrics(1)
    img = _screen_grab(1600)
    scale = img.size[0] / sw if sw else 1.0
    # grid step in *screen* pixels -> image pixels
    step_screen = 120
    step = max(8, int(step_screen * scale))
    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype("C:/Windows/Fonts/consola.ttf", 16)
    except OSError:
        font = ImageFont.load_default()
    w, h = img.size
    for x in range(0, w, step):
        draw.line([(x, 0), (x, h)], fill=(255, 60, 60), width=2)
        sx = int(x / scale)
        draw.text((x + 3, 3), str(sx), font=font, fill=(255, 80, 80))
    for y in range(0, h, step):
        draw.line([(0, y), (w, y)], fill=(255, 60, 60), width=2)
        sy = int(y / scale)
        draw.text((3, y + 3), str(sy), font=font, fill=(255, 80, 80))
    prompt = (
        "This screenshot has a red coordinate grid; line labels are screen "
        "pixel positions. Find the UI element described as: "
        f"'{target}'. Reply with ONLY the pixel coordinates 'x,y' of its "
        "center, nothing else. If it is not visible, reply 'none'."
    )
    try:
        ans = _vlm_ask(prompt, img, max_tokens=40)
    except Exception as exc:
        print(f"[vision locate error] {exc}", flush=True)
        return None
    m = re.search(r"(\d{2,5})\s*[, ]\s*(\d{2,5})", ans or "")
    if not m:
        print(f"[vision locate] no coords in '{ans}'", flush=True)
        return None
    x, y = int(m.group(1)), int(m.group(2))
    if not (0 <= x <= sw and 0 <= y <= sh):
        return None
    return x, y


def _autoallow_loop() -> None:
    """Background watcher: when the foreground window title matches an
    auto-rule keyword, OCR the screen and click allow/approve buttons."""
    last_scan = 0.0
    cooldown = {}  # keyword -> last click time
    while True:
        try:
            rules = _autorules_load()
        except Exception:
            rules = []
        if not rules:
            time.sleep(5.0)
            continue
        try:
            title = _fg_title().lower()
        except Exception:
            title = ""
        matched = [k for _a, k in rules if k in title]
        now = time.time()
        if matched and now - last_scan > 3.0:
            last_scan = now
            for kw in matched:
                if now - cooldown.get(kw, 0) < 20.0:
                    continue
                if _autoallow_scan():
                    cooldown[kw] = now
                    break
        time.sleep(2.0)


# ---------------- Chess vs Stockfish ----------------
CHESS_EXE = _j("stockfish/stockfish/stockfish-windows-x86-64-universal.exe")
CHESS_FEN_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "aegis-chess.txt")
CHESS_NUM = {"zero": "0", "one": "1", "two": "2", "three": "3", "four": "4",
             "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9"}
CHESS_PIECE_WORDS = {"pawn": "p", "knight": "n", "bishop": "b", "rook": "r",
                     "queen": "q", "king": "k"}
_chess_state = {"board": None, "engine": None, "user_white": True, "history": []}


def _chess_engine():
    p = _chess_state["engine"]
    if p is not None and p.poll() is None:
        return p
    if not os.path.exists(CHESS_EXE):
        return None
    try:
        p = subprocess.Popen(
            [CHESS_EXE], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, bufsize=1,
            creationflags=CREATE_NO_WINDOW,
        )
    except OSError:
        return None
    _chess_state["engine"] = p
    try:
        p.stdin.write("uci\nisready\n")
        p.stdin.flush()
        deadline = time.time() + 10
        while time.time() < deadline:
            line = p.stdout.readline()
            if not line or "readyok" in line:
                break
    except Exception:
        pass
    return p


def _chess_bestmove(board) -> str | None:
    p = _chess_engine()
    if p is None:
        return None
    try:
        p.stdin.write(f"position fen {board.fen()}\ngo movetime 700\n")
        p.stdin.flush()
        deadline = time.time() + 25
        while time.time() < deadline:
            line = p.stdout.readline()
            if not line:
                return None
            if line.startswith("bestmove"):
                parts = line.split()
                mv = parts[1] if len(parts) > 1 else ""
                return None if mv in ("", "(none)", "0000") else mv
    except Exception:
        return None
    return None


def _chess_save(board) -> None:
    try:
        with open(CHESS_FEN_FILE, "w", encoding="utf-8") as f:
            f.write(board.fen() + "\n" + ("w" if _chess_state["user_white"] else "b"))
    except OSError:
        pass


def _chess_clear_file() -> None:
    try:
        os.remove(CHESS_FEN_FILE)
    except OSError:
        pass


def _chess_load():
    import chess
    try:
        with open(CHESS_FEN_FILE, encoding="utf-8") as f:
            parts = f.read().strip().split("\n")
        if parts and parts[0]:
            _chess_state["user_white"] = len(parts) < 2 or parts[1].strip() != "b"
            return chess.Board(parts[0])
    except Exception:
        pass
    return None


def _chess_words(san: str) -> str:
    """'Nxf3+' -> 'knight takes f three'"""
    s = san.strip()
    if s.startswith("O-O-O"):
        return "castle queenside"
    if s.startswith("O-O"):
        return "castle kingside"
    s = s.rstrip("+#")
    piece_words = {"N": "knight", "B": "bishop", "R": "rook", "Q": "queen", "K": "king"}
    num_words = {"1": "one", "2": "two", "3": "three", "4": "four",
                 "5": "five", "6": "six", "7": "seven", "8": "eight"}
    promo_words = {"q": "queen", "r": "rook", "b": "bishop", "n": "knight"}
    out = []
    if s and s[0] in piece_words:
        out.append(piece_words[s[0]])
        s = s[1:]
    for ch in s:
        if ch == "x":
            out.append("takes")
        elif ch == "=":
            out.append("promotes to")
        elif ch.isdigit():
            out.append(num_words.get(ch, ch))
        elif ch in "abcdefgh":
            out.append(ch)
        elif ch.lower() in promo_words and ch.isalpha():
            out.append(promo_words[ch.lower()])
        elif ch.isalpha():
            out.append(ch)
    return " ".join(out)


def _chess_result(board, user_white: bool) -> str | None:
    """Game-over text, or None if still playing."""
    import chess
    if not (board.is_game_over() or board.is_checkmate()):
        return None
    if board.is_checkmate():
        user_lost = board.turn == chess.WHITE if user_white else board.turn == chess.BLACK
        return "Checkmate — you win!" if not user_lost else "Checkmate — I win."
    if board.is_stalemate():
        return "Stalemate — it's a draw."
    return f"Game over — {board.result()}"


def _chess_parse_move(text: str, board):
    """Parse a spoken move. Returns chess.Move, 'castle?', 'ambiguous', or None."""
    import chess
    t = " " + text.lower() + " "
    for w, d in CHESS_NUM.items():
        t = re.sub(rf"\b{w}\b", d, t)
    t = re.sub(r"\b(aegis|please|my move is|move|i play|i move|lets|let's|go ahead)\b", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    if not t:
        return None

    # Castling
    if re.search(r"\b(castle|castling|castles)\b", t):
        if re.search(r"\b(queen|long)\b", t):
            want = chess.Move.from_uci("e1c1" if board.turn == chess.WHITE else "e8c8")
        elif re.search(r"\b(king|short)\b", t):
            want = chess.Move.from_uci("e1g1" if board.turn == chess.WHITE else "e8g8")
        else:
            castles = [m for m in board.legal_moves if board.san(m).startswith("O-O")]
            if len(castles) == 1:
                want = castles[0]
            elif not castles:
                return None
            else:
                return "castle?"
        return want if want in board.legal_moves else None

    # Squares — work on the squashed text so "e2e4" and "e2 e4" both work
    sq_text = t.replace(" ", "")
    squares = re.findall(r"[a-h][1-8]", sq_text)
    if not squares:
        return None
    squares = squares[:2]

    # Promotion word must come AFTER the last square
    last_sq_end = sq_text.rfind(squares[-1]) + 2
    promo = None
    tail = sq_text[last_sq_end:]
    for word, pc in (("queen", "q"), ("rook", "r"), ("bishop", "b"), ("knight", "n")):
        if word in tail or re.search(rf"\b{word[0]}\b", tail):
            promo = pc
            break

    if len(squares) == 2:
        try:
            mv = chess.Move.from_uci(squares[0] + squares[1] + (promo or ""))
        except ValueError:
            return None
        if mv in board.legal_moves:
            return mv
        # from/to match without promotion (maybe pawn push parsed as promo?)
        for m in board.legal_moves:
            if chess.square_name(m.from_square) == squares[0] and chess.square_name(m.to_square) == squares[1]:
                return m
        return None

    # One square: "knight f3", "f3", "pawn takes e4"
    to_sq = chess.parse_square(squares[0])
    piece = None
    for word, pc in CHESS_PIECE_WORDS.items():
        if re.search(rf"\b{word}\b", t):
            piece = pc
            break
    cands = [m for m in board.legal_moves if m.to_square == to_sq]
    if piece:
        ptype = chess.PAWN if piece == "p" else chess.KNIGHT if piece == "n" else chess.BISHOP if piece == "b" else chess.ROOK if piece == "r" else chess.QUEEN if piece == "q" else chess.KING
        cands = [m for m in cands if board.piece_type_at(m.from_square) == ptype]
    elif not piece:
        # default: prefer pawn moves, else any
        pawns = [m for m in cands if board.piece_type_at(m.from_square) == chess.PAWN]
        if pawns:
            cands = pawns
    if len(cands) == 1:
        return cands[0]
    if len(cands) > 1:
        return "ambiguous"
    return None


def _chess_apply(board, move):
    """Push move, save FEN, return (san, engine_reply_san_or_None, game_over_text)."""
    import chess
    san = board.san(move)
    board.push(move)
    _chess_state["history"].append(san)
    _chess_save(board)
    over = _chess_result(board, _chess_state["user_white"])
    eng_san = None
    if over is None and board.turn != (chess.WHITE if _chess_state["user_white"] else chess.BLACK):
        uci = _chess_bestmove(board)
        if uci:
            try:
                em = chess.Move.from_uci(uci)
                if em in board.legal_moves:
                    eng_san = board.san(em)
                    board.push(em)
                    _chess_state["history"].append(eng_san)
                    _chess_save(board)
                    over = _chess_result(board, _chess_state["user_white"])
            except ValueError:
                pass
    return san, eng_san, over


def _chess_handle(t: str):
    """Voice chess. Returns reply text if handled, else None."""
    import chess
    board = _chess_state["board"]

    # --- Chess website vs voice game ---
    if re.search(r"\blichess\b", t) or (
        "chess" in t
        and re.search(r"\b(open|launch|go to|visit|website|site|dot com|online|browser)\b", t)
    ):
        lichess = "lichess" in t
        _open_url("https://lichess.org" if lichess else "https://www.chess.com")
        return "Opening lichess." if lichess else "Opening chess.com."

    if re.search(r"\b(resign|i give up|surrender|stop chess|quit chess|end (the )?chess|i'?m done with chess)\b", t):
        if board is None:
            return None
        _chess_state["board"] = None
        _chess_state["history"] = []
        _chess_clear_file()
        return "Chess over. Say play chess whenever you want a rematch."

    if re.search(r"\b(undo|take ?back|rewind|go back)\b", t) and board is not None:
        # pop engine+user plies
        popped = 0
        while board.move_stack and popped < 2:
            board.pop()
            popped += 1
        del _chess_state["history"][max(0, len(_chess_state["history"]) - popped):]
        _chess_save(board)
        turn = "your move" if board.turn == (chess.WHITE if _chess_state["user_white"] else chess.BLACK) else "my move"
        return f"Taken back. {turn.capitalize()}."

    if re.search(r"\b(chess (status|board|position)|what'?s the position|whose turn|how'?s the chess|chess score)\b", t):
        if board is None:
            return "We haven't started a chess game. Say play chess to begin."
        hist = ", ".join(_chess_state["history"][-8:]) or "no moves yet"
        turn = "your move" if board.turn == (chess.WHITE if _chess_state["user_white"] else chess.BLACK) else "my move"
        chk = "check!" if board.is_check() else ""
        return f"Move {board.ply() // 2 + 1}. Last moves: {hist}. It's {turn}. {chk}".strip()

    new_game = bool(re.search(r"\b(new|play|start|begin|another|rematch|game of)\b", t) and re.search(r"\bchess\b", t)) or t == "chess"
    resume = bool(re.search(r"\b(continue|resume|finish)\b", t) and re.search(r"\bchess\b", t))

    if t == "chess" and board is not None:
        turn = "your move" if board.turn == (chess.WHITE if _chess_state["user_white"] else chess.BLACK) else "my move"
        return f"We're mid-game — it's {turn}. Say play chess for a new one."

    if resume and board is None:
        loaded = _chess_load()
        if loaded is not None and not loaded.is_game_over():
            _chess_state["board"] = loaded
            _chess_state["history"] = []
            board = loaded
            turn = "your move" if board.turn == (chess.WHITE if _chess_state["user_white"] else chess.BLACK) else "my move"
            return f"Resuming our game. It's {turn}."
        return "I don't have a saved chess game. Say play chess to start one."

    if new_game:
        user_white = not bool(re.search(r"\b(as |i am |i'?m |play )?black\b", t))
        _chess_state["user_white"] = user_white
        board = chess.Board()
        _chess_state["board"] = board
        _chess_state["history"] = []
        _chess_clear_file()
        color = "white" if user_white else "black"
        if user_white:
            return f"Chess! You're {color}, I'm { 'black' if user_white else 'white' }. Say a move like e2 e4, or knight f3."
        # Engine is white — make first move
        uci = _chess_bestmove(board)
        if uci:
            try:
                em = chess.Move.from_uci(uci)
                if em in board.legal_moves:
                    es = board.san(em)
                    board.push(em)
                    _chess_state["history"].append(es)
                    _chess_save(board)
                    return f"Chess! I play white and open with {_chess_words(es)}. Your move."
            except ValueError:
                pass
        return f"Chess! You're {color}. Say a move like e2 e4."

    # --- Hint ---
    if board is not None and re.search(r"\b(chess )?hint\b|\bwhat should i play\b|\bbest move\b", t):
        uci = _chess_bestmove(board)
        if uci:
            try:
                m = chess.Move.from_uci(uci)
                if m in board.legal_moves:
                    return f"Try {_chess_words(board.san(m))}."
            except ValueError:
                pass
        return "I couldn't work out a move right now."

    # --- Move attempt (only while a game is active) ---
    if board is not None:
        user_turn = board.turn == (chess.WHITE if _chess_state["user_white"] else chess.BLACK)
        if user_turn:
            parsed = _chess_parse_move(t, board)
            if parsed == "castle?":
                return "Castle which side — kingside or queenside?"
            if parsed == "ambiguous":
                return "Which piece did you mean? Say it like knight f3."
            if parsed is not None:
                san, eng_san, over = _chess_apply(board, parsed)
                if over:
                    _chess_state["board"] = None
                    _chess_state["history"] = []
                    _chess_clear_file()
                    tail = f" I played {_chess_words(eng_san)}." if eng_san else ""
                    return f"You played {_chess_words(san)}.{tail} {over} Say play chess for a rematch."
                reply = f"You played {_chess_words(san)}."
                if eng_san:
                    reply += f" I play {_chess_words(eng_san)}."
                if board.is_check():
                    reply += " Check!"
                return reply
        else:
            # Engine to move but hasn't — nudge it
            if re.search(r"\b(your move|go|aegis.*move|what do you play)\b", t):
                uci = _chess_bestmove(board)
                if uci:
                    try:
                        em = chess.Move.from_uci(uci)
                        if em in board.legal_moves:
                            es = board.san(em)
                            board.push(em)
                            _chess_save(board)
                            over = _chess_result(board, _chess_state["user_white"])
                            if over:
                                _chess_state["board"] = None
                                _chess_state["history"] = []
                                _chess_clear_file()
                                return f"I play {_chess_words(es)}. {over} Say play chess for a rematch."
                            return f"I play {_chess_words(es)}." + (" Check!" if board.is_check() else "")
                    except ValueError:
                        pass
    return None


def _fg_title() -> str:
    """Title of the foreground window — for browsers this is the active
    tab title (e.g. 'Video name - YouTube - Opera')."""
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        n = user32.GetWindowTextLengthW(hwnd)
        if n <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(n + 1)
        user32.GetWindowTextW(hwnd, buf, n + 1)
        return buf.value.strip()
    except Exception:
        return ""


FG_GENERIC_TITLES = {
    "", "program manager", "windows input experience", "taskbar",
    "untitled", "new tab", "untitled - notepad",
}


def print_say(text: str) -> None:
    print(f"\nAegis: {text}\n", flush=True)


def main() -> None:
    print("=" * 50)
    print("  AEGIS — push-to-talk assistant")
    print("  Hold Ctrl+Insert to talk, release to send.")
    print("  Say 'stop' to shut down.")
    print("=" * 50, flush=True)

    # Popup goes up immediately so the user sees Aegis is alive while the
    # heavy models (engine, TTS, Whisper) spend ~60s loading.
    threading.Thread(target=_popup_thread, daemon=True).start()
    time.sleep(0.3)
    _popup_text("Starting up…")

    # ---------------- Aegis engine + agent ----------------
    from aegis_core.core.config import load_config
    from aegis_core.engine import get_engine
    from aegis_core.intelligence import register_builtin_models
    from aegis_core.core.registry import AgentRegistry, ToolRegistry
    import aegis_core.agents  # noqa: F401 — register agents
    import aegis_core.tools  # noqa: F401 — register tools
    from aegis_core.tools._stubs import BaseTool
    from aegis_core.tools._paths import file_tool_kwargs

    config = load_config()
    register_builtin_models()
    resolved = get_engine(config, None)
    if resolved is None:
        sys.exit("No inference engine available (is Ollama running?)")
    _, engine = resolved
    model = config.intelligence.default_model or "qwen3.5:2b"
    print(f"Engine ready — model: {model}", flush=True)
    _popup_text("Brain online…")

    # Build tool instances from config.tools.enabled
    tool_instances = []
    for tname in (config.tools.enabled or "").replace("[", "").replace("]", "").replace('"', "").split(","):
        tname = tname.strip().strip("'")
        if not tname or not ToolRegistry.contains(tname):
            continue
        tcls = ToolRegistry.get(tname)
        try:
            if isinstance(tcls, type) and issubclass(tcls, BaseTool):
                tool_instances.append(tcls(**file_tool_kwargs(tname, config)))
            elif isinstance(tcls, BaseTool):
                tool_instances.append(tcls)
        except Exception as exc:
            print(f"[warn] tool {tname} failed to init: {exc}", flush=True)
    print(f"Tools: {[getattr(t, 'tool_id', type(t).__name__) for t in tool_instances]}", flush=True)

    agent_cls = AgentRegistry.get(config.agent.default_agent or "orchestrator")
    agent_kwargs = {
        "bus": None,
        "tools": tool_instances or None,
        "max_turns": config.agent.max_turns,
        "interactive": True,
        "confirm_callback": lambda prompt: True,  # auto-approve
    }
    if "prompt_builder" in agent_cls.__init__.__code__.co_varnames:
        from aegis_core.prompt.builder import SystemPromptBuilder

        agent_kwargs["prompt_builder"] = SystemPromptBuilder(
            agent_template=config.agent.default_system_prompt or "",
            memory_files_config=config.memory_files,
            system_prompt_config=config.system_prompt,
        )
    agent = agent_cls(engine, model, **agent_kwargs)
    agent._engine_options.update({"num_ctx": 8192, "num_gpu": -1})  # smaller ctx + full GPU offload
    print("Agent ready.", flush=True)

    # ---------------- Speech: STT + TTS (Whisper loads in parallel) ----------------
    print("Loading Whisper...", flush=True)
    _whisper_box = {}

    def _load_whisper() -> None:
        from faster_whisper import WhisperModel
        _whisper_box["stt"] = WhisperModel("small", device="cpu", compute_type="int8")

    _wt = threading.Thread(target=_load_whisper, daemon=True)
    _wt.start()

    import aegis_core.speech  # noqa: F401 — register TTS backends
    from aegis_core.speech._tts_discovery import get_tts_backend
    from aegis_core.speech._tts_discovery import voice_preferences

    tts = get_tts_backend(
        *voice_preferences(config)[:1], attempted=set()
    )
    if tts is None:
        sys.exit("No TTS backend available")
    _, voice_id, speed = voice_preferences(config)
    print(f"TTS ready: {tts.backend_id} voice={voice_id}", flush=True)

    # Enumerate every installed app (Start Menu + Store apps)
    start_apps = load_start_apps()
    print(f"Start apps indexed: {len(start_apps)}", flush=True)

    _wt.join()
    stt = _whisper_box["stt"]
    print("Whisper ready.", flush=True)

    # ---------------- Helpers ----------------
    def transcribe(wav_bytes: bytes) -> str:
        data, sr = sf.read(io.BytesIO(wav_bytes), dtype="float32")
        if sr != SAMPLE_RATE:
            import scipy.signal

            g = np.gcd(sr, SAMPLE_RATE)
            data = scipy.signal.resample(
                data, int(len(data) * SAMPLE_RATE / sr)
            )
        hw_words = []
        for match_text, canon in _wl_pairs():
            hw_words.extend(match_text.split())
            if canon != match_text:
                hw_words.extend(canon.split())
        hotwords = " ".join(hw_words)
        segments, _ = stt.transcribe(
            data, beam_size=1, vad_filter=True,
            vad_parameters={"threshold": 0.3},
            hotwords=hotwords or None,
            condition_on_previous_text=False,
            hallucination_silence_threshold=1.0,
        )
        return " ".join(seg.text for seg in segments).strip()

    _speak_lock = threading.Lock()
    _speaking = threading.Event()
    _speak_abort = threading.Event()
    _work_beep_stop = threading.Event()
    _work_beep_thread = None
    _last_results: list = []
    _ptt_event = threading.Event()
    _ptt_tap = threading.Event()  # bare Insert tap — applies armed command

    def _hotkey_listener() -> None:
        """Dedicated thread: detects Ctrl+Insert presses even while the
        main thread is busy speaking/processing. Kills speech on barge-in.
        Debounced: injected keystrokes (Ctrl+V etc.) can't fake a press."""
        down_count = 0
        fired = False
        ins_count = 0
        ins_fired = False
        while True:
            down = ptt_down()
            down_count = down_count + 1 if down else 0
            if down_count == 5 and not fired:  # ~150ms sustained = real press
                fired = True
                _ptt_event.set()
                _CANCEL.set()          # interrupt any long operation
                _speak_abort.set()
                _BARGE.set()
                try:
                    sd.stop()
                except Exception:
                    pass
            if not down:
                fired = False
            # Bare Insert tap (no Ctrl needed) — the "apply" click for
            # wake-armed commands. ~60ms debounce kills key bounce.
            ins = bool(_u32.GetAsyncKeyState(VK_INSERT) & 0x8000)
            ins_count = ins_count + 1 if ins else 0
            if ins_count == 2 and not ins_fired:
                ins_fired = True
                _ptt_tap.set()
                _CANCEL.set()
            if not ins:
                ins_fired = False
            time.sleep(0.03)

    threading.Thread(target=_hotkey_listener, daemon=True).start()
    threading.Thread(target=_autoallow_loop, daemon=True).start()
    threading.Thread(target=_wake_listener, daemon=True).start()
    _rem_boot()
    _popup_text("Ready — say 'hey aegis'")
    threading.Timer(4.0, _popup_hide).start()

    def speak(text: str) -> None:
        with _speak_lock:
            _speak_inner(text)

    def _speak_inner(text: str) -> None:
        global _SPEAK_FN, _SAY_FN
        _SPEAK_FN = speak
        _SAY_FN = speak
        _work_beep_stop.set()
        _speaking.set()
        _SPEAKING_EV.set()
        try:
            _speak_do(text)
        finally:
            _speaking.clear()
            _SPEAKING_EV.clear()

    def _speak_do(text: str) -> None:
        if (_speak_abort.is_set() or _BARGE.is_set()):
            return
        # One synthesis call per reply = no gaps between lines.
        # Falls back to per-line chunks if Kokoro rejects long text.
        clean = re.sub(
            r"[*_`#>\[\]]+",
            " ",
            " ".join(
                ln.strip().lstrip("-*•").strip()
                for ln in text.split("\n") if ln.strip()
            ),
        )
        try:
            result = tts.synthesize(clean or text, voice_id=voice_id, speed=speed)
            if result.audio and not (_speak_abort.is_set() or _BARGE.is_set()):
                from aegis_core.speech.voice_io import play_wav

                play_wav(result.audio)
            return
        except Exception:
            if (_speak_abort.is_set() or _BARGE.is_set()):
                return
        chunks = []
        for line in text.split("\n"):
            line = line.strip().lstrip("-*•").strip()
            if not line:
                continue
            chunks.extend(
                p.strip() for p in re.split(r"(?<=[.!?])\s+", line) if p.strip()
            )
        for part in chunks or [text]:
            if (_speak_abort.is_set() or _BARGE.is_set()):
                return
            result = tts.synthesize(part, voice_id=voice_id, speed=speed)
            if result.audio:
                from aegis_core.speech.voice_io import play_wav

                try:
                    play_wav(result.audio)
                except Exception:
                    pass

    def start_work_beep() -> None:
        """Continuous short beeps while Aegis works — distinct from the
        two-tone trigger beep. Stops when speech starts or on cancel."""
        nonlocal _work_beep_thread
        if _work_beep_thread is not None and _work_beep_thread.is_alive():
            return
        _work_beep_stop.clear()

        def _loop() -> None:
            deadline = time.time() + 240
            print("[work beep on]", flush=True)
            while (not _work_beep_stop.is_set()
                   and not _speaking.is_set()
                   and time.time() < deadline):
                try:
                    beep(950, 0.07, 0.3)
                except Exception:
                    pass
                time.sleep(0.3)
            print("[work beep off]", flush=True)

        _work_beep_thread = threading.Thread(target=_loop, daemon=True)
        _work_beep_thread.start()

    def launch_start_app(entry) -> bool:
        kind, target = entry
        try:
            if kind == "uwp":
                subprocess.Popen(
                    ["explorer.exe", f"shell:AppsFolder\\{target}"],
                    creationflags=CREATE_NO_WINDOW,
                )
            else:
                os.startfile(target)
            return True
        except Exception as exc:
            print(f"[launch error] {exc}", flush=True)
            return False

    quit_requested = False

    def launch(target: str) -> bool:
        """Start an app or URL. Returns True if a command was attempted."""
        try:
            tl = target.lower()
            is_url = tl.startswith(("http://", "https://", "www.")) or (
                ":" not in target and "\\" not in target and "/" not in target
                and re.match(r"^[\w-]+(\.[\w-]+)+$", target) is not None
            )
            if is_url:
                _open_url(target)
            elif target in FAST_APPS:
                subprocess.Popen(
                    ["cmd", "/c", "start", "", FAST_APPS[target]],
                    creationflags=CREATE_NO_WINDOW,
                )
            else:
                subprocess.Popen(
                    ["cmd", "/c", "start", "", target],
                    creationflags=CREATE_NO_WINDOW,
                )
            return True
        except Exception as exc:
            print(f"[launch error] {exc}", flush=True)
            return False

    def handle_fast(text: str) -> bool:
        """Handle common commands instantly. Returns True if handled."""
        nonlocal quit_requested, voice_id, speed, model
        # Normalize: lowercase, strip punctuation, collapse spaces
        # ("Open, Opera" -> "open opera")
        t = re.sub(r"[^\w\s']", " ", text.lower())
        t = re.sub(r"\s+", " ", t).strip()

        # Wake phrase used as a command prefix: "hey aegis open spotify"
        # → strip the greeting so the real command runs.
        t = re.sub(r"^(?:hey|hello|hi|yo|ok|okay|say|listen)\s+aegis\b[\s,]*", "", t)
        t = re.sub(r"^aegis\s+(?!stop\b|sleep\b|shutdown\b)", "", t)
        if not t:
            t = "hey"  # bare "hey aegis" → greeting reply

        # --- Macro expansion: voice-defined shortcuts run their command ---
        global _MACRO_DEPTH
        if _MACRO_DEPTH < 3 and t:
            _cmd = _macros_load().get(t)
            if _cmd:
                _MACRO_DEPTH += 1
                try:
                    if handle_fast(_cmd):
                        return True
                    reply = f"Macro '{t}' points to '{_cmd}' which isn't a built-in command."
                finally:
                    _MACRO_DEPTH -= 1
                print_say(reply)
                speak(reply)
                return True

        if t in STOP_PHRASES or t.startswith(("aegis stop", "aegis sleep", "aegis shutdown")):
            print_say("Going to sleep. Hold Ctrl+Insert anytime.")
            speak("Going to sleep.")
            quit_requested = True
            return True

        # Normal conversation — instant canned replies
        if t in FAST_QA:
            reply = FAST_QA[t]
            print_say(reply)
            speak(reply)
            return True

        # --- Text input mode: for commands speech can't handle ---
        if re.search(
            r"\b(space to (write|type)|text (input|box|mode|command|field)|"
            r"type (a |my |the )?command|keyboard|write (a |my |the )?command|"
            r"open (a |the )?(text )?(input|command) (box|window|field)|"
            r"type (it|this|that) (for me|instead))\b", t
        ):
            open_text_input()
            reply = "Type your command and press Enter."
            print_say(reply)
            speak(reply)
            return True

        # --- Vision: describe what the screen looks like (VLM) ---
        if re.match(
            r"^(?:please\s+)?(?:what do you see|describe (?:my|the|this) screen|"
            r"look at (?:my|the) screen|what does my screen look like|"
            r"can you see my screen|what am i looking at|"
            r"what's on my screen (?:right now|looking at)?)\b", t
        ):
            if not _vlm_available():
                reply = ("My vision model isn't ready yet — it needs "
                         "'ollama pull qwen2.5vl:3b' once.")
            else:
                print_say("Looking at your screen — one moment.")
                try:
                    reply = _vision_describe()
                except Exception as exc:
                    print(f"[vision error] {exc}", flush=True)
                    reply = "I couldn't analyze your screen right now."
            if not reply or _CANCEL.is_set():
                return True
            print_say(reply)
            speak(reply)
            return True

        # --- Vision: answer a question about what's on screen ---
        vm = re.match(
            r"^(?:please\s+)?(?:what's wrong|is there (?:an?\s+)?(?:error|problem|issue|bug)|"
            r"help me with (?:this|my screen|what i'm doing|what i am doing)|"
            r"what should i do|why (?:is|isn't|won't|can't|does) (?:this|it|my screen|the screen))\b"
            r"(.{0,120})$", t
        )
        if vm:
            if not _vlm_available():
                reply = ("My vision model isn't ready yet — it needs "
                         "'ollama pull qwen2.5vl:3b' once.")
            else:
                print_say("Looking at your screen — one moment.")
                try:
                    extra = vm.group(1).strip()
                    q = (f"The user asked: '{t}'. "
                         + (f"Extra detail: {extra}. " if extra else "")
                         + "Identify what is on screen and give one concrete "
                           "suggestion for what to do next.")
                    reply = _vision_answer(q)
                except Exception as exc:
                    print(f"[vision error] {exc}", flush=True)
                    reply = "I couldn't analyze your screen right now."
            if not reply or _CANCEL.is_set():
                return True
            print_say(reply)
            speak(reply)
            return True

        # --- Find / click something visible on screen (OCR locate, VLM fallback) ---
        fm = re.match(r"^(?:please\s+)?(?:find|locate|where(?:'s| is)|show me)\s+(.+?)\s+(?:on|in)\s+(?:my\s+|the\s+)?(?:screen|display|monitor|page|window)\s*$", t)
        if fm:
            needle = fm.group(1).strip()
            hit = _ocr_find(needle)
            if hit:
                reply = f"I found '{hit[2]}' — it's in the {_screen_pos_desc(hit[0], hit[1])} of your screen."
            else:
                reply = f"I can't find '{needle}' on your screen right now."
            print_say(reply)
            speak(reply)
            return True
        cm = re.match(
            r"^(?:please\s+)?(double[- ]click|right[- ]click|click)\s+(?:on\s+)?"
            r"(.+?)(?:\s+(?:on|in)\s+(?:my\s+|the\s+)?(?:screen|display|monitor|page|window))?\s*$",
            t)
        if cm:
            how = cm.group(1).lower()
            needle = cm.group(2).strip()
            button = "right" if how.startswith("right") else "left"
            times = 2 if how.startswith("double") else 1
            hit = _ocr_find(needle)
            if not hit and _vlm_available():
                print_say("Let me look for it — one moment.")
                vhit = _vision_locate(needle)
                if vhit:
                    hit = (vhit[0], vhit[1], needle)
            if hit:
                _click(hit[0], hit[1], button=button, times=times)
                reply = f"Clicked '{hit[2]}'."
            elif _CANCEL.is_set():
                return True
            else:
                reply = f"I can't find '{needle}' on your screen right now."
            print_say(reply)
            speak(reply)
            return True

        # --- What's on screen: active tab/window title first, OCR fallback ---
        if re.search(r"\b(screen|monitor|display|screenshot|desktop|tab|window|page|website|app)\b", t) and re.search(
            r"\b(what|read|see|written|show|look|there|on|open|text|says|say|which|name|title|current|active)\b", t
        ):
            wants_line = bool(re.search(r"\b(first|top|beginning|upper)\b", t))
            wants_all = bool(re.search(r"\b(everything|all the text|all text|whole screen|entire)\b", t))
            title = _fg_title()
            browser_m = re.search(
                r"-\s*(opera\s*gx|opera|google chrome|microsoft edge|brave|firefox|vivaldi|arc)\s*$",
                title, re.I,
            )
            clean = re.sub(
                r"-\s*(opera\s*gx|opera|google chrome|microsoft edge|brave|firefox|vivaldi|arc)\s*$",
                "", title, flags=re.I,
            ).strip(" -")
            is_generic = clean.lower() in FG_GENERIC_TITLES or len(clean) < 3

            if not wants_line and not wants_all and not is_generic:
                yt = re.search(r"youtube", clean, re.I)
                if yt:
                    vt = re.sub(r"\s*-\s*youtube.*$", "", clean, flags=re.I).strip(" -")
                    reply = f"You're on YouTube watching {vt}." if vt else "You're on the YouTube home page."
                elif browser_m:
                    reply = f"You have {clean} open in {browser_m.group(1)}."
                else:
                    reply = f"The active window is {clean}."
            else:
                txt = screen_text()
                if not txt:
                    reply = "I couldn't read any text on your screen."
                else:
                    lines = [ln for ln in txt.splitlines() if ln.strip()]
                    if lines and wants_line:
                        reply = f"The first line on your screen says: {lines[0]}."
                    elif wants_all:
                        cap = 600
                        spoken = txt if len(txt) <= cap else txt[:cap] + " ... that's as much as I can read aloud."
                        reply = f"Your screen says: {spoken}"
                    else:
                        # summarize: first few meaningful lines, not a dump
                        head = " ".join(lines[:4])[:300]
                        reply = f"On your screen I can see: {head}."
            print_say(reply)
            speak(reply)
            return True

        # --- Memory: remember / recall / forget ---
        m = re.match(r"^my name is\s+(.+)$", t)
        if m:
            fact = add_memory(t)
            reply = f"Got it — I'll remember that {fact}."
            print_say(reply)
            speak(reply)
            return True
        m = re.match(r"^(?:please\s+)?remember\s+(?:that\s+)?(.+)$", t)
        if m:
            fact = add_memory(m.group(1))
            reply = f"Got it — I'll remember that."
            print_say(reply)
            speak(reply)
            return True
        if re.fullmatch(r"what'?s my name|what is my name|do you know my name|who am i", t):
            name_lines = [ln for ln in load_memory() if "name is" in ln.lower()]
            if name_lines:
                reply = f"Your name is {name_lines[-1].split('is', 1)[-1].strip()}."
            else:
                reply = "You haven't told me your name yet. Say 'my name is' followed by it."
            print_say(reply)
            speak(reply)
            return True
        if re.fullmatch(r"what do you remember|read (?:your |the )?memory|what have you remembered|show (?:me )?(?:your )?memory|what do you know about me", t):
            mem = load_memory()
            if mem:
                shown = "; ".join(mem[:15])
                reply = f"I remember {len(mem)} things: {shown}."
                if len(mem) > 15:
                    reply += f" ...and {len(mem) - 15} more."
            else:
                reply = "I don't remember anything yet. Tell me something with 'remember'."
            print_say(reply)
            speak(reply)
            return True
        m = re.match(r"^(?:please\s+)?forget\s+(?:that\s+|about\s+)?(.+?)(?:\s+from\s+(?:your\s+|the\s+)?memory)?$", t)
        if m:
            term = m.group(1).strip()
            if term in ("everything", "all"):
                n = len(load_memory())
                save_memory([])
                reply = f"Cleared my memory — forgot {n} things."
            elif term in ("it", "that"):
                reply = "Forget what exactly? Tell me the topic."
            else:
                removed = forget_memory(term)
                reply = f"Forgotten — removed {removed} memor{'y' if removed == 1 else 'ies'}." if removed else f"I don't have anything about {term} in memory."
            print_say(reply)
            speak(reply)
            return True

        # --- WhatsApp message: "text mother that I'll be late" ---
        m = re.match(
            r"^(?:please\s+)?(?:texts?|messages?|messes?|whatsapp|send(?:\s+a\s+(?:message|text))?|dm)\s+"
            r"(?:to\s+)?(?:my\s+|the\s+)?(.+?)\s+(?:that|saying|to say)\s+(.+)$", t
        )
        if m:
            who, msg = m.group(1).strip(), m.group(2).strip()
            found = _contact_find(who)
            digits = re.sub(r"\D", "", who)
            if found:
                name, num = found
            elif len(digits) >= 6:
                name, num = who, digits
            else:
                name = num = None
            if num:
                result = _whatsapp_message(num, msg)
                reply = (
                    f"Sent your message to {name} on WhatsApp."
                    if result == "sent"
                    else "I couldn't send that message."
                )
            else:
                reply = f"I don't have {who} in your contacts."
            print_say(reply)
            speak(reply)
            return True

        # --- Contacts: call / add / remove / list ---
        m = re.match(r"^(?:please\s+)?(?:(video|facetime|video\s*chat)\s+)?(?:call|phone|ring|dial|contact|reach|texts?|messages?|messes?|dm)\s+(?:my\s+|the\s+)?(.+?)\s*$", t)
        if m:
            video = bool(m.group(1))
            who = m.group(2).strip()
            who = re.sub(r"^(?:a\s+|an\s+|the\s+)?contact\s+", "", who)
            found = _contact_find(who)
            if found:
                name, num = found
                result = _whatsapp_call(num, video=video)
                reply = (
                    f"Calling {name} on WhatsApp."
                    if result == "calling"
                    else f"I opened the WhatsApp chat for {name} — tap the call button to ring them."
                    if result == "chat"
                    else f"I couldn't reach {name} on WhatsApp."
                )
            elif re.sub(r"\D", "", who) and len(re.sub(r"\D", "", who)) >= 6:
                result = _whatsapp_call(who, video=video)
                reply = (
                    "Calling them on WhatsApp."
                    if result == "calling"
                    else "I opened the WhatsApp chat — tap the call button."
                    if result == "chat"
                    else "I couldn't place that call."
                )
            else:
                reply = f"I don't have {who} in your contacts. Say add contact {who} followed by the number."
            print_say(reply)
            speak(reply)
            return True

        rest = None
        m = re.match(r"^(?:please\s+)?(?:add|ad|head|had|at|save|create|new|register|insert)\s+(?:a\s+|my\s+|the\s+)?contacts?\s+(.+)$", t)
        if m:
            rest = m.group(1)
        else:
            m2 = re.match(r"^(?:please\s+)?my\s+(.+?)\s+(?:number|phone|contact)\s+is\s+(.+)$", t)
            if m2:
                rest = f"{m2.group(1)} = {m2.group(2)}"
            else:
                m3 = re.match(r"^(?:please\s+)?(?:add|ad|head|had|at|save|create|new|register|insert)\s+(.+?)\s+in\s+contacts?\s+(.+)$", t)
                if m3:
                    rest = f"{m3.group(1)} {m3.group(2)}"
                else:
                    m4 = re.match(r"^(?:please\s+)?(?:add|ad|head|had|at|save|create|new|register|insert)\s+([+\d][\d\s\-()]{6,}?)\s+as\s+(.+?)\s*(?:in\s+contacts?|to\s+(?:my\s+)?contacts?|as\s+(?:a\s+)?contact)?\s*$", t)
                    if m4:
                        rest = f"{m4.group(2).strip()} = {re.sub(r'[^\d+]', '', m4.group(1))}"
        if rest is not None:
            nm = re.search(r"(.+?)\s*(?:=|:|as|with|number|phone)?\s*([+\d][\d\s\-()]{5,})\s*$", rest)
            if nm:
                name = re.sub(r"\b(as|with|number|phone|is)\s*$", "", nm.group(1)).strip(" =:")
                num = re.sub(r"[^\d+]", "", nm.group(2))
                if name and len(re.sub(r"\D", "", num)) >= 6:
                    entries = _contacts_load()
                    entries = [(n, x) for n, x in entries if n.lower() != name.lower()]
                    entries.append((name, num))
                    _contacts_save(entries)
                    reply = f"Saved {name} as {num}. Say call {name} to reach them."
                else:
                    reply = "I need a name and a full number with country code."
            else:
                reply = "I didn't catch the number. Say it like add contact mother plus the number."
            print_say(reply)
            speak(reply)
            return True

        if re.search(r"\b(remove|delete|forget|clear|wipe)\b.*\b(all\s+)?(my\s+|the\s+)?contacts\b", t) and re.search(r"\b(all|everything)\b", t):
            n = len(_contacts_load())
            _contacts_save([])
            reply = f"Cleared your contacts — removed {n}."
            print_say(reply)
            speak(reply)
            return True
        m = re.match(r"^(?:please\s+)?(?:remove|delete|forget)\s+(?:the\s+|my\s+)?contacts?\s+(.+?)\s*$", t) or \
            re.match(r"^(?:please\s+)?(?:remove|delete|forget)\s+(.+?)\s+from\s+(?:my\s+|the\s+)?contacts?\s*$", t)
        if m:
            who = m.group(1).strip()
            entries = _contacts_load()
            kept = [(n, x) for n, x in entries if n.lower() != who.lower()]
            if len(kept) < len(entries):
                _contacts_save(kept)
                reply = f"Removed {who} from contacts."
            else:
                reply = f"I don't have {who} in contacts."
            print_say(reply)
            speak(reply)
            return True

        if re.fullmatch(r"(?:read |list |show |tell me )?(?:my |the |your )?contacts?|who are my contacts|what are my contacts", t):
            entries = _contacts_load()
            if entries:
                reply = f"You have {len(entries)} contacts: " + ", ".join(n for n, _ in entries) + "."
            else:
                reply = "Your contacts list is empty. Say add contact followed by a name and number."
            print_say(reply)
            speak(reply)
            return True

        if re.search(r"\bopen\b", t) and re.search(r"\bcontacts?\b", t):
            _contacts_gui()
            reply = "Opened your contacts manager — add names and numbers there."
            print_say(reply)
            speak(reply)
            return True

        # --- Volume: "set volume to 50%" / "volume fifty" ---
        VOL_WORDS = {"zero": 0, "one": 1, "two": 2, "three": 3, "four": 4,
                     "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
                     "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13,
                     "fourteen": 14, "fifteen": 15, "sixteen": 16,
                     "seventeen": 17, "eighteen": 18, "nineteen": 19,
                     "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50,
                     "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
                     "hundred": 100}
        m = re.match(r"^(?:please\s+)?(?:set\s+|turn\s+)?vol(?:ume|um)?\s+(?:to\s+|at\s+)?([\da-z]+)\s*(?:%|percent)?$", t)
        if m:
            tok = m.group(1)
            pct = int(tok) if tok.isdigit() else VOL_WORDS.get(tok)
            if pct is not None:
                pct = max(0, min(100, pct))
                vol = _master_volume()
                if vol is not None:
                    try:
                        vol.SetMasterVolumeLevelScalar(pct / 100.0, None)
                        reply = f"Volume set to {pct} percent."
                    except Exception:
                        reply = "I couldn't change the volume."
                else:
                    reply = "I couldn't reach the volume control."
                print_say(reply)
                speak(reply)
                return True

        # --- Mic mute: "mute my mic" / "unmute the microphone" ---
        if re.fullmatch(r"(?:please\s+)?(?:mute|unmute|turn\s+(?:on|off)|enable|disable|silence)\s+(?:my\s+|the\s+)?(?:mic|microphone|mic\s+input|mic\s+audio)s?", t):
            want_mute = not bool(re.search(r"\b(unmute|on|enable)\b", t))
            if _mic_mute(want_mute):
                reply = "Microphone muted." if want_mute else "Microphone unmuted."
            else:
                reply = "I couldn't reach the microphone."
            print_say(reply)
            speak(reply)
            return True

        # --- Speaker mute: "mute my speakers" / "unmute speakers" ---
        if re.fullmatch(r"(?:please\s+)?(?:mute|unmute|turn\s+(?:on|off)|enable|disable)\s+(?:my\s+|the\s+)?(?:speakers?|audio\s+output|sound)s?", t):
            want_mute = not bool(re.search(r"\b(unmute|on|enable)\b", t))
            if _speaker_mute(want_mute):
                reply = "Speakers muted." if want_mute else "Speakers unmuted."
            else:
                reply = "I couldn't reach the volume control."
            print_say(reply)
            speak(reply)
            return True

        # --- Mic volume: "set mic volume to 50" / "microphone volume forty" ---
        m = re.match(r"^(?:please\s+)?(?:set\s+|turn\s+)?(?:mic|microphone)\s*(?:volume|vol|level)?\s*(?:to\s+|at\s+)?([\da-z]+)\s*(?:%|percent)?$", t)
        if m:
            tok = m.group(1)
            pct = int(tok) if tok.isdigit() else VOL_WORDS.get(tok)
            if pct is not None:
                pct = max(0, min(100, pct))
                dev = _default_capture()
                vol = _ep_volume(dev) if dev else None
                if vol is not None:
                    try:
                        vol.SetMasterVolumeLevelScalar(pct / 100.0, None)
                        reply = f"Microphone volume set to {pct} percent."
                    except Exception:
                        reply = "I couldn't change the mic volume."
                else:
                    reply = "I couldn't reach the microphone."
                print_say(reply)
                speak(reply)
                return True

        # --- Switch mic: "switch mic to usb mic" / "change microphone to headset" ---
        m = re.match(r"^(?:please\s+)?(?:switch|change|set|use|make)\s+(?:my\s+|the\s+)?(?:mic|microphone|mic\s+input)\s*(?:to|as|on)\s+(.+?)\s*$", t)
        if m:
            target = m.group(1).strip()
            dev = _find_audio_device(target, 1)
            if dev is not None:
                if _set_audio_default(dev):
                    try:
                        name = dev.FriendlyName
                    except Exception:
                        name = target
                    reply = f"Microphone switched to {name}."
                else:
                    reply = "I found it but Windows wouldn't let me switch."
            else:
                reply = f"I couldn't find a microphone matching {target}. Say 'list microphones' to hear what's connected."
            print_say(reply)
            speak(reply)
            return True

        # --- "use X as my mic/speakers" word order ---
        m = re.match(r"^(?:please\s+)?use\s+(.+?)\s+as\s+(?:my\s+|the\s+)?(?:mic|microphone|mic\s+input|speakers?|audio\s+output|sound)\s*$", t)
        if m:
            target = m.group(1).strip()
            flow = 0 if re.search(r"\b(?:speaker|audio\s+output|sound)\b", t[t.rfind(" as "):]) else 1
            dev = _find_audio_device(target, flow)
            if dev is not None:
                if _set_audio_default(dev):
                    try:
                        name = dev.FriendlyName
                    except Exception:
                        name = target
                    reply = f"Audio switched to {name}."
                else:
                    reply = "I found it but Windows wouldn't let me switch."
            else:
                reply = f"I couldn't find an audio device matching {target}."
            print_say(reply)
            speak(reply)
            return True

        # --- Switch speakers: "change speakers to hdmi" / "set audio output to usb" ---
        m = re.match(r"^(?:please\s+)?(?:switch|change|set|use|make)\s+(?:my\s+|the\s+)?(?:speakers?|audio\s+output|sound\s+output|output)\s*(?:to|as|on)\s+(.+?)\s*$", t)
        if m:
            target = m.group(1).strip()
            dev = _find_audio_device(target, 0)
            if dev is not None:
                if _set_audio_default(dev):
                    try:
                        name = dev.FriendlyName
                    except Exception:
                        name = target
                    reply = f"Audio output switched to {name}."
                else:
                    reply = "I found it but Windows wouldn't let me switch."
            else:
                reply = f"I couldn't find speakers matching {target}. Say 'list speakers' to hear what's connected."
            print_say(reply)
            speak(reply)
            return True

        # --- List devices: "what microphones do I have" / "list speakers" ---
        if re.search(r"\b(?:list|show|what|which)\b", t) and re.search(r"\b(?:mic|microphone|speaker|audio\s+device|output\s+device)s?\b", t) and not re.search(r"\b(?:volume|mute|unmute|switch|change|set)\b", t):
            mics = _audio_device_names(1)
            spk = _audio_device_names(0)
            parts = []
            if mics:
                parts.append("Microphones: " + ", ".join(n.split(" (")[0] for n in mics[:5]))
            if spk:
                parts.append("Speakers: " + ", ".join(n.split(" (")[0] for n in spk[:5]))
            reply = ". ".join(parts) if parts else "I don't see any audio devices."
            print_say(reply)
            speak(reply)
            return True

        # --- Reminders: "remind me in 10 minutes to X" / "at 8pm to X" ---
        m = re.match(r"^(?:please\s+)?remind\s+me\s+(.+?)\s+to\s+(.+)$", t) or \
            re.match(r"^(?:please\s+)?(?:set|create|add)\s+(?:a\s+|the\s+)?reminder\s+(?:for\s+|in\s+)?(.+?)\s+to\s+(.+)$", t)
        daily_first = False
        if not m:
            m = re.match(r"^(?:please\s+)?(?:every\s+day|daily|each\s+day)\s+(.+?)\s+to\s+(.+)$", t)
            daily_first = bool(m)
        if m:
            when_txt = m.group(1).strip()
            task = m.group(2).strip().rstrip(".")
            if daily_first and not re.match(r"^(?:every\s+day|daily|each\s+day)\b", when_txt):
                when_txt = "every day " + when_txt
            when = _rem_parse_when(when_txt)
            if when and task:
                _rem_add(task, **when)
                if when.get("repeat") == "daily":
                    reply = f"Okay — I'll remind you {_fmt_when(when['fire_at'])} every day: {task}."
                else:
                    reply = f"Okay — I'll remind you {_fmt_when(when['fire_at'])}: {task}."
                print_say(reply)
                speak(reply)
                return True

        if re.fullmatch(r"(?:please\s+)?(?:my\s+|list\s+(?:my\s+|the\s+)?|show\s+(?:my\s+|the\s+)?)?reminders\s*", t):
            items = sorted(_rem_load(), key=lambda i: i.get("fire_at", 0))
            if items:
                lines = "; ".join(
                    f"{i.get('text', '')} {_fmt_when(i.get('fire_at', 0))}"
                    + (" daily" if i.get("repeat") == "daily" else "")
                    for i in items[:8])
                reply = f"You have {len(items)} reminder{'s' if len(items) != 1 else ''}: {lines}."
            else:
                reply = "No reminders set."
            print_say(reply)
            speak(reply)
            return True
        m = re.match(r"^(?:please\s+)?(?:cancel|clear|delete|remove|stop)\s+(?:all\s+|my\s+|the\s+)?reminders?(?:\s+(?:about|for|to|called)\s+(.+))?\s*$", t)
        if m:
            n = _rem_cancel((m.group(1) or "").strip().lower())
            reply = f"Cleared {n} reminder{'s' if n != 1 else ''}." if n else "No matching reminders."
            print_say(reply)
            speak(reply)
            return True

        # --- Window & system keys ---
        if re.fullmatch(r"(?:please\s+)?show\s+desktop", t) or \
           re.fullmatch(r"(?:please\s+)?(?:show|minimize\s+all|hide)\s+(?:all\s+)?(?:windows|open\s+windows)", t):
            combo([0x5B], 0x44)  # Win+D
            reply = "Showing the desktop."
            print_say(reply); speak(reply); return True
        if re.fullmatch(r"(?:please\s+)?(?:open\s+)?task\s+view", t):
            combo([0x5B], 0x09)  # Win+Tab
            reply = "Opening task view."
            print_say(reply); speak(reply); return True
        if re.fullmatch(r"(?:please\s+)?(?:open\s+)?(?:the\s+)?emoji\s*(?:picker|keyboard|panel)", t):
            combo([0x5B], 0xBE)  # Win+.
            reply = "Opening the emoji picker."
            print_say(reply); speak(reply); return True
        if re.fullmatch(r"(?:please\s+)?(?:windows|win)\s+dictation", t) or \
           re.fullmatch(r"(?:please\s+)?voice\s+typing\s+windows", t):
            combo([0x5B], 0x48)  # Win+H
            reply = "Opening Windows voice typing."
            print_say(reply); speak(reply); return True
        m = re.fullmatch(r"(?:please\s+)?snap\s+(?:this\s+|the\s+|my\s+)?(?:window\s+)?(left|right|up|down)", t)
        if m:
            side = m.group(1)
            combo([0x5B], {"left": 0x25, "right": 0x27, "up": 0x26, "down": 0x28}[side])
            reply = f"Snapping the window {side}."
            print_say(reply); speak(reply); return True
        if re.fullmatch(r"(?:please\s+)?(?:go\s+to\s+|switch\s+to\s+)?(?:the\s+)?next\s+(?:virtual\s+)?desktop", t) or \
           re.fullmatch(r"(?:please\s+)?next\s+workspace", t):
            combo([0x5B, 0x11], 0x27)  # Win+Ctrl+Right
            reply = "Switching to the next desktop."
            print_say(reply); speak(reply); return True
        if re.fullmatch(r"(?:please\s+)?(?:go\s+to\s+|switch\s+to\s+)?(?:the\s+)?previous\s+(?:virtual\s+)?desktop", t) or \
           re.fullmatch(r"(?:please\s+)?previous\s+workspace", t):
            combo([0x5B, 0x11], 0x25)  # Win+Ctrl+Left
            reply = "Switching to the previous desktop."
            print_say(reply); speak(reply); return True
        if re.fullmatch(r"(?:please\s+)?(?:put|send|switch)\s+(?:my\s+|the\s+)?(?:pc|computer|laptop)\s+to\s+sleep", t) or \
           re.fullmatch(r"(?:please\s+)?sleep\s+(?:my\s+|the\s+)?(?:pc|computer|laptop)", t):
            subprocess.Popen(["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"],
                             creationflags=CREATE_NO_WINDOW)
            reply = "Putting your PC to sleep."
            print_say(reply); speak(reply); return True

        # --- Read screen: OCR everything visible and speak it ---
        if (re.search(r"\b(?:read|reading)\b", t) and re.search(r"\b(?:screen|page|window|monitor|display|article)\b", t)) or \
           re.fullmatch(r"(?:please\s+)?what does (?:this|the|my) (?:page|screen|window) say", t):
            reply = "One moment — reading your screen."
            print_say(reply); speak(reply)
            def _read():
                try:
                    txt = screen_text()
                    if txt:
                        _speak_later(txt[:2400])
                    else:
                        _say("I couldn't find any readable text on screen.")
                except Exception as exc:
                    print(f"[read screen error] {exc}", flush=True)
            threading.Thread(target=_read, daemon=True).start()
            return True

        # --- Type: "type hello world" / "type this" ---
        m = re.match(r"^(?:please\s+)?type\s+(.+)$", t)
        if m and not re.match(r"type\s+(?:mode|this\s+for\s+me)\b.*\bon\b", t):
            payload = m.group(1).strip()
            if payload.lower() in ("this", "that", "it"):
                combo([0x11], 0x56)  # paste clipboard
                reply = "Pasted."
            else:
                _paste_text(payload, delay=0.3)
                reply = f"Typing: {payload[:60]}"
            print_say(reply); speak(reply); return True

        # --- Info & fun ---
        m = re.search(r"\btime\b.*\bin\s+(.+?)\s*$", t)
        if m:
            city = m.group(1).strip().lower().strip("?")
            tz = _CITY_TZ.get(city)
            if tz:
                def _tz():
                    try:
                        data = _http_json(f"https://worldtimeapi.org/api/timezone/{tz}", timeout=8)
                        dt = data.get("datetime", "")[:16].replace("T", " ")
                        msg = f"It's {dt} in {city.title()}."
                        print_say(msg); speak(msg)
                    except Exception:
                        _say("I couldn't reach the time service.")
                threading.Thread(target=_tz, daemon=True).start()
                return True
        stock_name = None
        if re.search(r"\b(?:stock|stocks|share\s+price|trading|share\s+market)\b", t) or \
           re.search(r"\bdoing\b", t):
            for k in sorted(_STOCK_MAP, key=len, reverse=True):
                if re.search(rf"\b{re.escape(k)}\b", t):
                    stock_name = k
                    break
        if stock_name:
            sym = _STOCK_MAP[stock_name]
            name = stock_name
            def _stk():
                try:
                    out = subprocess.run(
                        ["curl", "-s", "--max-time", "10",
                         f"https://stooq.com/q/l/?s={sym}.us&f=sd2t2ohlcv&h&e=csv"],
                        capture_output=True, text=True, timeout=15,
                        creationflags=CREATE_NO_WINDOW)
                    lines = [ln for ln in out.stdout.strip().splitlines() if ln.strip()]
                    parts = lines[-1].split(",") if lines else []
                    if len(parts) >= 5 and parts[0].lower() != "n/d":
                        msg = f"{name.title()} is trading at {parts[4]}."
                    else:
                        msg = f"I couldn't find a stock for {name}."
                    print_say(msg); speak(msg)
                except Exception:
                    _say("I couldn't reach the stock service.")
            threading.Thread(target=_stk, daemon=True).start()
            return True
        m = re.match(r"^(?:please\s+)?convert\s+(.+?)\s+(?:to|into|in)\s+([a-zA-Z$€£₹]{3,4})\s*$", t)
        if m:
            amt_txt, cur = m.group(1).strip(), m.group(2).strip().upper()
            try:
                amt = float(re.sub(r"[^\d.]", "", amt_txt))
            except Exception:
                amt = None
            if amt is not None:
                curmap = {"usd": "USD", "dollar": "USD", "dollars": "USD", "$": "USD",
                          "eur": "EUR", "euro": "EUR", "euros": "EUR", "€": "EUR",
                          "gbp": "GBP", "pound": "GBP", "pounds": "GBP", "£": "GBP",
                          "inr": "INR", "rupee": "INR", "rupees": "INR", "₹": "INR",
                          "bdt": "BDT", "taka": "BDT", "৳": "BDT",
                          "aed": "AED", "dirham": "AED", "sgd": "SGD", "jpy": "JPY",
                          "cad": "CAD", "aud": "AUD", "chf": "CHF"}
                src = "USD"
                for k, v in curmap.items():
                    if re.search(rf"\b{k}\b", amt_txt.lower()) or k == cur.lower():
                        src = v
                        break
                def _fx():
                    try:
                        rates = _fx_rates()
                        if rates and cur in rates:
                            val = amt * rates[cur] / rates.get(src, 1)
                            msg = f"{amt:g} {src} is about {val:,.2f} {cur}."
                        else:
                            msg = "I couldn't get exchange rates right now."
                        print_say(msg); speak(msg)
                    except Exception:
                        _say("I couldn't reach the currency service.")
                threading.Thread(target=_fx, daemon=True).start()
                return True
        m = re.match(r"^(?:please\s+)?define\s+(.+?)\s*$", t) or \
            re.match(r"^(?:please\s+)?what does\s+(.+?)\s+mean\s*$", t) or \
            re.match(r"^(?:please\s+)?(?:whats|what's|what is)\s+the\s+meaning\s+of\s+(.+?)\s*$", t) or \
            re.match(r"^(?:please\s+)?meaning of\s+(.+?)\s*$", t)
        if m and len(m.group(1)) < 40:
            word = m.group(1).strip().rstrip("?")
            def _def():
                try:
                    data = _http_json(
                        f"https://api.dictionaryapi.dev/api/v2/entries/en/{urllib.parse.quote(word)}",
                        timeout=10)
                    entry = data[0]
                    phon = entry.get("phonetic") or ""
                    d = entry["meanings"][0]["definitions"][0]["definition"]
                    msg = f"{word}: {d}" + (f" ({phon})" if phon else "")
                    print_say(msg); speak(msg)
                except Exception:
                    _say(f"I couldn't find a definition for {word}.")
            threading.Thread(target=_def, daemon=True).start()
            return True
        m = re.match(r"^(?:please\s+)?translate\s+(.+?)\s+(?:to|into|in)\s+(.+?)\s*$", t) or \
            re.match(r"^(?:please\s+)?how do you say\s+(.+?)\s+in\s+(.+?)\s*$", t)
        if m:
            text_in, lang = m.group(1).strip(), m.group(2).strip().lower().strip("?")
            code = _LANG_MAP.get(lang)
            if code:
                def _tr():
                    try:
                        data = _http_json(
                            "https://api.mymemory.translated.net/get?"
                            + urllib.parse.urlencode({"q": text_in, "langpair": f"en|{code}"}),
                            timeout=12)
                        out = data.get("responseData", {}).get("translatedText", "")
                        msg = out if out else "Translation failed."
                        print_say(msg); speak(msg)
                    except Exception:
                        _say("I couldn't reach the translator.")
                threading.Thread(target=_tr, daemon=True).start()
                return True
        if re.fullmatch(r"(?:please\s+)?(?:(?:tell|say|give)\s+(?:me\s+)?(?:a\s+)?)?jokes?|make me laugh", t):
            def _jk():
                try:
                    data = _http_json("https://official-joke-api.appspot.com/random_joke", timeout=10)
                    msg = f"{data.get('setup', '')} ... {data.get('punchline', '')}"
                    print_say(msg); speak(msg)
                except Exception:
                    _say("I couldn't reach the joke service.")
            threading.Thread(target=_jk, daemon=True).start()
            return True
        if re.fullmatch(r"(?:please\s+)?(?:tell|say|give)\s+(?:me\s+)?(?:a\s+)?(?:random\s+|useless\s+)?fact", t):
            def _fc():
                try:
                    data = _http_json(
                        "https://uselessfacts.jsph.plaintext.com/random?json&language=en", timeout=10)
                    msg = data.get("text", "No fact found.")
                    print_say(msg); speak(msg)
                except Exception:
                    _say("I couldn't reach the fact service.")
            threading.Thread(target=_fc, daemon=True).start()
            return True
        if re.search(r"\b(?:what|which|show|tell)\b", t) and re.search(r"\b(?:wi-?fi|network|ssid)\b", t):
            def _wf():
                try:
                    out = subprocess.run(
                        ["netsh", "wlan", "show", "interfaces"],
                        capture_output=True, text=True, timeout=10,
                        creationflags=CREATE_NO_WINDOW)
                    ssid = ""
                    for ln in out.stdout.splitlines():
                        if "SSID" in ln and "BSSID" not in ln:
                            ssid = ln.split(":", 1)[-1].strip()
                            break
                    msg = f"You're connected to {ssid}." if ssid else "I don't see a Wi-Fi network."
                    print_say(msg); speak(msg)
                except Exception:
                    _say("I couldn't check your Wi-Fi.")
            threading.Thread(target=_wf, daemon=True).start()
            return True
        if re.search(r"\b(?:uptime|how long (?:has|have) (?:my|the) (?:pc|computer|laptop|machine) been on|been running)\b", t):
            try:
                import psutil
                up = time.time() - psutil.boot_time()
                days, rem = divmod(int(up), 86400)
                hrs = rem // 3600
                msg = f"Your PC has been on for {days} day{'s' if days != 1 else ''}, {hrs} hours."
                print_say(msg); speak(msg)
            except Exception:
                _say("I couldn't check the uptime.")
            return True
        if re.fullmatch(r"(?:please\s+)?(?:flip|toss)\s+(?:a\s+|the\s+)?coin|heads or tails", t):
            import random as _r
            msg = "Heads!" if _r.random() < 0.5 else "Tails!"
            print_say(msg); speak(msg); return True
        if re.fullmatch(r"(?:please\s+)?(?:roll|toss)\s+(?:a\s+|the\s+)?dice|roll the dice|dice roll", t):
            import random as _r
            n = _r.randint(1, 6)
            msg = f"You rolled a {n}."
            print_say(msg); speak(msg); return True
        m = re.search(r"random\s+(?:number\s+)?(?:between\s+)?(\d+)\s+(?:and|to)\s+(\d+)", t)
        if m:
            import random as _r
            a, b = int(m.group(1)), int(m.group(2))
            if a > b:
                a, b = b, a
            n = _r.randint(a, b)
            msg = f"Random number: {n}."
            print_say(msg); speak(msg); return True
        m = re.match(r"^(?:please\s+)?pick\s+(?:a\s+|an\s+)?(?:random\s+)?(?:one|option|number)\s+from\s+(.+)$", t)
        if m:
            opts = [o.strip() for o in re.split(r"[,/]|\bor\b|\band\b", m.group(1)) if o.strip()]
            if len(opts) >= 2:
                import random as _r
                pick = _r.choice(opts)
                msg = f"I'll pick {pick}."
                print_say(msg); speak(msg); return True

        # --- QR code: "qr code for X" / "make a qr code of X" ---
        m = re.match(r"^(?:please\s+)?(?:make|create|generate|show|give\s+me)\s+(?:a\s+|the\s+)?qr\s*code\s+(?:for|of|to)\s+(.+?)\s*$", t) or \
            re.match(r"^(?:please\s+)?qr\s*code\s+(?:for|of|to)\s+(.+?)\s*$", t)
        if m:
            content = m.group(1).strip()
            if content.lower() in ("my clipboard", "clipboard", "this", "that"):
                content = _clipboard_get()
            if content:
                def _qr():
                    try:
                        import segno
                        path = _j("qr-code.png")
                        segno.make(content, error="m").save(path, scale=10, border=3)
                        os.startfile(path)
                        _say("Done — your QR code is open.")
                    except Exception as exc:
                        print(f"[qr error] {exc}", flush=True)
                        _say("I couldn't make the QR code.")
                threading.Thread(target=_qr, daemon=True).start()
                reply = "Making your QR code."
                print_say(reply); speak(reply); return True

        # --- Press a key: "press enter" / "hit escape" / "press f5" ---
        m = re.fullmatch(r"(?:please\s+)?(?:press|hit|push|tap)\s+(?:the\s+)?(enter|return|escape|esc|tab|backspace|delete|space|up|down|left|right|home|end|page\s*up|page\s*down|f\d{1,2})", t)
        if m:
            keyname = m.group(1).replace(" ", "")
            vkmap = {"enter": 0x0D, "return": 0x0D, "escape": 0x1B, "esc": 0x1B,
                     "tab": 0x09, "backspace": 0x08, "delete": 0x2E, "space": 0x20,
                     "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27,
                     "home": 0x24, "end": 0x23, "pageup": 0x21, "pagedown": 0x22}
            if keyname.startswith("f") and keyname[1:].isdigit():
                vk = 0x6F + int(keyname[1:])
            else:
                vk = vkmap.get(keyname)
            if vk:
                tap_key(vk)
                reply = f"Pressed {keyname}."
                print_say(reply); speak(reply); return True

        # --- Form fill: "write 40 in age" / "type CT scan into brief description" ---
        m = re.match(r"^(?:please\s+)?(?:write|type|enter|put|fill)\s+(.+?)\s+"
                     r"(in|into|inside|for)\s+(?:the\s+|a\s+|an\s+)?(.+?)\s*$", t)
        if m:
            value, field = m.group(1).strip(), m.group(3).strip()
            if (2 < len(field) < 60 and 0 < len(value) < 300
                    and not re.fullmatch(r"[\d\s:.,/%\-]+", field)):
                pos = _ocr_find(field)
                if pos:
                    def _ff():
                        ok = _form_fill_pos(pos, value)
                        _say(f"Filled {field} with: {value[:60]}"
                             if ok else f"I couldn't type into {field}.")
                    threading.Thread(target=_ff, daemon=True).start()
                    reply = f"Filling {field}."
                    print_say(reply); speak(reply); return True
                # field not visible — fall through to normal handling

        # --- Form fill, cell to the right: "write 5 next to ct scan" ---
        m = re.match(r"^(?:please\s+)?(?:write|type|enter|put|fill)\s+(.+?)\s+"
                     r"(?:next to|beside|by|after)\s+(?:the\s+|a\s+|an\s+)?(.+?)\s*$", t)
        if m:
            value, field = m.group(1).strip(), m.group(2).strip()
            if 2 < len(field) < 60 and 0 < len(value) < 300:
                pos = _ocr_find(field)
                if pos:
                    def _fr():
                        ok = _form_fill_pos(pos, value, side="right")
                        _say(f"Filled {field} with: {value[:60]}"
                             if ok else f"I couldn't type into {field}.")
                    threading.Thread(target=_fr, daemon=True).start()
                    reply = f"Filling next to {field}."
                    print_say(reply); speak(reply); return True

        # --- Dropdown select: "select gynaecology in case type" ---
        m = re.match(r"^(?:please\s+)?(?:select|choose|pick)\s+(.+?)\s+"
                     r"(?:in|from|for)\s+(?:the\s+|a\s+|an\s+)?(.+?)\s*$", t)
        if m:
            option, field = m.group(1).strip(), m.group(2).strip()
            if 2 < len(field) < 60 and 0 < len(option) < 120:
                pos = _ocr_find(field)
                if pos:
                    def _fs():
                        ok = _form_select_pos(pos, option)
                        _say(f"Selected {option} in {field}."
                             if ok else f"I couldn't select {option} in {field}.")
                    threading.Thread(target=_fs, daemon=True).start()
                    reply = f"Selecting {option} in {field}."
                    print_say(reply); speak(reply); return True

        # --- Menu/tab nav: "go to dashboard" / "click on training assessment" ---
        m = re.match(r"^(?:please\s+)?(?:go to|navigate to|open the tab|click on)\s+"
                     r"(?:the\s+)?(.+?)\s*$", t)
        if m:
            dest = m.group(1).strip()
            if 2 < len(dest) < 60 and not re.search(
                    r"\b(?:sleep|website|url|google|youtube)\b", dest):
                pos = _ocr_find(dest)
                if pos:
                    def _nav():
                        _click(pos[0], pos[1])
                        _say(f"Opened {dest}.")
                    threading.Thread(target=_nav, daemon=True).start()
                    reply = f"Going to {dest}."
                    print_say(reply); speak(reply); return True

        # --- Timer: "set a timer for 10 minutes" / "10 minute timer" ---
        m = re.search(r"^(?:please\s+)?(?:set|start|sit|sat|set\s+a|start\s+a)?\s*(?:a\s+|the\s+)?timer\s+(?:for\s+)?(.+?)\s*$", t) or \
            re.search(r"^(.+?)\s+(?:timer|alarm|reminder)\s*$", t)
        if m and re.search(r"\b(?:timer|alarm|reminder)\b", t):
            tail = m.group(1).strip()
            dur_m = re.search(r"(.+?)\s*(minutes?|mins?|seconds?|secs?|hours?|hrs?)\b", tail)
            if dur_m:
                num = _spoken_num(dur_m.group(1).strip())
                unit = dur_m.group(2)
                if num is not None:
                    secs = num * (3600 if unit.startswith("h") else 60 if unit.startswith("m") else 1)
                    label = tail[:dur_m.start()].strip(" for")
                    def _fire(lbl=label, s=secs):
                        try:
                            beep(1200, 0.3, 0.5)
                            time.sleep(0.15)
                            beep(1200, 0.3, 0.5)
                        except Exception:
                            pass
                        _say(f"Time's up{f' for {lbl}' if lbl else ''}.")
                    tm = threading.Timer(secs, _fire)
                    tm.daemon = True
                    tm.start()
                    TIMERS.append(tm)
                    reply = f"Timer set for {num} {unit.rstrip('s')}s" + (f", {label}." if label else ".")
                    print_say(reply)
                    speak(reply)
                    return True

        if re.fullmatch(r"(?:please\s+)?(?:cancel|stop|clear|delete|turn\s+off)\s+(?:the\s+|my\s+|all\s+)?(?:timers?|alarms?|reminders?)", t):
            n = 0
            for tm in TIMERS:
                try:
                    tm.cancel()
                    n += 1
                except Exception:
                    pass
            TIMERS.clear()
            reply = f"Cancelled {n} timer{'s' if n != 1 else ''}." if n else "No timers running."
            print_say(reply)
            speak(reply)
            return True

        # --- Stopwatch: "start stopwatch" / "stop stopwatch" ---
        if re.fullmatch(r"(?:please\s+)?(?:start|begin|go)\s+(?:the\s+|my\s+)?stopwatch", t):
            _STOPWATCH["t"] = time.time()
            reply = "Stopwatch started."
            print_say(reply)
            speak(reply)
            return True
        if re.fullmatch(r"(?:please\s+)?(?:stop|check|read|what'?s|how long)\s+(?:the\s+|my\s+)?stopwatch", t) or \
           re.fullmatch(r"(?:please\s+)?how long has (?:the\s+|my\s+)?stopwatch been running", t):
            if "t" in _STOPWATCH:
                el = time.time() - _STOPWATCH["t"]
                mnt, sec = divmod(int(el), 60)
                reply = f"Stopwatch shows {mnt} minutes and {sec} seconds."
                if re.match(r"^.*stop", t):
                    _STOPWATCH.clear()
                    reply += " Stopped."
            else:
                reply = "The stopwatch isn't running. Say 'start stopwatch' first."
            print_say(reply)
            speak(reply)
            return True

        # --- Dictation mode: speak → it types ---
        if re.match(r"^(?:please\s+)?(?:dictation|voice\s+typing|type\s+mode|dictate)\s+"
                    r"(?:on|start|enable|begin|activate)\s*$", t):
            _DICTATION["on"] = True
            reply = ("Dictation on. Hold insert, say what you want typed, and "
                     "I'll put it on screen. Say dictation off when you're done.")
            print_say(reply)
            speak(reply)
            return True
        if re.match(r"^(?:please\s+)?(?:dictation|voice\s+typing|type\s+mode|dictate)\s+"
                    r"(?:off|stop|disable|end|deactivate)\s*$", t):
            _DICTATION["on"] = False
            reply = "Dictation off."
            print_say(reply)
            speak(reply)
            return True

        # --- System: lock PC / recycle bin / IP / camera ---
        if re.match(r"^(?:please\s+)?lock\s+(?:my\s+|the\s+|this\s+)?"
                    r"(?:pc|computer|laptop|screen|workstation|session)\s*$", t) or t == "lock pc":
            subprocess.Popen(["rundll32.exe", "user32.dll,LockWorkStation"],
                             creationflags=CREATE_NO_WINDOW)
            reply = "Locking your PC."
            print_say(reply)
            speak(reply)
            return True
        if re.match(r"^(?:please\s+)?empty\s+(?:the\s+|my\s+)?recycle\s*bin\s*$", t):
            def _bin():
                try:
                    subprocess.run(
                        ["powershell", "-NoProfile", "-Command",
                         "Clear-RecycleBin -Force -ErrorAction SilentlyContinue"],
                        capture_output=True, timeout=30, creationflags=CREATE_NO_WINDOW)
                except Exception:
                    pass
            threading.Thread(target=_bin, daemon=True).start()
            reply = "Emptying the recycle bin."
            print_say(reply)
            speak(reply)
            return True
        if re.match(r"^(?:please\s+)?(?:what(?:'s| is| are)\s+)?my\s+ip(?:\s+address)?\s*$", t) \
                or re.match(r"^(?:please\s+)?what(?:'s| is)\s+my\s+public\s+ip\s*$", t):
            def _ip():
                try:
                    out = subprocess.run(
                        ["curl", "-s", "--max-time", "8", "https://api.ipify.org"],
                        capture_output=True, text=True, timeout=12,
                        creationflags=CREATE_NO_WINDOW)
                    ip = out.stdout.strip()
                    msg = f"Your IP address is {ip}." if ip else "I couldn't get your IP."
                    print_say(msg)
                    speak(msg)
                except Exception:
                    pass
            threading.Thread(target=_ip, daemon=True).start()
            return True
        if re.match(r"^(?:please\s+)?open\s+(?:the\s+)?camera\s*$", t):
            subprocess.Popen(
                ["explorer.exe", "shell:AppsFolder\\Microsoft.WindowsCamera_8wekyb3d8bbwe!App"],
                creationflags=CREATE_NO_WINDOW)
            reply = "Opening the camera."
            print_say(reply)
            speak(reply)
            return True

        # --- Clipboard: "copy that" / "paste" / "what's on my clipboard" ---
        if re.fullmatch(r"(?:please\s+)?(?:copy|copy\s+that|copy\s+it|copy\s+this)", t):
            combo([0x11], 0x43)  # Ctrl+C
            reply = "Copied."
            print_say(reply)
            speak(reply)
            return True
        if re.fullmatch(r"(?:please\s+)?(?:paste|paste\s+that|paste\s+it|paste\s+this)", t):
            combo([0x11], 0x56)  # Ctrl+V
            reply = "Pasted."
            print_say(reply)
            speak(reply)
            return True
        if re.search(r"\bclipboard\b", t) and re.search(r"\b(?:what|read|show|tell|check|clear|empty)\b", t):
            if re.search(r"\b(?:clear|empty)\b", t):
                _set_clipboard("")
                reply = "Clipboard cleared."
            else:
                clip = _clipboard_get()
                if clip:
                    short = clip if len(clip) <= 200 else clip[:200] + "..."
                    reply = f"Your clipboard says: {short}"
                else:
                    reply = "Your clipboard is empty."
            print_say(reply)
            speak(reply)
            return True

        # --- Notes: "take a note X" / "jot down X" / "my notes" ---
        m = re.match(r"^(?:please\s+)?(?:take\s+a\s+note|make\s+a\s+note|jot\s+down|add\s+(?:a\s+)?note|note\s+down|note\s+that|note\s+to\s+self|leave\s+(?:a\s+)?note)\s*(?:that\s+|to\s+buy\s+|to\s+do\s+)?(.+?)\s*$", t)
        if m and m.group(1).strip():
            _notes_add(m.group(1).strip())
            reply = "Noted."
            print_say(reply)
            speak(reply)
            return True
        if re.fullmatch(r"(?:please\s+)?(?:read|what are|show|list|tell me)\s+(?:me\s+)?(?:my\s+|the\s+)?notes?|(?:please\s+)?my notes", t):
            notes = _notes_list()
            if notes:
                shown = "; ".join(n.split("—", 1)[-1].strip() for n in notes[-10:])
                reply = f"You have {len(notes)} notes: {shown}."
            else:
                reply = "No notes yet. Say 'take a note' followed by what to remember."
            print_say(reply)
            speak(reply)
            return True
        if re.fullmatch(r"(?:please\s+)?(?:clear|delete|erase)\s+(?:my\s+|all\s+)?notes?", t):
            try:
                open(NOTES_PATH, "w").close()
            except OSError:
                pass
            reply = "Notes cleared."
            print_say(reply)
            speak(reply)
            return True

        # --- Files/folders: "open downloads folder" / "find my resume" ---
        m = re.match(r"^(?:please\s+)?open\s+(?:my\s+|the\s+)?(desktop|documents?|downloads?|pictures?|photos?|music|videos?)\s*(folder|directory)?\s*$", t)
        if m and (m.group(2) or m.group(1) in ("desktop", "document", "documents", "download", "downloads")):
            folder = {"document": "documents", "documents": "documents",
                      "download": "downloads", "downloads": "downloads",
                      "photo": "pictures", "photos": "pictures",
                      "picture": "pictures", "pictures": "pictures",
                      "video": "videos", "videos": "videos"}.get(m.group(1), m.group(1))
            uri = _known_folder(folder)
            if uri:
                os.startfile(uri)
                reply = f"Opened your {folder} folder."
            else:
                reply = f"I don't know a {folder} folder."
            print_say(reply)
            speak(reply)
            return True
        m = re.match(r"^(?:please\s+)?(?:find|locate|search(?:\s+my\s+(?:pc|computer))?\s+for|where\s+is|where\s+are)\s+(?:my\s+|the\s+)?(.+?)\s*$", t)
        if m and re.search(r"\b(?:file|document|doc|resume|cv|photo|picture|song|video|folder|pdf|notes?|passport|license|licence|certificate|transcript|contract|invoice|receipt|ticket|assignment|project|presentation|spreadsheet|excel|form|application|wallet|card|bill|tax|id)\b", t + " " + m.group(1)):
            q = m.group(1).strip()
            q = re.sub(r"\s+(?:file|document|folder)$", "", q).strip()
            path = _find_user_file(q)
            if path:
                os.startfile(path)
                reply = f"Found it — {os.path.basename(path)}. Opening it now."
            else:
                reply = f"I couldn't find {q} on your PC."
            print_say(reply)
            speak(reply)
            return True

        # --- Window management ---
        if re.fullmatch(r"(?:please\s+)?minimi[sz]e\s+(?:the\s+|my\s+)?(?:window|app|program)", t):
            _u32.ShowWindow(_fg_hwnd(), SW_MINIMIZE)
            reply = "Window minimized."
            print_say(reply)
            speak(reply)
            return True
        if re.fullmatch(r"(?:please\s+)?(?:maximi[sz]e|full\s*screen)\s+(?:the\s+|my\s+)?(?:window|app|program)", t):
            _u32.ShowWindow(_fg_hwnd(), SW_MAXIMIZE)
            reply = "Window maximized."
            print_say(reply)
            speak(reply)
            return True
        if re.fullmatch(r"(?:please\s+)?(?:restore|unmaximize|exit\s+full\s*screen)\s+(?:the\s+|my\s+)?(?:window|app|program)", t):
            _u32.ShowWindow(_fg_hwnd(), SW_RESTORE)
            reply = "Window restored."
            print_say(reply)
            speak(reply)
            return True
        if re.fullmatch(r"(?:please\s+)?close\s+(?:the\s+|my\s+)?tab\b.*", t):
            combo([0x11], 0x57)  # Ctrl+W — closes the tab, not the app
            reply = "Tab close sent."
            print_say(reply)
            speak(reply)
            return True
        if re.fullmatch(r"(?:please\s+)?close\s+(?:the\s+|my\s+)?(?:window|app|program)\b.*", t):
            _u32.PostMessageW(_fg_hwnd(), WM_CLOSE, 0, 0)
            reply = "Close request sent."
            print_say(reply)
            speak(reply)
            return True
        if re.fullmatch(r"(?:please\s+)?(?:next|previous|last)\s+(?:window|app)", t) or \
           re.fullmatch(r"(?:please\s+)?alt\s*tab", t):
            if "previous" in t or "last" in t:
                combo([0x12, 0x10], 0x09)  # Alt+Shift+Tab
            else:
                combo([0x12], 0x09)  # Alt+Tab
            reply = "Done."
            print_say(reply)
            speak(reply)
            return True
        m = re.match(r"^(?:please\s+)?(?:switch\s+to|focus|bring\s+up|go\s+to|jump\s+to)\s+(?:the\s+|my\s+)?(?:window\s+)?(?:titled\s+|called\s+)?(.+?)\s*$", t)
        if m and re.search(r"\bwindow\b|\btitled\b|\bcalled\b", t):
            frag = re.sub(r"\s*(?:window|titled|called)\s*$", "", m.group(1)).strip()
            title = _switch_to_window(frag)
            reply = f"Switched to {title}." if title else f"I couldn't find a window matching {frag}."
            print_say(reply)
            speak(reply)
            return True

        # --- What's playing / now playing ---
        if re.fullmatch(r"(?:please\s+)?(?:what'?s|what is|whats)\s+(?:playing|on|this song|this video|the song|the video)|now playing|what am i (?:listening|watching) to|what song is (?:this|playing)", t):
            title = _fg_title()
            title = re.sub(r"\s*[-–—]\s*(YouTube|Spotify|Chrome|Opera|Netflix|Google Chrome.*|Microsoft Edge.*)$", "", title).strip()
            reply = f"Now playing: {title}." if title else "I can't tell what's playing — the window has no title."
            print_say(reply)
            speak(reply)
            return True

        # --- PC stats / battery ---
        if re.fullmatch(r"(?:please\s+)?(?:how'?s|how is|what'?s|check|show|give me|read)\s+(?:my\s+|the\s+)?(?:pc|computer|system|laptop|stats?|status|cpu|memory|ram|disk|battery)(?:\s+(?:usage|status|level|health|space|percent))?|(?:please\s+)?(?:pc|computer|system)\s+(?:stats|status|health)|battery (?:status|level|percent|life)|(?:cpu|memory|ram|disk)\s+(?:usage|status|space)", t):
            reply = _pc_stats()
            print_say(reply)
            speak(reply)
            return True

        # --- Weather ---
        m = re.match(r"^(?:please\s+)?(?:what'?s|what is|how'?s|tell me|check|get)\s+(?:the\s+)?weather(?:\s+(?:in|for|at|of)\s+(.+?))?\s*$", t) or \
            re.match(r"^(?:please\s+)?weather(?:\s+(?:in|for|at|of)\s+(.+?))?\s*$", t)
        if m:
            reply = _weather((m.group(1) or "").strip())
            print_say(reply)
            speak(reply)
            return True

        # --- Screenshot ---
        if re.fullmatch(r"(?:please\s+)?(?:take|snap|capture)\s+(?:a\s+|the\s+)?(?:screen\s*shot|screen\s*cap|screenshot)", t) or \
           re.fullmatch(r"(?:please\s+)?screenshot", t):
            p = _screenshot()
            if p:
                os.startfile(p)
                reply = f"Screenshot saved and opened — {os.path.basename(p)}."
            else:
                reply = "I couldn't take the screenshot."
            print_say(reply)
            speak(reply)
            return True

        # --- Do Not Disturb ---
        m = re.fullmatch(r"(?:please\s+)?(?:turn|switch|set|enable|disable|activate|deactivate)?\s*(?:on\s+|off\s+)?do\s*not\s*disturb(?:\s+(?:on|off))?|(?:please\s+)?(?:enable|disable|activate|deactivate|turn\s+on|turn\s+off|switch\s+on|switch\s+off)\s+do\s*not\s*disturb|quiet\s+(?:mode|hours)\s+(?:on|off)", t)
        if m:
            want_on = not re.search(r"\b(off|disable|deactivate)\b", t)
            if _dnd_set(want_on):
                reply = "Do not disturb is on — notifications are silenced." if want_on else "Do not disturb is off — notifications are back."
            else:
                reply = "I couldn't change notification settings."
            print_say(reply)
            speak(reply)
            return True

        # --- Wake word toggle ---
        if re.search(r"\bwake\s*word\b", t) or re.search(r"\bhey\s+aegis\s+(?:mode|wake|listen)\b", t):
            want_on = not bool(re.search(r"\b(?:off|disable|stop|turn\s+off)\b", t))
            _WAKE["on"] = want_on
            if not want_on:
                _popup_hide()
            reply = "Wake word is on — say 'hey aegis' anytime." if want_on else "Wake word is off."
            print_say(reply)
            speak(reply)
            return True

        # --- Media aliases: "spotify next" / "music pause" ---
        m = re.fullmatch(r"(?:please\s+)?(?:spotify|music|song|media)\s+(next|skip|pause|play|resume|previous|back|stop)\b.*", t)
        if m:
            act = m.group(1)
            vk = {"next": 0xB0, "skip": 0xB0, "previous": 0xB1, "back": 0xB1,
                  "pause": 0xB3, "play": 0xB3, "resume": 0xB3, "stop": 0xB2}[act]
            tap_key(vk)
            reply = "Done."
            print_say(reply)
            speak(reply)
            return True

        # --- Macros: voice-defined command shortcuts ---
        m = re.match(r"^(?:please\s+)?when i say\s+(.+?)\s+(?:do|then|,|run)\s+(.+?)\s*$", t) or \
            re.match(r"^(?:please\s+)?(?:create|make|add|set)\s+(?:a\s+)?macro\s+(.+?)\s+(?:to|do|for)\s+(.+?)\s*$", t)
        if m:
            trig = re.sub(r"[^\w\s']", "", m.group(1).lower()).strip()
            cmd = m.group(2).strip()
            if trig and cmd:
                macros = _macros_load()
                macros[trig] = cmd
                _macros_save(macros)
                reply = f"Got it — when you say '{trig}' I'll run that."
                print_say(reply)
                speak(reply)
                return True
        if re.fullmatch(r"(?:please\s+)?(?:list|show|what are)\s+(?:my\s+|the\s+)?macros?", t):
            macros = _macros_load()
            reply = ("Your macros: " + ", ".join(f"'{k}'" for k in list(macros)[:10]) + ".") if macros else "No macros yet. Say 'when I say X do Y' to create one."
            print_say(reply)
            speak(reply)
            return True
        m = re.match(r"^(?:please\s+)?(?:delete|remove|forget|erase)\s+(?:the\s+|my\s+)?macro\s+(.+?)\s*$", t)
        if m:
            trig = re.sub(r"[^\w\s']", "", m.group(1).lower()).strip()
            macros = _macros_load()
            if macros.pop(trig, None) is not None:
                _macros_save(macros)
                reply = f"Macro '{trig}' deleted."
            else:
                reply = f"No macro named '{trig}'."
            print_say(reply)
            speak(reply)
            return True

        # --- Bluetooth: "connect HOCO W35" / "connect to hoco w35 in bluetooth" ---
        m = re.match(r"^(?:please\s+)?(?:connect|pair|link|join)(?:\s+to)?\s+(?:my\s+|the\s+)?(.+?)\s*(?:(?:in|on|via|over|through|with|using)\s+)?(?:bluetooth\s*)?$", t) or \
            re.match(r"^(?:please\s+)?bluetooth\s+(?:connect|pair|link)\s+(?:my\s+|the\s+)?(.+?)\s*$", t)
        if m and re.search(r"\b(bluetooth|hoco|headphone|earphone|earbud|speaker|headset|airpods?|buds?)\b", t + " " + m.group(1)):
            dev = m.group(1).strip()
            dev = re.sub(r"\b(bluetooth|device)\b\s*$", "", dev).strip()
            if dev:
                found = _bt_paired(dev)
                _bt_radio("On")  # make sure the radio is on first
                try:
                    os.startfile("ms-settings:bluetooth")
                except OSError:
                    pass
                target_dev = found or dev
                threading.Thread(target=_bt_connect_click, args=(target_dev,), daemon=True).start()
                if found:
                    reply = f"Connecting {found} — I opened Bluetooth settings and I'm clicking Connect for you."
                else:
                    reply = f"I don't see {dev} paired yet — I opened Bluetooth settings so you can pair it."
                print_say(reply)
                speak(reply)
                return True

        if re.fullmatch(r"(?:please\s+)?(?:(?:is\s+)?bluetooth\s+(?:on|off|status)|(?:turn|switch|set)\s+(?:on\s+|off\s+)?bluetooth(?:\s+(?:on|off))?|(?:turn|switch)\s+(?:on|off)\s+bluetooth|(?:enable|disable)\s+bluetooth)", t):
            want_off = bool(re.search(r"\b(off|disable|down)\b", t))
            is_query = bool(re.search(r"\b(status|is|state)\b", t)) and not want_off
            if want_off:
                res = _bt_radio("Off")
                reply = "Bluetooth is off." if "OK" in res or "NOCHANGE" in res else f"Couldn't toggle Bluetooth ({res or 'no response'})."
            elif is_query:
                res = _bt_radio("Query")
                state = "on" if re.search(r":On", res or "") else ("off" if re.search(r":Off", res or "") else "unknown")
                reply = f"Bluetooth is {state}."
            else:
                res = _bt_radio("On")
                reply = "Bluetooth is on." if "OK" in res or "NOCHANGE" in res else f"Couldn't toggle Bluetooth ({res or 'no response'})."
            print_say(reply)
            speak(reply)
            return True

        # --- Auto-allow rules: "auto allow devin", "stop auto allowing devin" ---
        m = re.match(
            r"^(?:please\s+)?(?:stop|disable|remove|turn\s+off|delete|no\s+more)\s+"
            r"(?:the\s+|my\s+)?(?:auto[\s-]?|always[\s-]?)*"
            r"(?:allow\w*|approve\w*|accept\w*)(?:\s+permissions?)?"
            r"(?:\s+(?:in|for|on|of|from|to)\s+|\s+)?(.+?)\s*$",
            t,
        )
        if m:
            kw = m.group(1).strip().strip(".")
            rules = _autorules_load()
            kept = [(a, k) for a, k in rules if k != kw]
            if len(kept) != len(rules):
                _autorules_save(kept)
                reply = f"Stopped auto-allowing {kw}."
            else:
                reply = f"I don't have an auto-allow rule for {kw}."
            print_say(reply)
            speak(reply)
            return True
        m = re.match(
            r"^(?:please\s+)?(?:(?:auto|always|just)\s+|auto[\s-]|always[\s-])*"
            r"(?:allow|approve|accept|allowing|approving|accepting)"
            r"(?:\s+permissions?|\s+permission\s+prompts?)?"
            r"(?:\s+(?:in|for|on|of|to)\s+|\s+)?(.+?)\s*(?:permissions?|prompts?|permission\s+prompts?)?\s*$",
            t,
        )
        if m and re.search(r"\b(auto|always|permission|prompt)\b", t):
            kw = m.group(1).strip().strip(".")
            if kw and kw not in ("it", "that", "this", "me", "everything"):
                rules = _autorules_load()
                if not any(k == kw for _a, k in rules):
                    rules.append(("allow", kw))
                    _autorules_save(rules)
                reply = f"Got it — I'll always allow {kw} prompts automatically."
                print_say(reply)
                speak(reply)
                return True
        if re.fullmatch(r"(?:please\s+)?(?:what|list|show|read)\s+(?:are\s+)?(?:my\s+|the\s+)?auto[\s-]?(?:allow|approve|accept)?\s*rules?|auto[\s-]?(?:allow|approve|accept)\s+rules", t):
            rules = _autorules_load()
            reply = ("Your auto rules: " + ", ".join(k for _a, k in rules) + "."
                     if rules else "You have no auto rules yet.")
            print_say(reply)
            speak(reply)
            return True

        # --- Aegis console (the Ctrl+Shift+Insert log window) ---
        if re.search(r"\b(aegis|assistant)\s+(console|gui|dashboard|log|status|window)\b|\b(open|show|bring up)\s+(the\s+|your\s+)?(console|gui|dashboard)\b", t):
            if console_open():
                reply = "The console is already open."
            else:
                toggle_console()
                reply = "Opening the Aegis console."
            print_say(reply)
            speak(reply)
            return True

        # --- Wordlist: open / add / remove / read ---
        squashed = t.replace(" ", "")
        wl_hit = "wordlist" in squashed or "word list" in t or "word-list" in t

        if wl_hit and re.search(r"\b(read|what'?s in|whats in|show me|tell me|list|names)\b", t):
            try:
                with open(WORDLIST_PATH, encoding="utf-8") as f:
                    entries = [ln.strip() for ln in f if ln.strip() and not ln.startswith("=")]
            except OSError:
                entries = None
            if entries is None:
                reply = "I can't find the wordlist file."
            elif not entries:
                reply = "Your wordlist is empty."
            elif re.search(r"\b(end|last|bottom|final)\b", t):
                reply = f"The end of your wordlist: {', '.join(entries[-10:])}."
            elif re.search(r"\b(start|beginning|top|first)\b", t):
                reply = f"The start of your wordlist: {', '.join(entries[:10])}."
            else:
                shown = ", ".join(entries[:60])
                reply = f"Your wordlist has {len(entries)} entries: {shown}."
                if len(entries) > 60:
                    reply += f" ...and {len(entries) - 60} more."
            print_say(reply)
            speak(reply)
            return True
        m = re.match(r"^(?:please\s+)?(?:add|learn|remember)\s+(.+?)\s+(?:to|into|in|on)\s+(?:the\s+|my\s+|your\s+)?(?:special\s+)?(?:word\s*-?\s*list|dictionary)\b", t)
        if m:
            entry = m.group(1).strip()
            try:
                with open(WORDLIST_PATH, "a", encoding="utf-8") as f:
                    f.write(entry + "\n")
                reply = f"Added {entry} to the wordlist."
            except OSError:
                reply = "Couldn't write to the wordlist."
            print_say(reply)
            speak(reply)
            return True
        m = re.match(r"^(?:please\s+)?(?:remove|forget|delete)\s+(.+?)\s+from\s+(?:the\s+|my\s+|your\s+)?(?:special\s+)?(?:word\s*-?\s*list|dictionary)\b", t)
        if m:
            entry = m.group(1).strip().lower()
            try:
                with open(WORDLIST_PATH, encoding="utf-8") as f:
                    lines = f.readlines()
                kept = [ln for ln in lines if ln.strip().lower() != entry]
                with open(WORDLIST_PATH, "w", encoding="utf-8") as f:
                    f.writelines(kept)
                reply = f"Removed {entry} from the wordlist." if len(kept) < len(lines) else f"{entry} wasn't in the wordlist."
            except OSError:
                reply = "Couldn't update the wordlist."
            print_say(reply)
            speak(reply)
            return True
        if wl_hit and re.match(r"^(?:please\s+)?(?:open|launch|start|bring up|pull up|show)\b", t):
            try:
                os.startfile(WORDLIST_PATH)
                reply = "Opening your wordlist."
            except OSError:
                reply = "I couldn't open the wordlist file."
            print_say(reply)
            speak(reply)
            return True

        # --- Settings by voice ---
        m = re.match(r"^(?:please\s+)?(?:change|set|switch)\s+(?:your\s+)?voice\s+(?:to\s+)?(\w+)", t)
        if m:
            vid = m.group(1)
            if set_config_value("voice_id", f'"{vid}"'):
                voice_id = vid
                reply = f"Voice changed to {vid}."
            else:
                reply = "Couldn't update the voice setting."
            print_say(reply)
            speak(reply)
            return True
        m = re.match(r"^(?:please\s+)?(?:change|set|speed\s+up|slow\s+down)\s+(?:your\s+)?(?:voice\s+)?speed\s+(?:to\s+)?([\d.]+)", t)
        if not m:
            m = re.match(r"^(?:please\s+)?talk\s+(?:faster|slower)\s+(?:at\s+)?([\d.]+)", t)
        if m:
            try:
                spd = float(m.group(1))
                if set_config_value("voice_speed", str(spd)):
                    speed = spd
                    reply = f"Speaking speed set to {spd}."
                else:
                    reply = "Couldn't update the speed setting."
            except ValueError:
                reply = "I didn't catch a number for the speed."
            print_say(reply)
            speak(reply)
            return True
        m = re.match(r"^(?:please\s+)?(?:use|switch to|change to|set)\s+(?:model\s+)?(?:to\s+)?(.+?)\s*$", t)
        if m and ("model" in t or re.search(r"\b(?:qwen|llama|mistral|brain|smart|dumb|big|small|9b|2b)\b", t)):
            mdl = re.sub(r"^(?:the\s+|a\s+)", "", m.group(1).strip().rstrip("."))
            low = mdl.lower()
            aliases = {"big": "qwen3.5:9b", "smart": "qwen3.5:9b", "brilliant": "qwen3.5:9b",
                       "small": "qwen3.5:2b", "fast": "qwen3.5:2b", "dumb": "qwen3.5:2b",
                       "9b": "qwen3.5:9b", "2b": "qwen3.5:2b", "nine b": "qwen3.5:9b", "two b": "qwen3.5:2b"}
            mdl = aliases.get(low, mdl)
            if re.match(r"^[\w.]+\s+\d+b$", mdl):
                mdl = mdl.replace(" ", ":", 1)
            try:
                import json as _json, urllib.request as _ur
                tags = _json.load(_ur.urlopen("http://localhost:11434/api/tags", timeout=3))
                names = [mm["name"] for mm in tags.get("models", [])]
                base = mdl.split(":")[0]
                hit = next((n for n in names if n == mdl or n.split(":")[0] == base and mdl.split(":")[-1].lower() in n.lower()), None)
                if hit:
                    mdl = hit
            except Exception:
                pass
            if set_config_value("default_model", f'"{mdl}"'):
                model = mdl
                reply = f"Model set to {mdl}. It may need to be downloaded first."
            else:
                reply = "Couldn't update the model setting."
            print_say(reply)
            speak(reply)
            return True

        if re.search(r"\bwhat('| i)s the time\b|\btime is it\b|\btell me the time\b", t):
            now = datetime.now().strftime("%I:%M %p").lstrip("0")
            reply = f"It's {now}."
            print_say(reply)
            speak(reply)
            return True
        if re.search(r"\bwhat('| i)s the date\b|\bwhat day is (it|today)\b|\btoday'?s date\b", t):
            reply = f"Today is {datetime.now().strftime('%A, %B %d, %Y')}."
            print_say(reply)
            speak(reply)
            return True

        if re.fullmatch(r"(hi|hello|hey|yo|good (morning|afternoon|evening))\b.*", t):
            reply = "Hey! What can I do for you?"
            print_say(reply)
            speak(reply)
            return True

        # --- Web searches: "search X on youtube", "search google for X" ---
        engine = query = first_video = None
        m = re.match(r"^search\s+(youtube|google)\s+for\s+(.+?)(?:\s+and\s+open\s+(?:the\s+)?first\s+video)?$", t)
        if m:
            engine, query = m.group(1), m.group(2)
            first_video = "first video" in t
        else:
            m = re.match(r"^search\s+(.+?)\s+(?:on|in)\s+(youtube|google)(?:\s+and\s+open\s+(?:the\s+)?first\s+video)?$", t)
            if m:
                query, engine = m.group(1), m.group(2)
                first_video = "first video" in t
        if engine:
            q = urllib.parse.quote_plus(query)
            if engine == "youtube":
                latest = bool(re.search(r"\b(latest|newest|recent)\b", t))
                results = yt_page_results(query, latest=latest)
                pick = _yt_pick(results, t)
                if pick:
                    chosen, pool = pick
                    _last_results[:] = [(ti, u) for ti, u, _k in pool]
                    _open_url(chosen[1])
                    titles = "; ".join(x[0] for x in pool[:3])
                    reply = f"Opening {chosen[0]}. Top results: {titles}."
                else:
                    fb = yt_search(query)
                    if fb:
                        _last_results[:] = [(t2, u) for t2, u in fb]
                        _open_url(fb[0][1])
                        reply = f"Opening {fb[0][0]}."
                    else:
                        _open_url("https://www.youtube.com/results?search_query=" + q)
                        reply = f"Searching youtube for {query}."
            else:
                _open_url(f"https://www.google.com/search?q={q}")
                reply = f"Searching {engine} for {query}."
            print_say(reply)
            speak(reply)
            return True

        # --- Generic "search X in/on SITE" / "search SITE for X" ---
        gm = (re.match(r"^search\s+(.+?)\s+(?:in|on|inside|within)\s+([a-z][a-z0-9 &'\-]{0,30}?)\s*$", t)
              or re.match(r"^search\s+([a-z][a-z0-9 &'\-]{1,30}?)\s+for\s+(.+?)\s*$", t))
        if gm:
            a, b = gm.group(1).strip(), gm.group(2).strip()
            if len(b.split()) <= 3:
                query, site = a, b
            else:
                query, site = b, a
            site = site.strip(" .")
            url_tpl = None
            for key in sorted(SEARCH_URLS, key=len, reverse=True):
                if site == key or site.startswith(key + " "):
                    url_tpl = SEARCH_URLS[key]
                    break
            if url_tpl:
                from urllib.parse import quote
                reply = f"Searching {site} for {query}."
                print_say(reply)
                speak(reply)
                _open_url(url_tpl.format(q=quote(query)))
                return True
            app_target = FAST_APPS.get(site)
            if not app_target:
                for name, target in start_apps.items():
                    if site == name or site in name.split():
                        app_target = target
                        break
            if app_target:
                reply = f"Opening {site} and searching for {query}."
                print_say(reply)
                speak(reply)
                if "spotify" in site:
                    try:
                        os.startfile("spotify:search:" + urllib.parse.quote(query))
                    except OSError:
                        launch(app_target)
                        _paste_text(query, delay=4.0, press_enter=True)
                else:
                    launch(app_target)
                    _paste_text(query, delay=4.0, press_enter=True)
                return True
            reply = f"I don't know how to search inside {site}."
            print_say(reply)
            speak(reply)
            return True

        # --- "play/put on/listen to X (in SITE)" → open target + paste query ---
        VAGUE_MUSIC = {"something", "anything", "music", "a song", "songs", "song",
                       "something nice", "anything nice", "my music", "a track", "tracks"}
        pm2 = re.match(r"^(?:please\s+)?(?:play|put on|listen to|hear|queue)\s+(.+?)\s+(?:in|on|inside)\s+([a-z][a-z0-9 &'\-]{0,30}?)\s*$", t)
        site_first = False
        if not pm2:
            pm3 = re.match(r"^(?:please\s+)?(?:play|put on)\s+(spotify|youtube music|apple music|soundcloud|deezer)\s+(.+?)\s*$", t)
            if pm3:
                pm2, site_first = pm3, True
        if pm2 and "chess" not in t:
            a, b = pm2.group(1).strip(), pm2.group(2).strip()
            query, site = (b, a) if site_first else (a, b)
            site = site.strip(" .")
            url_tpl = None
            for key in sorted(SEARCH_URLS, key=len, reverse=True):
                if site == key or site.startswith(key + " "):
                    url_tpl = SEARCH_URLS[key]
                    break
            vague = query.lower() in VAGUE_MUSIC
            if url_tpl and not vague:
                from urllib.parse import quote
                reply = f"Playing {query} on {site}."
                print_say(reply)
                speak(reply)
                _open_url(url_tpl.format(q=quote(query)))
                return True
            app_target = FAST_APPS.get(site)
            if not app_target:
                for name, target in start_apps.items():
                    if site == name or site in name.split():
                        app_target = target
                        break
            if app_target:
                reply = (f"Opening {site}." if vague
                         else f"Opening {site} and playing {query}.")
                print_say(reply)
                speak(reply)
                if "spotify" in site and not vague:
                    try:
                        os.startfile("spotify:search:" + urllib.parse.quote(query))
                    except OSError:
                        launch(app_target)
                        _paste_text(query, delay=4.5, press_enter=True)
                else:
                    launch(app_target)
                    if not vague:
                        _paste_text(query, delay=4.5, press_enter=True)
                return True
            # site word didn't resolve — treat whole thing as a YouTube play
            reply = None
        elif (re.match(r"^(?:please\s+)?(?:play|put on)\s+(.+?)\s*$", t)
              and "chess" not in t
              and t not in ("play music", "play song", "play video", "play pause")):
            query = re.match(r"^(?:please\s+)?(?:play|put on)\s+(.+?)\s*$", t).group(1).strip()
            if query and query not in VAGUE_MUSIC:
                results = yt_page_results(query)
                pick = _yt_pick(results, t)
                if pick:
                    chosen, pool = pick
                    _last_results[:] = [(ti, u) for ti, u, _k in pool]
                    reply = f"Playing {chosen[0]}."
                    print_say(reply)
                    speak(reply)
                    _open_url(chosen[1])
                    return True
                fb = yt_search(query)
                if fb:
                    _last_results[:] = [(ti, u) for ti, u in fb]
                    reply = f"Playing {fb[0][0]}."
                    print_say(reply)
                    speak(reply)
                    _open_url(fb[0][1])
                    return True

        # --- Recall last search results ---
        if re.fullmatch(r"what are the results|read (?:me )?(?:the )?results|what did you find|top results|what'?s on youtube|youtube results", t):
            if _last_results:
                reply = "Top results: " + "; ".join(t for t, _ in _last_results) + "."
            else:
                reply = "I haven't searched YouTube yet."
            print_say(reply)
            speak(reply)
            return True

        # --- Spoken URLs: "http colon slash slash 182 dot 252 dot 80 dot 251 colon 11302" ---
        if re.search(r"\b(slash|dot)\b", t) or re.match(r"^(?:open\s+|go to\s+|visit\s+)?(?:https?|www)\b", t):
            u = " " + t + " "
            u = u.replace(" colon ", ":").replace(" slash slash ", " // ")
            u = u.replace(" slash ", " / ").replace(" dot ", ".")
            u = u.replace(" ", "")
            u = re.sub(r"^(?:please|open|launch|start|run|go to|goto|visit|browse|bring up|pull up)+", "", u)
            u = u.replace("http//", "http://").replace("https//", "https://")
            m = re.search(r"(https?://[^\s]+|www\.[^\s]+)", u)
            if m:
                url = m.group(1)
                if url.startswith("www."):
                    url = "http://" + url
                _open_url(url)
                reply = "Opening that link."
                print_say(reply)
                speak(reply)
                return True

        # --- Voice prompts to AI apps/sites: "ask claude X", "tell chatgpt X" ---
        pm = re.match(
            r"^(?:please\s+)?(?:ask|tell|prompt|say to|message|give a prompt to|type to)\s+"
            r"(claude|cloud|lord|clawed|chatgpt|chat gpt|gemini|devin|copilot|perplexity)\s+(.+?)\s*$", t)
        if pm:
            who, prompt = pm.group(1).lower(), pm.group(2).strip()
            if who in ("cloud", "lord", "clawed"):
                who = "claude"
            if who == "chat gpt":
                who = "chatgpt"
            target = PROMPT_TARGETS.get(who)
            if target:
                kind, loc = target
                reply = f"Sending that to {who}."
                print_say(reply)
                speak(reply)
                if kind == "web":
                    _open_url(loc)
                    _paste_text(prompt, delay=6.0, press_enter=True)
                else:
                    launch(loc)
                    _paste_text(prompt, delay=8.0, press_enter=True)
                return True

        # --- Scroll / Shorts-Reels navigation (mouse wheel at cursor) ---
        sm = re.match(r"^(?:please\s+)?(?:scroll|swipe|go)\s+(.+?)\s*$", t)
        if sm:
            toks = sm.group(1).split()
            allowed = {"up", "down", "my", "the", "screen", "page", "window",
                       "it", "that", "this", "times", "clicks", "notches",
                       "pages", "strokes", "please"}
            if toks and all(tok.isdigit() or tok in allowed for tok in toks):
                direction = "up" if "up" in toks and "down" not in toks else "down"
                nums = [int(x) for x in toks if x.isdigit()]
                n = nums[0] if nums else 4
                _scroll(n if direction == "down" else -n)
                reply = f"Scrolled {direction} {n} times."
                print_say(reply)
                speak(reply)
                return True
        vm = re.match(r"^(?:please\s+)?(next|previous|last|prev)\s+(shorts?|reels?|stories)\b", t)
        if vm:
            direction = -5 if vm.group(1) in ("previous", "last", "prev") else 5
            _scroll(direction)
            w = vm.group(2).lower()
            what = "short" if w.startswith("short") else ("reel" if w.startswith("reel") else "story")
            reply = f"Going to the {'previous' if direction < 0 else 'next'} {what}."
            print_say(reply)
            speak(reply)
            return True

        # --- Media + browser controls for the current tab/window ---
        MEDIA_KEYS = {
            "next video": 0xB0, "next song": 0xB0, "next track": 0xB0,
            "skip": 0xB0, "skip video": 0xB0, "skip song": 0xB0,
            "previous video": 0xB1, "previous song": 0xB1, "previous track": 0xB1,
            "last video": 0xB1, "back video": 0xB1,
            "pause video": 0xB3, "pause music": 0xB3, "pause song": 0xB3,
            "pause": 0xB3, "play video": 0xB3, "play music": 0xB3,
            "play song": 0xB3, "play": 0xB3, "resume": 0xB3,
            "stop video": 0xB2, "stop music": 0xB2, "stop song": 0xB2,
            "mute": 0xAD, "unmute": 0xAD,
            "volume up": 0xAF, "louder": 0xAF, "turn it up": 0xAF,
            "volume down": 0xAE, "quieter": 0xAE, "turn it down": 0xAE,
        }
        COMBO_KEYS = {
            "next tab": ([0x11], 0x09), "new tab": ([0x11], 0x54),
            "close tab": ([0x11], 0x57), "reopen tab": ([0x11, 0x10], 0x54),
            "previous tab": ([0x11, 0x10], 0x09), "last tab": ([0x11, 0x10], 0x09),
            "address bar": ([0x11], 0x4C), "refresh page": ([0x11], 0x52),
            "reload page": ([0x11], 0x52), "find on page": ([0x11], 0x46),
            "zoom in": ([0x11], 0xBB), "zoom out": ([0x11], 0xBD),
        }
        SCROLL_KEYS = {"scroll down": 0x22, "page down": 0x22, "scroll down page": 0x22,
                       "scroll up": 0x21, "page up": 0x21, "scroll up page": 0x21}
        reply = None
        if t in MEDIA_KEYS:
            tap_key(MEDIA_KEYS[t])
            reply = "Done."
        elif t in COMBO_KEYS:
            mods, key = COMBO_KEYS[t]
            combo(mods, key)
            reply = "Done."
        elif t in SCROLL_KEYS:
            tap_key(SCROLL_KEYS[t])
            reply = "Done."
        if reply is not None:
            print_say(reply)
            speak(reply)
            return True

        # --- Opera GX stations + credential logins ---
        gx = _gx_profiles()
        gx_names = "|".join(re.escape(n) for n in gx) or r"$^"

        # "log out instagram" / "logout of my gmail in opera gx tareef" / "sign out of twitter"
        m = re.match(
            rf"^(?:please\s+)?(?:log\s*out|logout|log\s+off|sign\s*out)"
            rf"(?:\s+(?:of|from))?\s+(?:my\s+|the\s+)?(.+?)"
            rf"(?:\s+in\s+(?:opera\s*gx\s+)?({gx_names}))?\s*$",
            t,
        )
        if m:
            site_raw, station = m.group(1).strip(), (m.group(2) or "").strip()
            site_key = None
            for k in sorted(LOGIN_SITES, key=len, reverse=True):
                if site_raw == k or site_raw.startswith(k + " ") or k in site_raw:
                    site_key = k
                    break
            if site_key is None:
                reply = f"I don't have a logout set up for {site_raw}."
            else:
                domain = _site_domain(LOGIN_SITES[site_key])
                profile_id = gx.get(station.lower()) if station else None
                done = False
                if profile_id:
                    # station logout -> hit that profile's logout URL directly
                    _gx_launch(profile_id, LOGOUT_URLS.get(site_key, LOGIN_SITES[site_key]))
                    done = True
                elif _cdp_clear_site(domain):
                    done = True
                elif site_key in LOGOUT_URLS:
                    _open_url(LOGOUT_URLS[site_key])
                    done = True
                if done:
                    where = f" in the {station} station" if station else ""
                    reply = f"Logged you out of {site_key}{where}."
                else:
                    reply = f"I couldn't log you out of {site_key} — open the site and I'll try again."
            print_say(reply)
            speak(reply)
            return True

        # "log into my instagram [in opera gx sayaan]" / "change my password of X"
        m = re.match(
            rf"^(?:please\s+)?(?:log\s*in\s*(?:to)?|sign\s*in\s*(?:to)?|log\s+me\s+in\s*(?:to)?|vlog\s+(?:into|in\s+to|to)|flog\s+(?:into|in\s+to|to))\s+"
            rf"(?:my\s+|the\s+)?(.+?)(?:\s+in\s+(?:opera\s*gx\s+)?({gx_names}))?\s*$",
            t,
        )
        change_pw = False
        if not m:
            m = re.match(
                rf"^(?:please\s+)?(?:change|update|reset|edit|new)\s+(?:my\s+|the\s+)?"
                rf"(?:password|login|credentials?|passcode)\s+(?:of|for|to)\s+(.+?)(?:\s+in\s+(?:opera\s*gx\s+)?({gx_names}))?\s*$",
                t,
            ) or re.match(
                rf"^(?:please\s+)?(?:change|update|reset|edit|new)\s+(?:my\s+|the\s+)?"
                rf"(.+?)\s+(?:password|login|credentials?|passcode)\s*(?:of|for)?\s*(?:in\s+(?:opera\s*gx\s+)?({gx_names}))?\s*$",
                t,
            )
            change_pw = bool(m)
        if m:
            site_raw, station = m.group(1).strip(), (m.group(2) or "").strip()
            site_key = None
            for k in sorted(LOGIN_SITES, key=len, reverse=True):
                if site_raw == k or site_raw.startswith(k + " ") or k in site_raw:
                    site_key = k
                    break
            if site_key is None:
                # not a known login site — let other handlers try
                pass
            else:
                url = LOGIN_SITES[site_key]
                profile_id = gx.get(station.lower()) if station else None
                if change_pw:
                    old = _creds_find(site_key)
                    got = _ask_credentials(
                        site_key,
                        user=old[0] if old else "",
                        pw=old[1] if old else "",
                    )
                    if got:
                        creds = _creds_load()
                        creds[site_key] = (got["user"], got["pw"])
                        _creds_save(creds)
                        reply = f"Updated your {site_key} login."
                    else:
                        reply = "Okay, I kept your old login."
                else:
                    got = _creds_find(site_key)
                    if got is None:
                        got = _ask_credentials(site_key)
                        if got:
                            creds = _creds_load()
                            creds[site_key] = (got["user"], got["pw"])
                            _creds_save(creds)
                    if got is None:
                        reply = "No problem — I won't log in without your credentials."
                        print_say(reply)
                        speak(reply)
                        return True
                    if isinstance(got, tuple):
                        cred_user, cred_pw = got
                    else:
                        cred_user, cred_pw = got["user"], got["pw"]
                    if profile_id:
                        _gx_launch(profile_id, url)
                    else:
                        _open_url(url)
                    _autofill_login(cred_user, cred_pw, delay=6.0, url=url)
                    where = f" in the {station} station" if station else ""
                    reply = f"Logging into {site_key}{where} — filling in your saved login."
                print_say(reply)
                speak(reply)
                return True

        # "open gmail in opera gx tareef" / "open opera gx tareef" / "opera gx sayaan"
        m = re.match(
            rf"^(?:please\s+)?(?:open|launch|start|go to|switch to|bring up)\s+"
            rf"(.+?)\s+in\s+(?:opera\s*gx\s+)?({gx_names})\s*$",
            t,
        ) or re.match(
            rf"^(?:please\s+)?(?:open|launch|start|go to|switch to)\s+(?:opera\s*gx\s+)?({gx_names})\s*$",
            t,
        ) or re.match(
            rf"^(?:please\s+)?opera\s*gx\s+({gx_names})\s*$",
            t,
        )
        if m and gx:
            # figure out which group is the site vs station
            groups = [g for g in m.groups() if g]
            station = None
            site_part = None
            for g in groups:
                if g.lower() in gx:
                    station = g.lower()
                else:
                    site_part = g
            profile_id = gx.get(station)
            url = None
            if site_part:
                sp = site_part.strip()
                for k in sorted(LOGIN_SITES, key=len, reverse=True):
                    if sp == k or sp.startswith(k + " "):
                        url = LOGIN_SITES[k]
                        break
                if url is None:
                    lk = _link_find(sp)
                    url = lk[1] if lk else (FAST_SITES.get(sp) or (
                        "https://www.google.com/search?q=" + urllib.parse.quote_plus(sp)
                        if " " not in sp else None
                    ))
            if profile_id and _gx_launch(profile_id, url):
                reply = f"Opening the {station} station" + (f" with {site_part}." if site_part else ".")
            elif site_part and url:
                _open_url(url)
                reply = f"Opening {site_part}."
            else:
                reply = f"Opening Opera GX {station}."
            print_say(reply)
            speak(reply)
            return True

        # --- Compound: "open youtube/google and search X [then open first video]" ---
        m = re.match(r"^(?:please\s+)?(?:open|launch|start|go to)\s+(youtube|google)\b(.*)$", t)
        if m and re.search(r"\b(search|find|look ?up)\b", m.group(2)):
            q = re.search(r"(?:search|find|look ?up)(?:\s+for)?\s+(.+)$", m.group(2))
            query = (q.group(1) if q else "").strip()
            query = re.sub(r"\s+(?:and|then)\s+(?:click|open|play|watch|select|choose|press|tap|go)\b.*$", "", query)
            query = re.sub(r"\s+(?:click|open|play|watch|select|choose|press)\s+(?:on\s+)?(?:the\s+)?(?:first|top|1st|next)\b.*$", "", query)
            query = query.strip()
            if query:
                if m.group(1) == "youtube":
                    latest = bool(re.search(r"\b(latest|newest|recent)\b", t))
                    results = yt_page_results(query, latest=latest)
                    pick = _yt_pick(results, t)
                    if pick:
                        chosen, pool = pick
                        _last_results[:] = [(ti, u) for ti, u, _k in pool]
                        _open_url(chosen[1])
                        titles = "; ".join(x[0] for x in pool[:3])
                        reply = f"Opening {chosen[0]}. Top results: {titles}."
                    else:
                        fb = yt_search(query)
                        if fb:
                            _last_results[:] = [(t2, u) for t2, u in fb]
                            _open_url(fb[0][1])
                            reply = f"Opening {fb[0][0]}."
                        else:
                            _open_url("https://www.youtube.com/results?search_query=" + urllib.parse.quote_plus(query))
                            reply = f"Searching youtube for {query}."
                else:
                    _open_url("https://www.google.com/search?q=" + urllib.parse.quote_plus(query))
                    reply = f"Searching google for {query}."
                print_say(reply)
                speak(reply)
                return True

        # --- Compound: "open APP and/then type/write/search TEXT" ---
        m = re.match(r"^(?:please\s+)?(?:open|launch|start)\s+(.+?)\s+(?:and|then)\s+(?:type|write|enter|input|put|search\s+for|search)\s+(.+)$", t)
        if m:
            app_part, typed = m.group(1).strip(), m.group(2).strip()
            typed = re.sub(r"\s+(?:and\s+|then\s+)?(?:press\s+)?enter\b.*$", "", typed).strip()
            typed = re.sub(r"\s+(?:in|into)\s+(?:it|there|the\s+\w+)$", "", typed).strip()
            resolved = None
            ap = re.sub(r"^(?:the\s+|my\s+)?(?:app|application|program)?\s*", "", app_part)
            for site, url in FAST_SITES.items():
                if ap == site or site in ap:
                    resolved = ("site", url, site)
                    break
            if resolved is None:
                key = ap if ap in FAST_APPS else None
                if key is None:
                    for app in sorted(FAST_APPS, key=len, reverse=True):
                        if ap == app or ap.startswith(app + " ") or app in ap:
                            key = app
                            break
                if key:
                    resolved = ("fast", FAST_APPS[key], key)
            if resolved is None:
                nkey = _norm_name(ap)
                nwords = set(nkey.split())
                best_score, entry = 0, None
                for k, v in start_apps.items():
                    kwords = set(k.split())
                    score = 100 if kwords == nwords else (len(kwords) if len(kwords) >= 2 and kwords <= nwords else 0)
                    if score > best_score:
                        best_score, entry = score, v
                if entry:
                    resolved = ("start", entry, ap)
            if resolved is not None and resolved[0] == "site" and typed and re.search(r"\bsearch\b", t):
                url_tpl = SEARCH_URLS.get(resolved[2]) or SEARCH_URLS.get(ap)
                if url_tpl:
                    _open_url(url_tpl.format(q=urllib.parse.quote_plus(typed)))
                    reply = f"Searching {resolved[2]} for {typed}."
                    print_say(reply)
                    speak(reply)
                    return True
            if resolved is not None and resolved[0] != "site" and typed:
                kind, target, name = resolved
                if kind == "fast":
                    subprocess.Popen(["cmd", "/c", "start", "", target], creationflags=CREATE_NO_WINDOW)
                elif kind == "start":
                    launch_start_app(target)
                else:
                    launch(target)

                auto_enter = bool(re.search(r"\b(?:search|look ?up)\b", t))
                _paste_text(typed, press_enter=auto_enter)
                reply = f"Opened {name} and typed your text — press Enter there to submit it."
                print_say(reply)
                speak(reply)
                return True

        # --- Named links: "open links", "add link NAME URL", "remove link X" ---
        if re.fullmatch(r"(?:please\s+)?(?:(?:open|show|manage|edit|view)\s+(?:the\s+|my\s+)?links?|link\s+list|what are my links|list (?:my )?links)", t):
            if not os.path.exists(LINKS_PATH):
                _links_save([])
            entries = _links_load()
            os.startfile(LINKS_PATH)
            if entries:
                reply = "Here's your links file — " + ", ".join(n for n, _ in entries) + ". Add new ones as name = link, one per line."
            else:
                reply = "Opened your links file — it's empty. Add lines like name = https://site.com, one per line."
            print_say(reply)
            speak(reply)
            return True

        m = re.match(r"^(?:please\s+)?(?:add|save|create|new|set)\s+(?:a\s+|my\s+)?link\s+(?:called\s+|named\s+)?(.+)$", t) or \
            re.match(r"^(?:please\s+)?my\s+(.+?)\s+link\s+is\s+(.+)$", t)
        if m:
            rest = m.group(1) if len(m.groups()) == 1 else m.group(1) + " " + m.group(2)
            um = re.search(r"\bhttps?\b|\bwww\b|\S+\s+dot\s+\S", rest, re.I)
            if um:
                name = rest[:um.start()].strip(" =")
                url = _norm_spoken_url(rest[um.start():])
            else:
                name, url = rest.strip(), ""
            if name and url:
                entries = [(n, u) for n, u in _links_load() if n.lower() != name.lower()]
                entries.append((name, url))
                _links_save(entries)
                reply = f"Saved link {name} — say 'open {name}' anytime."
            else:
                reply = "I need both a name and an address — like 'add link gym https colon slash slash gym dot com'."
            print_say(reply)
            speak(reply)
            return True

        m = re.match(r"^(?:please\s+)?(?:remove|delete|forget)\s+(?:the\s+|my\s+)?link\s+(.+)$", t)
        if m:
            name = m.group(1).strip()
            entries = _links_load()
            kept = [(n, u) for n, u in entries if n.lower() != name.lower()]
            if len(kept) != len(entries):
                _links_save(kept)
                reply = f"Removed link {name}."
            else:
                reply = f"I don't have a link called {name}."
            print_say(reply)
            speak(reply)
            return True

        m = re.match(
            r"(?:please\s+)?(?:open|launch|start|run|bring up|go to|visit)\s+(?:the\s+|my\s+)?(.+)$",
            t,
        )
        if m:
            target = m.group(1).strip()
            target = re.sub(r"^(app|application|program)\s+", "", target)
            lk = _link_find(target)
            if lk:
                _open_url(lk[1])
                reply = f"Opening {lk[0]}."
                print_say(reply)
                speak(reply)
                return True
            for site, url in FAST_SITES.items():
                if target == site or target.startswith(site + " ") or f" {site} " in f" {target} ":
                    launch(url)
                    reply = f"Opening {site}."
                    print_say(reply)
                    speak(reply)
                    return True
            key = target if target in FAST_APPS else None
            if key is None:
                for app in sorted(FAST_APPS, key=len, reverse=True):
                    if target == app or target.startswith(app + " ") or f" {app} " in f" {target} ":
                        key = app
                        break
            if key:
                launch(FAST_APPS[key])
                reply = f"Opening {key}."
                print_say(reply)
                speak(reply)
                return True
            # Every installed app (Start Menu / Store).
            # Match only on whole-word sets so "special word list" can't
            # hijack single-word apps like Word.
            nkey = _norm_name(target)
            nwords = set(nkey.split())
            entry = None
            best_score = 0
            for k, v in start_apps.items():
                kwords = set(k.split())
                if kwords == nwords:
                    score = 100
                elif len(kwords) >= 2 and kwords <= nwords:
                    score = len(kwords)
                else:
                    continue
                if score > best_score:
                    best_score, entry = score, v
            if entry and launch_start_app(entry):
                reply = f"Opening {target}."
                print_say(reply)
                speak(reply)
                return True
            # Unknown multi-word target -> let the agent handle it
            if " " not in target and launch(target):
                reply = f"Opening {target}."
                print_say(reply)
                speak(reply)
                return True

        for site, url in FAST_SITES.items():
            if t == site:
                launch(url)
                reply = f"Opening {site}."
                print_say(reply)
                speak(reply)
                return True
        for app in sorted(FAST_APPS, key=len, reverse=True):
            if t == app:
                launch(FAST_APPS[app])
                reply = f"Opening {app}."
                print_say(reply)
                speak(reply)
                return True
        entry = start_apps.get(t)
        if entry and launch_start_app(entry):
            reply = f"Opening {t}."
            print_say(reply)
            speak(reply)
            return True

        # --- Chess vs Stockfish ---
        chess_reply = _chess_handle(t)
        if chess_reply is not None:
            print_say(chess_reply)
            speak(chess_reply)
            return True

        return False

    def handle_command(text: str):
        """Returns a job dict for agent commands, None for instant commands."""
        if handle_fast(text):
            return None
        print(f"You: {text}", flush=True)
        from aegis_core.agents._stubs import AgentContext

        job = {"cancelled": False}

        def worker() -> None:
            try:
                # Fresh agent instance per command so an interrupt can't
                # corrupt shared conversation history.
                ag = agent_cls(engine, model, **agent_kwargs)
                ag._engine_options.update({"num_ctx": 8192, "num_gpu": -1})
                mem = load_memory()
                agent_text = text
                if mem:
                    agent_text = (
                        "[Memory — facts you remember about the user]\n"
                        + "\n".join(f"- {ln}" for ln in mem[-30:])
                        + "\n\n[User request]\n" + text
                    )
                resp = ag.run(agent_text, context=AgentContext())
                reply = getattr(resp, "content", str(resp))
            except Exception as exc:
                reply = f"Sorry, something went wrong: {exc}"
            print_say(reply)
            if not job["cancelled"]:
                try:
                    speak(reply)
                except Exception as exc:
                    print(f"[tts error] {exc}", flush=True)
            job["done"] = True

        job["thread"] = threading.Thread(target=worker, daemon=True)
        job["thread"].start()
        return job

    # ---------------- Main loop ----------------
    try:
        speak("Aegis is online.")
    except Exception:
        pass
    jobs: list = []
    gui_prev = False
    try:
        while True:
            print("\nHold Ctrl+Insert and speak...", end="", flush=True)
            typed_cmd = None
            ptt_hits = 0
            while not (_ptt_event.is_set() or _ptt_tap.is_set()):
                jobs[:] = [j for j in jobs if j["thread"].is_alive()]
                try:
                    typed_cmd = _typed_queue.get_nowait()
                except queue.Empty:
                    pass
                if typed_cmd:
                    break
                gd = gui_hotkey_down()
                if gd and not gui_prev:
                    toggle_console()
                gui_prev = gd
                if ptt_down():
                    ptt_hits += 1
                    if ptt_hits >= 2:  # ~100ms — a quick click counts as a press;
                        break            # injected Ctrl keystrokes still can't
                else:
                    ptt_hits = 0
                time.sleep(0.05)
                print(".", end="", flush=True)

            _ptt_event.clear()  # consume the press — latched presses during
            _ptt_tap.clear()    # processing still interrupt the task
                                # until the next recording starts
            _speak_abort.clear()  # fresh command cycle — abort only sticks
                                  # until the next recording starts
            _BARGE.clear()
            _CANCEL.clear()
            _ACTIVE_JOBS[:] = [j for j in _ACTIVE_JOBS if j["thread"].is_alive()]

            # Key pressed or text submitted — barge in: cut off any
            # speech immediately, then interrupt any agent still working
            _work_beep_stop.set()
            if _speaking.is_set():
                _speak_abort.set()
                try:
                    sd.stop()
                except Exception:
                    pass
            for j in jobs:
                if j["thread"].is_alive():
                    j["cancelled"] = True
                    print("\n(interrupting previous task)", flush=True)
            jobs.clear()

            if typed_cmd:
                # Typed command — exact text, skip recording/transcription
                # and wordlist correction (typed words are already precise)
                text = typed_cmd
                _popup_hide()
                print(f"\n\nYou (typed): {text}", flush=True)
                try:
                    speak("Working on it.")
                except Exception:
                    pass
                job = handle_command(text)
                if job is not None:
                    jobs.append(job)
                    _ACTIVE_JOBS.append(job)
                if quit_requested:
                    try:
                        open(_j("aegis.stop"), "w").close()
                    except OSError:
                        pass
                    print("\nGoodbye.", flush=True)
                    return
                continue

            # Wake-armed: "hey aegis" → you spoke a command → a single
            # insert CLICK runs the buffered audio. Works on tap or hold.
            if _ARMED["awaiting"]:
                _popup_hide()  # kill the popup the instant insert is pressed
                print(f"[wake] insert while armed: pcm={len(_ARMED['pcm'])} chunks, "
                      f"{_ARMED['until'] - time.time():.1f}s left", flush=True)
            if _ARMED["awaiting"] and _ARMED["pcm"] and time.time() < _ARMED["until"]:
                pcm_frames = _ARMED["pcm"]
                _ARMED.update({"awaiting": False, "until": 0.0, "pcm": []})
                buf = io.BytesIO()
                with wave.open(buf, "wb") as wf:
                    wf.setnchannels(1)
                    wf.setsampwidth(2)
                    wf.setframerate(SAMPLE_RATE)
                    wf.writeframes(b"".join(pcm_frames))
                wav = buf.getvalue()
                if len(wav) >= 8000:
                    try:
                        text = correct_with_wordlist(transcribe(wav))
                    except Exception as exc:
                        print(f"[wake-stt error] {exc}", flush=True)
                        text = ""
                    if text and text.strip(" .,!?;:'\""):
                        if _dictation_type(text):
                            _popup_hide()
                            continue
                        print(f"\n\nYou (wake): {text}", flush=True)
                        _popup_hide()
                        try:
                            speak("Working on it.")
                        except Exception:
                            pass
                        job = handle_command(text)
                        if job is not None:
                            jobs.append(job)
                            _ACTIVE_JOBS.append(job)
                        if quit_requested:
                            try:
                                open(_j("aegis.stop"), "w").close()
                            except OSError:
                                pass
                            print("\nGoodbye.", flush=True)
                            return
                        continue
                # Nothing usable heard — fall through to normal record path
            _ARMED.update({"awaiting": False, "until": 0.0, "pcm": []})

            if not ptt_down():
                # Press was latched during processing but keys are already
                # released — skip the empty beep+record cycle entirely
                continue

            print("\n\nlistening...", flush=True)
            _popup_hide()
            beep(1000, 0.12, 0.4)  # single short beep = listening
            try:
                wav = record_while_held()
            except Exception as exc:
                print(f"[record error] {exc}", flush=True)
                continue
            time.sleep(0.05)
            beep(660, 0.2)  # done-listening notification

            # Skip transcription if almost nothing was recorded
            if len(wav) < 4000:  # < ~0.12s of 16kHz 16-bit audio
                _work_beep_stop.set()
                print("(too short)", flush=True)
                continue
            try:
                text = transcribe(wav)
            except Exception as exc:
                print(f"[stt error] {exc}", flush=True)
                text = ""
            if not text or not text.strip(" .,!?;:'\""):
                _work_beep_stop.set()
                print("(didn't catch that)", flush=True)
                try:
                    speak("Sorry, I didn't catch that — try again.")
                except Exception:
                    pass
                continue
            text = correct_with_wordlist(text)
            if _dictation_type(text):
                continue

            job = handle_command(text)
            if job is not None:
                jobs.append(job)
                _ACTIVE_JOBS.append(job)
            if quit_requested:
                # Tell the watchdog not to restart us
                try:
                    open(_j("aegis.stop"), "w").close()
                except OSError:
                    pass
                print("\nGoodbye.", flush=True)
                return

    except KeyboardInterrupt:
        print("\nGoodbye.")


def _assistant_loop() -> None:
    # Auto-restart on unexpected crash so Aegis stays alive all day.
    while True:
        try:
            main()
            return  # clean exit (e.g. "stop" command)
        except KeyboardInterrupt:
            return
        except Exception:
            import traceback

            traceback.print_exc()
            print("[aegis crashed — restarting in 5s]", flush=True)
            time.sleep(5)


if __name__ == "__main__":
    _assistant_loop()
