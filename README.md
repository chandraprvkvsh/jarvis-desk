# Jarvis Desk

**A computer-use agent for macOS and Ubuntu that you control by voice, keyboard or push-to-talk, with safety gates on every click.**

Jarvis Desk turns spoken, typed and push-to-talk commands into typed tool calls: open apps and sites, manage windows and terminals, dictate text, switch desktops and click permitted screen controls. Common commands go through a fast deterministic router; free-form requests go to a planner model that you choose and configure yourself. The planner only ever gets validated tools, never raw shell or AppleScript.

The project is distributed as `jarvis-desk`. The Python module and the command-line program are both called `jarvis`, and the default wake word is "jarvis".

> **Warning: this software clicks and types on a real desktop.** Try it first in a virtual machine or a throwaway desktop session with nothing important open. Use a planner model you trust, keep the confirmation gates on, and never point it at a session that holds passwords, banking or other sensitive accounts.

Jarvis Desk is experimental. Desktop control depends on operating-system permissions, the accessibility information each app exposes, and system APIs that may change. See [Status and limits](#status-and-limits) for what has and has not been verified, platform by platform.

## Contents

- [Why Jarvis Desk](#why-jarvis-desk)
- [Features](#features)
- [Platform support](#platform-support)
- [Requirements](#requirements)
- [Install on macOS](#install-on-macos)
- [Install on Ubuntu](#install-on-ubuntu)
- [Quick start](#quick-start)
- [How a command flows](#how-a-command-flows)
- [Configuration](#configuration)
- [Commands and voice](#commands-and-voice)
- [Linux voice](#linux-voice)
- [Permissions and safety](#permissions-and-safety)
- [Privacy and stored state](#privacy-and-stored-state)
- [Status and limits](#status-and-limits)
- [Development and verification](#development-and-verification)
- [Testing](#testing)
- [Contributing](#contributing)
- [License](#license)

## Why Jarvis Desk

- **Bring your own model, explicitly.** There is no default provider, model, key or remote endpoint. Point Jarvis at a local OpenAI-compatible server, Ollama's compatibility API, a hosted API or your own HTTPS gateway. Nothing is chosen or inferred for you.
- **Safety gates by default.** Screen clicks are opt-in per app (trust prompts), risky or ambiguous controls need a spoken confirmation code, and secure input or unknown focus fails closed. See [Safety model](#permissions-and-safety).
- **No approval-bypass flags.** The optional `dev` command pack launches ordinary Claude Code/Codex commands and never supplies approval or sandbox bypass flags.
- **No telemetry added by Jarvis.** Dependencies, model downloads, your provider and the websites you open have their own network behavior; see [Privacy](#privacy-and-stored-state).
- **Dry-run mode.** Preview what a command would do without executing it; combine with `--offline` for a router-only preview that makes no planner request.
- **Pinned speech models.** The bundled speech models are downloaded at pinned upstream revisions, restricted to an allowlist of files; the Linux faster-whisper weights are also hash-checked.
- **Open speech engines on Linux.** faster-whisper (MIT) and VOSK (Apache-2.0), chosen explicitly by you.
- **Extensively tested.** A large unit suite with fake desktop runners, plus linting, privacy and secret scans and a mutation-pattern check, and a Linux end-to-end suite against a real (virtual) X server.

## Features

- Wake-word hands-free mode (`--listen`), push-to-talk (`--ptt`), audio files (`--wav`) and typed commands.
- Deterministic command router for common actions; planner model for everything else.
- Open apps, websites and folders; list, focus, move and close windows; switch desktops; dictation with an explicit start/stop lifecycle.
- Screen control through the platform accessibility tree (macOS Accessibility, Linux AT-SPI), with app trust, click policy, confirmation codes and expiring screen references. Optional `--vision` sends a screenshot to your configured model.
- Local speech recognition: Parakeet TDT v2 via MLX on Apple Silicon; faster-whisper or VOSK on Linux.
- User-defined commands (key chords, shell text, project folders, URLs) and optional starter packs.
- Optional primary plus fallback model, with a visible note when the fallback answered.
- Activity history that records names and outcomes, not command text (`jarvis history`).
- Optional Claude Code/Codex notification hooks (`jarvis hooks`), previewed before any write.
- `jarvis doctor` capability and endpoint check; on Linux it prints a per-feature report with an install hint for anything missing.

## Platform support

Values: **tested (virtual X11)** (exercised end to end in Docker on a virtual X server with a window manager and a real AT-SPI bus; not a physical desktop), **tested (real session)** (run on a real desktop session of that kind, only for what is named), **fake-tested** (implemented and covered by the unit suite with fake backends; never run on that real platform), **best effort** (implemented, with known gaps), **unverified** (implemented but never run), **not available**. Nothing on macOS has been run on a real Mac; see [Status and limits](#status-and-limits).

| Feature | macOS | Linux X11 | Linux Wayland |
| --- | --- | --- | --- |
| Router, `--dry-run`, `--offline`, custom commands | tested (plain logic) | tested (plain logic) | tested (plain logic) |
| Open apps, URLs, folders | fake-tested | tested (virtual X11: `gio`, `xdg-open`) | tested (real session): launching an app; URLs and folders unverified |
| List, focus, move, close windows | fake-tested | tested (virtual X11: `wmctrl`, `xdotool`) | best effort: only XWayland windows are visible to these tools; native Wayland windows are not listed; unverified |
| Virtual desktops | fake-tested | tested (virtual X11, openbox; the window manager must support EWMH desktops) | unverified |
| Typing and key chords | fake-tested | tested (virtual X11: `xdotool`) | tested (real GNOME session): `ydotool` typed an ASCII string into a native app; needs `ydotoold` and `/dev/uinput` access, ASCII text only; key chords unverified |
| Screen click by label (accessibility) | fake-tested | tested (virtual X11: AT-SPI with a GTK test app), confirmation gates apply | real session: the accessibility bus and the frontmost app were read; no control tree was read or clicked (Chrome exposes none until accessibility is enabled for it); clicking unverified |
| Password-field refusal when typing | fake-tested | tested (virtual X11: AT-SPI) | unverified |
| Screenshots for `--vision` | fake-tested | tested (virtual X11: `scrot`, or ImageMagick `import`) | tested (real GNOME session): `grim` and `scrot` do not work there (an error, and a black image), so Jarvis uses the desktop portal on GNOME, which returned a real full-screen image; `grim` on wlroots desktops is unverified |
| Highlight overlay on the target control | fake-tested | not available (the control is named in the answer instead) | not available |
| Volume | fake-tested | fake-tested (`wpctl` or `pactl`; no audio server in the test environment) | fake-tested |
| Chrome tabs, terminal sessions, `tell_agent`, `focus_session`, `tab_nav`, `terminal_key`, `new_terminal_window` | fake-tested (AppleScript) | not available | not available |
| Local speech recognition | fake-tested (Parakeet needs Apple Silicon) | tested on synthetic speech in Docker (faster-whisper or VOSK, chosen explicitly); never with a real microphone | same engines; unverified on a real session |
| Spoken replies and audio cues | fake-tested | fake-tested (espeak-ng or piper; off unless configured) | fake-tested |

Notes:

- The AppleScript-based tools (Chrome tabs, terminal sessions, `tell_agent`, tab and pane navigation, terminal keys) are not offered to the planner model on Linux. If you say one of their commands, Jarvis answers "... is not available on Linux (X11) yet" (or the Wayland equivalent) and does nothing.
- Qt, Electron and some GTK apps expose little or nothing to AT-SPI until accessibility is enabled for them; screen click and the password guard can only see what the app publishes.
- Windows and other systems: routing, dry runs and mocked tests run; desktop control is not implemented.

## Requirements

- Python 3.11 or newer. Python 3.12 is used by the CI workflow.
- **macOS:** AppleScript, Quartz, Accessibility and Apple events are used for desktop control. Apple Silicon is needed for the bundled Parakeet speech engine through MLX; Intel Mac voice support is not established.
- **Ubuntu (or another Debian-family distribution with the same packages):** an X11 session (recommended) or a Wayland session (best effort). See [Install on Ubuntu](#install-on-ubuntu) for the system packages. Desktop control needs no pip packages: the helper programs and the AT-SPI bindings are system packages.
- A microphone for `--listen` or `--ptt`. Audio input needs sounddevice/PortAudio (and a voice extra); on Linux `arecord` or `pw-record` can capture instead.
- An OpenAI-compatible provider with tool calling for the planner. Models without tool support can fail to complete actions. Vision additionally needs image input and suitable grounding capability; no particular provider or model is selected automatically.

The core package does not install audio or platform frameworks.

## Install on macOS

Jarvis Desk is installed from source.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e .
jarvis --help
jarvis --offline --dry-run "open Notes"
```

For voice on a compatible Mac (Apple Silicon):

```sh
python -m pip install -e '.[voice]'
jarvis doctor
```

The `voice` extra installs Parakeet (MLX), sounddevice, numpy and the PyObjC Quartz/ApplicationServices bindings. Some systems need PortAudio installed separately. Grant the permissions listed under [Permissions and safety](#permissions-and-safety).

The bundled speech recognizer is Parakeet TDT v2. Its weights are pinned to an upstream revision and downloaded on first use from Hugging Face using an allowlist of config and safetensors files. Recognition runs locally after download. This is separate from your choice of planner model.

## Install on Ubuntu

Install the system packages for your session type, then Jarvis Desk itself. Check your session with `echo $XDG_SESSION_TYPE`.

**X11 session** (verified path):

```sh
sudo apt install xdotool wmctrl xdg-utils at-spi2-core python3-gi gir1.2-atspi-2.0 scrot
```

**Wayland session** (best effort; add `xdg-desktop-portal-gnome python3-gi` on GNOME or `grim` on wlroots desktops such as Sway for `--vision`):

```sh
sudo apt install ydotool at-spi2-core python3-gi gir1.2-atspi-2.0
```

On Wayland, `ydotool` needs its `ydotoold` daemon running and your user must be able to write to `/dev/uinput`. Without that, typing is reported as unavailable rather than guessed. Open apps and URLs additionally use `gio` (from `libglib2.0-bin`) and `xdg-open`.

**Voice** (optional):

```sh
sudo apt install espeak-ng alsa-utils libportaudio2
```

Then install Jarvis Desk. PyGObject and libatspi are apt packages, so if you use a virtual environment let it see them:

```sh
python3 -m venv --system-site-packages .venv
. .venv/bin/activate
python -m pip install -e .
# for voice:
python -m pip install -e '.[voice-linux]'
jarvis doctor
```

The `linux` extra exists so that `pip install -e '.[linux]'` is valid, but it installs nothing: desktop control needs only the system packages above. The `voice-linux` extra installs faster-whisper, VOSK, sounddevice, numpy and huggingface_hub.

`jarvis doctor` prints one line per capability (`ok`, `LIMITED` or `NOT AVAILABLE`) with a `fix:` line naming the missing package or setting. You can override session detection with `JARVIS_PLATFORM=macos|x11|wayland` (mainly for tests and containers).

## Quick start

1. Fastest path, on any supported OS: a router-only dry run. No model, microphone or permissions needed.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e .
jarvis --help
jarvis --offline --dry-run "open Notes"
```

2. Typed command with a planner model: configure one (see [Configuration](#configuration)), then:

```sh
jarvis "open https://example.com"
```

3. Voice. On macOS (Apple Silicon) install the `voice` extra; on Ubuntu install the `voice-linux` extra and choose a speech engine first (see [Linux voice](#linux-voice)). Then:

```sh
jarvis doctor
jarvis --offline --listen
```

Say "Jarvis, open Notes".

`doctor` checks local capabilities and the configured model endpoint. It contacts the provider's `/models` endpoint and returns a failure if the provider is absent or the model is not listed. Router-only use with `--offline` does not require a model configuration. A provider may support chat while omitting model listing; investigate that distinction if doctor fails.

## How a command flows

```
 wake word / typed text / push-to-talk / wav
                  |
        local speech-to-text (voice only)
                  |
        deterministic router --- matched? --> typed tool
                  | no (and not --offline)
        planner model (your provider) --> validated typed tool call
                  |
        tools (apps, windows, terminals, keys, desktops, screen)
                  |
        screen controller: read window -> app trusted?
          -> find control -> policy: confirm / refuse / proceed
                  |
        result (cue, optional speech, activity record)
```

Dry-run suppresses the execution step. Screen actions can be disabled outright with `--no-screen`.

## Configuration

There is no default planner model, fallback model, API key, or remote endpoint. Set your own values through environment variables or `~/.config/jarvis/model.env`. Only Jarvis' own file is discovered; unrelated applications' config files and legacy environment names are not reused. Environment values take precedence per setting. Files contain literal `KEY=value` assignments: shell expansion and command substitution are never performed, and a symlinked `model.env` is ignored.

Create the configuration directory with owner-only access and keep the file private:

```sh
mkdir -p ~/.config/jarvis
chmod 700 ~/.config/jarvis
# Create model.env with your chosen settings, then:
chmod 600 ~/.config/jarvis/model.env
```

Choose one provider mode:

| Mode | Base URL | API key | Model |
| --- | --- | --- | --- |
| Local OpenAI-compatible server | `http://127.0.0.1:8080/v1` | Optional if the server needs none | Exact model ID served by your server |
| Ollama compatibility API | `http://127.0.0.1:11434/v1` | Usually omitted for local use | Exact locally installed model tag you chose |
| Hosted compatible API | Provider's HTTPS API base, often ending in `/v1` | Required for remote endpoints | Exact provider model ID |
| Custom HTTPS gateway | Your gateway's HTTPS base path | Required for remote endpoints | Exact gateway model ID |

These are configuration shapes, not model recommendations. A native Ollama `/api/chat` endpoint is not the chat protocol Jarvis uses; use its OpenAI-compatible `/v1` path.

Local example, with a placeholder model ID to replace:

```sh
export JARVIS_LLM_BASE_URL='http://127.0.0.1:11434/v1'
export JARVIS_MODEL='your-installed-model'
# Set JARVIS_LLM_API_KEY only if your local server requires authentication.
```

Remote example, with placeholders to replace:

```sh
export JARVIS_LLM_BASE_URL='https://api.example.com/v1'
export JARVIS_MODEL='your-provider-model'
export JARVIS_LLM_API_KEY='your-provider-key'
```

Jarvis appends `/chat/completions` or `/models` to the base. Plain HTTP is accepted only for literal loopback addresses or `localhost`. URLs with credentials, queries, fragments, controls or internationalized hostnames are refused. The HTTP client does not follow redirects by default. Review the destination before sending a key.

Reasoning options are omitted by default for compatibility. Set `JARVIS_REASONING_EFFORT` only if your provider supports it; `off` omits the parameter. The default completion budget is 600 tokens, with a bounded multi-step agent loop and shorter voice timeouts.

An optional fallback is explicitly configured with `JARVIS_FALLBACK_BASE_URL`, `JARVIS_FALLBACK_MODEL`, and, if required, `JARVIS_FALLBACK_API_KEY`. Partial fallback config is rejected. On a primary error the client tries the fallback and temporarily cools down primary retries. Prompts and tool results may reach either provider, so both must meet your privacy requirements. Fallback selection is never inferred from installed software. When the fallback answers a typed, `--wav` or `--ptt` command, Jarvis prints one line to stderr (`fallback model answered; primary: <reason>`); hands-free mode appends the same note to its reply.

`scripts/serve_local_llm.sh serve` optionally runs a separately installed `ollama` binary from PATH on loopback port 11434. Set `OLLAMA_BIN` to a verified binary if needed. `JARVIS_MODEL=your-chosen-tag scripts/serve_local_llm.sh pull` downloads only the model you name. Jarvis does not install Ollama or select hardware tuning for you.

To update the saved base URL:

```sh
jarvis set-endpoint https://api.example.com/v1
```

This retains the selected model and key, asks before testing a different host, and saves only the base URL atomically with mode 0600. `--force` saves without a successful connectivity check; `--yes` explicitly skips the host prompt. Existing environment variables still override the file, so update or unset them too.

## Commands and voice

```sh
jarvis --offline --dry-run "open Notes"
jarvis "open https://example.com"
jarvis --ptt
jarvis --wav command.wav
jarvis --listen
jarvis --listen --wake computer --session-minutes 2
jarvis --listen --no-screen --quiet
```

The default wake word is **jarvis**. By default there is no ambient command window: say the wake word each time. `--wake` changes the word, `--session-minutes N` explicitly enables a window for eligible simple commands, and `--no-wake` treats any speech as a command. Start with the default to understand recognition behavior. Dictation has its own explicit start/stop lifecycle.

Examples: "Jarvis, open Notes", "Jarvis, volume down", "Jarvis, next tab" (macOS only, see [Platform support](#platform-support)), "Jarvis, type" followed by dictated text and "stop typing". Recognition is designed around English commands. `--show-heard` prints ignored speech in the terminal; it can reveal private conversation to someone viewing the screen. It is off by default.

`--offline` disables planner calls, not every possible network activity: opening a website still uses the browser, and speech weights may need their first download. `--dry-run` suppresses action execution but does not by itself prevent provider requests; combine it with `--offline` for a router-only preview. Audio cues are always on unless quiet mode is selected on macOS (on Linux they are off unless you configure a cue player, see below). Failures are spoken by default on macOS. `--quiet` suppresses sound; `--speak` adds spoken successful replies. `--keep-warm 0` disables periodic model cache warming.

### Custom commands and projects

No personal project aliases or user commands ship with Jarvis. Add your own commands explicitly:

```sh
jarvis command add "find in page" --keys cmd+f
jarvis command list
jarvis command test "find in page"
jarvis command remove "find in page"
jarvis command preset list
```

On Linux, `cmd` in a key chord maps to Ctrl (the primary shortcut key) and `opt` maps to Alt.

Optional `dev` and `shell` packs are installed only on request with `jarvis command preset install NAME`. Inspect them first. The dev pack includes ordinary Claude Code/Codex launch, help/resume commands and app launch shortcuts; it never supplies approval or sandbox bypass flags. The shell pack contains status/navigation lines. Nothing overwrites existing phrases. External applications must be installed separately.

Custom entries live in `~/.config/jarvis/commands.json`. This illustrative configuration uses a fictional project path that you must create or replace:

```json
{
  "find in page": {"keys": "cmd+f"},
  "show version": {"run": "python --version", "in": "new", "projects": true},
  "sample app": {"project": "~/projects/sample-app", "aliases": ["sample project"]}
}
```

Custom `run` entries are explicit user-authorized shell text, unlike built-in model tools. Review what you add. `--enter` allows Return when safety checks permit; without it the command is typed for inspection. Project folders must exist and pass directory and world-writability validation; names and aliases match exactly. Use `command test` to inspect routing before listening. `sites.json` in the same configuration directory supports explicit site-name overrides.

## Linux voice

On Linux nothing in the voice path is chosen for you. There is **no default speech engine**: with `JARVIS_STT_ENGINE` unset, voice features stop with an error that names the key. (On macOS an unset engine means Parakeet, unchanged.) Settings are environment variables or literal `KEY=value` lines in `~/.config/jarvis/model.env`; the environment wins. Invalid values fail with an error naming the key, never a silent fallback.

Minimal setup with faster-whisper:

```sh
sudo apt install espeak-ng alsa-utils libportaudio2
python -m pip install -e '.[voice-linux]'
export JARVIS_STT_ENGINE=faster-whisper
export JARVIS_STT_MODEL=base.en
jarvis doctor
jarvis --listen
```

Speech recognition (all local):

| Key | Values | Default |
| --- | --- | --- |
| `JARVIS_STT_ENGINE` | `faster-whisper`, `vosk` (`parakeet` is accepted but its package is installed only on macOS, so it is not usable on Linux through the extras) | none: must be set |
| `JARVIS_STT_MODEL` | faster-whisper: `tiny.en`, `base.en`, `small.en` (pinned revision, weights checked by sha256), or an absolute path to a local CTranslate2 model folder | `base.en` |
| `JARVIS_STT_COMPUTE` | `int8`, `int8_float32`, `float32` | `int8` |
| `JARVIS_STT_DEVICE` | `cpu`, `cuda` | `cpu` |
| `JARVIS_STT_THREADS` | whole number 0 to 64; 0 is the library default | `0` |
| `JARVIS_STT_LANGUAGE` | two or three letters | `en` |
| `JARVIS_STT_HOTWORDS` | `off`, `on`: bias command decoding toward app and command names (faster-whisper) | `off` |
| `JARVIS_VOSK_MODEL_PATH` | absolute path of an unpacked VOSK model folder; required for `vosk`, which never downloads anything | none |

Audio input and feedback:

| Key | Values | Default |
| --- | --- | --- |
| `JARVIS_AUDIO_BACKEND` | `sounddevice`, `arecord`, `pw-record`, `auto` (sounddevice, else arecord, else pw-record) | `sounddevice` |
| `JARVIS_AUDIO_DEVICE` | sounddevice index or name; ALSA device for `arecord` (for example `plughw:1,0`); PipeWire target for `pw-record` | system default |
| `JARVIS_TTS_ENGINE` | `espeak-ng`, `piper`, `none` | `none`: nothing is spoken |
| `JARVIS_TTS_VOICE` | an espeak-ng voice such as `en-us` | engine default |
| `JARVIS_TTS_RATE` | espeak-ng words per minute, 80 to 400 | engine default |
| `JARVIS_PIPER_MODEL` | absolute path of a piper `.onnx` voice; required when the engine is `piper` (piper itself is installed separately) | none |
| `JARVIS_CUE_PLAYER` | `paplay`, `pw-play`, `aplay`, `auto`, `none` | `none`: no audio cues |

About the engines:

- **faster-whisper** (MIT, CTranslate2) is the more accurate option and runs on CPU by default. Models are fetched only at a pinned revision, from an allowlist of files, with Hugging Face telemetry disabled and the cache used first (no network request when the cached files verify). Segments the model doubts, silence hallucinations and repeated-word output are dropped.
- **VOSK** (Apache-2.0) is smaller and faster with lower accuracy and no punctuation. You download and unpack a model yourself and point to it; Jarvis makes no network request for it.
- Word-error rates depend on the model, the voice and the microphone, and none are published here. `scripts/linux_voice_eval.py` measures the Linux speech path with synthetic speech inside a container; synthetic speech is not a measurement of real microphones or accents.
- Spoken confirmation codes ("confirm" plus a digit) are normalized from spoken digit words by the Linux engines, so the click gate works by voice.

Optional companion: Vocalinux is a separate dictation application (AGPL-3.0). Jarvis Desk does not bundle it, call it or integrate with it (there is no API between them), and no code from it is used. It can be installed alongside, but two programs that both type into the focused window will interfere with each other, so use one at a time for dictation.

## Permissions and safety

### macOS

Grant Accessibility to the program launching Jarvis. Microphone permission is needed for recording. Supported terminal/browser AppleScript actions may need Automation permission. Screen Recording is optional and only needed by image-based paths. Restart the launching terminal/application after permission changes if needed.

### Ubuntu

There are no permission prompts as on macOS; `jarvis doctor` tells you what is missing. On X11 any program can send keys, so the safeguards live in Jarvis itself. On Wayland, typing needs `ydotoold` and write access to `/dev/uinput`; granting that is a system-wide choice you make deliberately. AT-SPI (screen reading, clicking and the password guard) needs accessibility enabled in your desktop settings and the AT-SPI packages installed.

### Gates on both platforms

Screen actions are gated by app trust and policy:

```sh
jarvis trust list
jarvis trust add com.example.App
jarvis trust remove com.example.App
jarvis terminal-keys list
```

On Linux the trust key is the lower-cased application id (window class or AT-SPI application name), for example `org.example.App`.

Terminal key policy caveat: a key mapping in a terminal profile (Terminal: Settings > Profiles > Keyboard; iTerm2: Settings > Keys / Profiles > Keys; on Linux, the shortcut and keybinding settings of your terminal emulator) can turn any chord into text sent to the shell. The allow-list of navigation chords cannot see such mappings, so review them before enabling voice control in a terminal.

Inspect the CLI help for other trust and terminal-key actions. Denied system/security apps cannot be made generally safe by a trust entry; on Linux the deny list includes system settings, keyring and password-manager apps, disk and package tools, and lock screens. Secure input and unknown focus fail closed. Screen references expire; ambiguous or risky controls require confirmation (a spoken "confirm" with a digit that audio from a web page or call cannot know) or are refused, and repeated wrong codes lock the click feature for a time. `--no-screen` disables screen actions. `--vision` explicitly allows a screenshot to reach the configured model when policy permits it. Accessibility label matching can also involve the planner; keep sensitive windows closed during use.

### Linux typing and clicking rules

- Typing and key chords are **refused** when the front app cannot be identified, when it is a lock screen or authentication prompt, or when AT-SPI reports a password field with focus.
- When AT-SPI is unavailable (or no control with focus can be seen), typing is refused as well, **except in terminal emulators**, which expose no fields. In a terminal, Jarvis cannot see a password prompt, so the macOS caveat applies equally.
- Return is only sent as a bare Return in apps where it just starts a new line. In terminals, browsers, chat apps and unknown apps it is replaced by a space (in chat apps, Shift+Return), so audio can never run, send or submit something by itself.
- Clicks go through the accessibility tree: a control is pressed with its AT-SPI action, never by a blind pointer click at coordinates. If AT-SPI is unavailable, "click ..." says so and does nothing. The same app trust, confirmation-code and refusal rules apply as on macOS.
- Wayland typing is ASCII only; non-ASCII text is refused with nothing typed rather than typed wrongly.
- There is no highlight overlay on Linux. The answer names the control instead.
- Helper programs (`xdotool`, `wmctrl`, `ydotool`, `gio`, `xdg-open`, screenshot and audio tools) run as fixed argument lists, never through a shell. Window titles and other text from other programs are treated as untrusted data and never reach an argument list as options.

The planner receives validated typed tools, never arbitrary shell or AppleScript execution. Untrusted page/screen/tool data can still attempt prompt injection; confirmation gates, limits and allowlists reduce risk but are not a security boundary equivalent to an operating-system sandbox. Review custom commands and avoid using the assistant on sensitive workflows without testing the exact app and permissions.

## Privacy and stored state

- Microphone audio is transcribed locally. Short temporary WAV files are created privately and removed after transcription; abrupt termination can leave temporary data.
- Planner requests contain the user request, conversation context, tool schemas and relevant tool results. These may include browser tabs or accessibility text. `--vision` may send a screenshot; on Linux the screenshot is of the whole screen (there is no per-window capture), so keep it opt-in and close sensitive windows. If the primary provider fails, that screenshot may also be sent to the fallback provider, if one is configured. A remote provider can observe this content; its retention policy is outside Jarvis' control.
- Activity and alert records use `~/.local/state/jarvis`. Logs minimize content and redact supported sensitive fields, but tool names, counts, timing, error state and permitted metadata can still reveal usage. `jarvis history` reads activity records; the voice question "what did you do" reports recent activity. Do not publish state files.
- Config, screen trust and terminal-key policies use `~/.config/jarvis`. They are specific to the current user.
- Optional Claude Code/Codex notification integrations are configured through `jarvis hooks status`, `install`, or `uninstall`. These integrations inspect those applications' settings only for explicit hook management/diagnostics; they do not supply model credentials or planner preferences. Installation previews changes unless `--write` is supplied, and backs up settings before edits. No hooks are installed automatically.
- No telemetry is added by Jarvis. Dependencies, model downloads, providers and opened websites have their own network behavior. The Linux faster-whisper path sets `HF_HUB_DISABLE_TELEMETRY=1` itself. For the macOS Parakeet path, `HF_HUB_DISABLE_TELEMETRY=1` is set by `scripts/start.command`, `scripts/login_agent.sh` and the test Docker image, but not when you run `jarvis --listen` directly; export it yourself before the first model download if you want it.

`scripts/start.command` is an optional manual launcher; `scripts/login_agent.sh print` previews a macOS login agent. Installation requires explicitly running `install`. Neither is installed by package installation. The launcher uses conservative wake and logging defaults; customize invocation flags yourself.

## Status and limits

Jarvis Desk is version 0.1.0 and experimental.

What has been verified:

- **Unit suite:** runs in an isolated, network-disabled container with fake desktop runners, together with lint, privacy scan, secret scan and the mutation-pattern check. This covers shared logic on every platform, but fakes are not a real desktop.
- **Linux X11, end to end:** the Linux suite runs in a container against a real virtual X server (Xvfb) with a lightweight window manager, real `xdotool` and `wmctrl`, a real GTK test program and the real AT-SPI stack, with no network and no access to a host desktop. That exercises windows, typing, key chords, desktops, AT-SPI reading and clicking, and the password-field refusal.
- **Linux voice:** the engines, pinned-model handling, audio and feedback argument lists, and the hands-free path are tested in a container, with synthetic speech for the recognition checks.

What is NOT verified:

- **Wayland** is best effort. It was run once on a real GNOME session (Ubuntu): launching an app, typing ASCII text with `ydotool` and a full-screen screenshot through the desktop portal worked there, and `grim` and `scrot` were confirmed not to work on GNOME. `xdotool`, `wmctrl` and `scrot` only see XWayland windows. `ydotool` needs `ydotoold` and `/dev/uinput` access and types ASCII only. Key chords, window control, `spectacle` and `grim` screenshots, reading a control tree, clicking and the password guard on native Wayland windows are implemented but unverified.
- **Real macOS desktop automation**, a real microphone, the real Parakeet model and live model providers have not been exercised by the automated runs. No claim is made that they work on your Mac.
- **Real Linux hardware:** microphones, sound servers (PipeWire, PulseAudio, ALSA) and espeak-ng or piper output on a physical machine have not been exercised. Synthetic speech does not predict accuracy with real voices, accents or noise.
- Real desktop environments other than the lightweight test window manager (for example full GNOME or KDE sessions) have not been exercised, and virtual desktop switching depends on the window manager's EWMH support.
- Qt, Electron and some GTK apps need accessibility enabled; apps that publish no accessibility tree cannot be clicked or checked for password fields.
- The macOS-only AppleScript tools are not available on Linux.
- Tests that need real macOS hardware, voice or integration are skipped unless explicitly enabled on a configured Mac; a skipped test is not a pass for that feature. A few tests are strict expected failures that mark known limits (including long-target matcher performance).
- Intel Mac voice support, non-English recognition, and desktop automation on Windows are not established or not implemented.
- Static scans cannot prove the absence of every encoded secret.

## Development and verification

```sh
python -m pip install -e '.[dev]'
ruff check src tests scripts
pytest
python scripts/privacy_check.py
python scripts/secret_scan.py
python scripts/mutation_check.py --check
```

Some screen-fuzz tests enforce a CPU budget (`tests/test_screen_fuzz.py`) and are not weakened. On a slower or busy host they can fail with the default budget; run the suite with `CI=1` (`CI=1 pytest`), which allows 4x the budget. `JARVIS_FUZZ_SEED=<n>` shifts the fuzz seeds.

The privacy check reports locations only and rejects literal user home paths, implicit planner defaults, inconsistent package metadata, credential signatures, and runtime data in the tree. Tests cover explicit generic configuration and key-free local HTTP requests. Inspect new fixtures before committing them, and keep real credentials out of your checkout.

## Testing

**Unit tests.** `pytest` from the repository root runs the unit suite with fake desktop runners; it needs no display, microphone or model. Tests that require real macOS hardware or a configured Mac (for example `JARVIS_MACOS_TESTS=1`) and tests that need a real X server are skipped elsewhere. For an isolated run, build the dependency-only `scripts/Dockerfile.test` and run the suite in a network-disabled container without mounting your home directory, credentials or the Docker socket.

**Linux end to end, in Docker with a virtual X server.** Build the image once (this needs the network), then run the script, which copies the tree into a container with no network and no host mounts:

```sh
docker build -f scripts/Dockerfile.linux-e2e -t jarvis-linux-e2e scripts
scripts/linux_e2e.sh
```

With no arguments the script runs `tests/linux` verbosely, including the real X tests. Extra arguments are passed to pytest and replace that default, so name the path yourself:

```sh
scripts/linux_e2e.sh tests/linux -v
scripts/linux_e2e.sh tests/linux/test_e2e_x11.py -v
```

Do not pass `-q` on its own: it replaces the default test path and pytest would then collect the whole repository instead of `tests/linux`. If you want quiet output, write `scripts/linux_e2e.sh tests/linux -q`. The environment variable `JARVIS_E2E_IMAGE` selects a different image and `JARVIS_E2E_CPUS` limits the container's CPUs.

The Linux tests use a `session` marker (`x11` or `wayland`, default `x11`) to run a test as a given session kind with fake runners, and a `linux_e2e` marker for the tests that need the real X server; those are skipped outside the container.

**Linux voice.** `scripts/Dockerfile.linux-voice` builds an image with the speech engines and pinned models, and `scripts/linux_voice_check.sh` runs the voice tests, lint or the synthetic-speech evaluation (`scripts/linux_voice_eval.py`) inside a network-less container.

## Contributing

Contributions are welcome: bug reports, tests, docs and fixes, especially real-machine verification of the paths listed under "What is NOT verified": a real Mac, a real Wayland compositor with `ydotoold`, real microphones, and full desktop environments.

- Keep changes small and focused, with tests (for a bug, a failing test first).
- Do not weaken safety gates, the CPU-budget tests, or the privacy and secret checks.
- Do not add default providers, models, keys or telemetry, and never commit credentials.
- Before opening a change, run the commands in [Development and verification](#development-and-verification) and, for Linux changes, [Testing](#testing), and report the results.

## License

MIT. See [LICENSE](LICENSE).

## Name and affiliation

"Jarvis" here is only the name of this independent open-source project and its default wake word. It is not affiliated with, endorsed by or sponsored by Marvel, Disney or any other owner of a similarly named product or mark. All trademarks belong to their owners.
