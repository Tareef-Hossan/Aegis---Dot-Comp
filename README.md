# Aegis

A fully-local, push-to-talk voice assistant for Windows. No cloud — speech-to-text
(faster-whisper), text-to-speech (Kokoro), and the agent brain (local Ollama model)
all run on your PC.

## Features

- **Push-to-talk**: hold `Ctrl+Insert`, speak, release — works even while Aegis
  is speaking or thinking (dedicated hotkey thread, interruptible)
- **Voice commands**: open apps/sites, YouTube search + pick videos/channels,
  Google search, screen reading (window title aware), OCR fallback
- **Chess**: play Stockfish 19 by voice — `play chess`, `e2 e4`, `knight f3`,
  `chess hint`, `undo`, `resign`
- **Contacts + WhatsApp**: `add contact mother +971...`, `call mother`,
  `text mother that I'll be late` (auto-types and sends)
- **Saved logins**: `log into my instagram [in opera gx tareef]` — credential
  vault + auto-fill via browser automation; `change my instagram password`;
  `log out instagram`
- **Opera GX side profiles**: `open opera gx tareef` / `open gmail in sayaan`
- **System**: volume control, Bluetooth device matching, media keys, window
  management, timers, memory (`remember that ...`), wordlist-corrected STT

## Requirements

- Windows 10/11
- Python 3.13+
- [Ollama](https://ollama.com) running with a model (default `qwen3.5:2b`)
- A microphone

## Setup

```bat
setup.bat
```

Or manually:

```bat
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
```

## Run

```bat
:: recommended — watchdog restarts Aegis if it crashes
.venv\Scripts\pythonw.exe aegis-daemon.py

:: or visible console (easier debugging)
.venv\Scripts\python.exe aegis.py
```

Hold **Ctrl+Insert** and speak. `show-log.cmd` tails the log.

## Layout

| Path | Purpose |
|---|---|
| `aegis.py` | the assistant (STT, commands, TTS, agent) |
| `aegis-daemon.py` | watchdog — auto-restarts aegis.py |
| `aegis_core/` | agent engine package |
| `config.toml` | model, voice, agent settings |
| `special-wordlist.txt` | STT biasing words (`alias = canonical` supported) |
| `aegis-contacts.txt` | `name = number` for calls/WhatsApp |
| `aegis-credentials.txt` | saved logins (**gitignored — local only**) |
| `pc-atlas.md` | installed-app path atlas used by the agent |
| `stockfish/` | chess engine binary |

## Notes

- `aegis-credentials.txt` is **not** committed — it is created locally the
  first time you save a login via the voice popup.
- Models (Whisper, Kokoro voices, VAD) download automatically on first run.
