# Claude Code: setting up Voice Dictation on this computer

You are helping someone install push-to-talk dictation from this repository: hold the dictation key
(numpad Del by default), speak, release, and the text is typed into the focused app. README.md
describes the features; this file is your playbook for installing, adapting and verifying it, on
Linux, Windows and macOS. It works out of the box on GNOME Wayland with an NVIDIA GPU and on
Cinnamon X11 (LMDE 7) with an AMD GPU. Windows and macOS pass automated tests on GitHub's machines
(processor only) but haven't been used by a person yet; other Linux desktops have code paths that
still need a first real test.

## Ground rules
- **Dictation may be an accessibility need.**
  - Keep the user's typing to a minimum: ask with multiple-choice questions, and ask everything
    you need up front (the installer's four questions are below; pass the answers as variables).
  - Then work autonomously.
  - Say in advance whether and when you will need them at the computer.
- **Live tool output isn't visible to them until a command finishes.** Never run "speak now"
  tests that depend on their timing: `--selftest` starts recording as soon as it launches, so
  warn them before you run it.
- **Be careful with their home directory.** The installer writes only:
  - Linux: `~/.local/share/dictate`, `~/.config/dictate`, `~/.local/state/dictate`, two launchers
    in `~/.local/share/applications`, and a systemd unit or an autostart entry;
  - Windows: `%LOCALAPPDATA%\dictate`, two Start menu shortcuts and one in the Startup folder;
  - macOS: `~/Library/Application Support/dictate`, `~/Applications/Dictate.app` and a LaunchAgent.

  Don't edit or delete the user's other files without asking.
- **No windows or clipboard in tests while they work.** Don't pop up focus-stealing test windows
  or take over the clipboard. The unit tests and benchmarks in `tests/` are safe: no windows,
  microphone, clipboard or keystrokes. `x11_paste.py`, `bigui_test.py` and `e2e_x11.py` use a
  private Xvfb. `e2e_desktop.py` and `windows_paste.py` (Windows, macOS) open a window and take the
  focus: run them only when the user agrees to leave the computer alone for a minute.
- **Root and administrator commands are typed by the user** (suggest `! sudo …`). Keep them to a
  minimum; Windows and macOS need none.
- **Don't `pkill -f` a pattern that also appears in your own command line;** it kills your own
  shell. Use PIDs.
- **macOS: don't rebuild or re-sign `Dictate.app` without need.** macOS gives the permissions to
  that app; a re-signed app silently loses Accessibility. install.sh rebuilds it only when
  `packaging/macos/Dictate.applescript` changes.

## 1. Survey (read-only)
**Linux**
```bash
echo "$XDG_SESSION_TYPE / $XDG_CURRENT_DESKTOP"; grep PRETTY /etc/os-release; uname -m
lspci | grep -iE 'vga|3d'; nvidia-smi --query-gpu=name,driver_version,memory.total --format=csv
grep -h gfx_target_version /sys/class/kfd/kfd/topology/nodes/*/properties   # AMD: 100301 = gfx1031
getfacl /dev/kfd 2>/dev/null | grep user:                                    # AMD: ROCm needs access
ls -l /dev/uinput; getfacl /dev/uinput 2>/dev/null | grep user:
command -v pw-record parecord notify-send curl
systemctl --user is-active graphical-session.target          # active → systemd service, else autostart
busctl --user list | grep -i StatusNotifierWatcher           # tray host present?
```
**Windows** (PowerShell)
```powershell
[Environment]::OSVersion.VersionString; $env:PROCESSOR_ARCHITECTURE
Get-CimInstance Win32_VideoController | Select-Object Name, DriverVersion
nvidia-smi --query-gpu=name,driver_version,memory.total --format=csv
Get-CimInstance Win32_Processor | Select-Object Name, NumberOfCores; (Get-CimInstance Win32_ComputerSystem).TotalPhysicalMemory / 1GB
```
**macOS**
```bash
sw_vers; uname -m; sysctl -n machdep.cpu.brand_string hw.physicalcpu hw.memsize
```

## 2. Decide
| Found | Means |
|---|---|
| GNOME, Wayland | backend `wayland`; tested path |
| KDE Plasma, Wayland (e.g. **Bazzite**) | backend `wayland`; untested; see "KDE" below |
| Cinnamon / XFCE / MATE, X11 (e.g. **LMDE**, Mint) | backend `x11`; tested on Cinnamon; see "X11" below |
| Sway / Hyprland / other wlroots | not supported yet (no GlobalShortcuts portal); see "wlroots" |
| Windows 10/11 x64 | `install.cmd`; see "Windows" below |
| macOS 11+ (Intel or Apple silicon) | `bash install.sh`; processor only; see "macOS" below |
| NVIDIA GPU and driver (Linux, Windows) | large-v3-turbo on CUDA, live typing available |
| AMD RX 6000 or newer on Linux (gfx103x, gfx110x, gfx115x, gfx120x) | large-v3-turbo on ROCm, live typing available; ~3.5 GB more download |
| AMD on Windows | only gfx1030 (RX 6800/6900), gfx1100-1102 (RX 7000), gfx1150/1151, gfx1200/1201 (RX 9000): no `HSA_OVERRIDE_GFX_VERSION` there; others run on the processor |
| AMD, but `/dev/kfd` not accessible (Linux) | user adds the udev rule (README → Troubleshooting); works at once |
| No usable GPU (Intel, older AMD, Mac, none) | processor: Parakeet Ultra (see "Choosing a model") |
| Vulkan driver (`--check`: "its graphics devices") | Parakeet and Canary can use the graphics card, any vendor |
| Neither `pw-record` nor `parecord` (Linux) | user installs one. Debian/LMDE: `sudo apt install pipewire-bin` or `pulseaudio-utils`. Bazzite already has PipeWire. |
| `/dev/uinput` not writable (Wayland only) | user adds a udev rule (README → Troubleshooting) and reboots |

Immutable systems (Bazzite, Silverblue): the installer needs no system packages. Avoid
`rpm-ostree install` unless something is really missing.

**Choosing a model** (processor, int8, `cpu_beam_size = 2`; a 4-core Xeon at 2.1 GHz, per ~9 s
FLEURS sentence; README → Accuracy and speed has the per-OS numbers):

| Model | English WER | Slovak WER | Time |
|---|---|---|---|
| tiny | 8.8 % | 78 % | 0.5 s |
| base | 5.5 % | 72 % | 0.7 s |
| small | 4.5 % | 34 % | 1.7–2.1 s |
| medium | 3.2 % | 15 % | 3.8–4.8 s |
| large-v3-turbo | 3.9 % | 7.0 % | 3.9–4.0 s |
| parakeet-ultra (transcribe.cpp, Q8_0) | 1.3 % | 4.2 % | 0.7–1.0 s |
| parakeet-v3 | 1.6 % | 6.2 % | 0.6–0.8 s |
| canary-1b-v2 | 3.2 % | 2.8 % | 1.3–1.6 s |

Parakeet Ultra is the processor's suggestion for English and Slovak (base or tiny below 3 GB of memory).
The user chose (2026-12-01) to keep large-v3-turbo on graphics cards until the new models were tried
on their own voice; an install without a GPU that ran a Whisper model is moved to Parakeet Ultra once
(`state.json` "parakeet_offered"). Offer the trade-off to the user: speed or accuracy. A 2-core laptop (2017 MacBook Air) hasn't been
measured and will be slower; `tests/bench_asr.py MODEL --cpu` measures it on their machine.

## 3. Install
Ask the installer's questions up front, in one multiple-choice round: the interface language
(English / Slovenčina: installer, menus, messages), the dictation language (English / Slovak /
both), model (see above), key (numpad Del; Right Ctrl on laptops; Right Option on Macs; or a
combination such as Ctrl+Alt+D), large text (off / big status panel / panel and big settings
window). Then run it without questions, in the background (the first run downloads 0.5–4 GB):
```bash
DICTATE_UI_LANGUAGE=sk DICTATE_LANGUAGE=sk DICTATE_MODEL=large-v3-turbo DICTATE_KEY=KP_Delete DICTATE_LARGE_UI=off bash install.sh
```
```powershell
$env:DICTATE_UI_LANGUAGE="en"; $env:DICTATE_LANGUAGE="en"; $env:DICTATE_MODEL="small"; $env:DICTATE_KEY="Control_R"
$env:DICTATE_LARGE_UI="off"; powershell -NoProfile -ExecutionPolicy Bypass -File install.ps1
```
- Without `DICTATE_UI_LANGUAGE` and without a terminal, the installers take the saved choice, else
  English for an install from before the question existed (`DICTATE_KEEP=keep`), else the system's
  language. With a terminal they ask first (`Language / Jazyk`), in both languages.
- Before its model check (`--check-model`), `--setup` stops a dictation that runs (`systemctl --user
  stop`, else the settings window's quit command), so the check has the graphics card (or a laptop's
  memory) to itself; the installers start it again at the end, and a failed check starts it again at
  once. `DICTATE_NO_AUTOSTART=1` leaves it alone.
- It's safe to re-run: it keeps the settings file, the choices (`DICTATE_KEEP=keep` skips the
  "keep your choices?" question) and the models.
- `DICTATE_NO_AUTOSTART=1` skips start-at-login while testing. Otherwise the installers run
  `dictate.py --start-at-login=saved`: on, unless the menu's *Start at login* was switched off
  (`state.json` "autostart").
- It ends by starting dictation and printing `--check`.

## 4. Verify without the user
**Linux**
```bash
D=~/.local/share/dictate
$D/venv/bin/python $D/dictate.py --check        # every line should say ok (info lines are fine)
python3 tests/fetch_fleurs.py
$D/venv/bin/python tests/bench_asr.py           # GPU targets: en ~4 % WER, sk ~6-7 %, ~0.35-0.5 s per sentence
$D/venv/bin/python tests/bench_live.py          # GPU targets: live WER ≈ one-shot; first words ~2 s (en)
for t in unit_keys unit_models unit_audio unit_portability unit_windows unit_macos unit_topbar unit_setup unit_paster unit_switch \
         unit_capture unit_login unit_i18n unit_popup unit_websettings unit_update unit_languages unit_engines unit_comfort
do $D/venv/bin/python tests/$t.py; done
dbus-run-session -- $D/venv/bin/python tests/unit_tray.py
XVFB=… $D/venv/bin/python tests/x11_paste.py   # X11 desktops: key grab, combinations, repeats, paste, clipboard
XVFB=… $D/venv/bin/python tests/bigui_test.py  # large text: panel, focus, settings window by keyboard
XVFB=… $D/venv/bin/python tests/bigui_window.py  # settings window: redraws, keys, clicks, scrolling, timings
$D/venv/bin/python tests/bench_mixed.py --live   # auto mode on dictations that switch language
$D/venv/bin/python tests/bench_long.py           # long dictations in one language: no sentence left out
XVFB=… $D/venv/bin/python tests/e2e_x11.py     # a whole dictation with a stand-in recorder
journalctl --user -u dictate -n 30              # or: tail $D/dictate.log  (autostart desktops)
```
**Windows:** the same scripts with `%LOCALAPPDATA%\dictate\venv\Scripts\python.exe -X utf8`; the
log is `%LOCALAPPDATA%\dictate\dictate.log`. **macOS:** `~/Library/Application Support/dictate`.
`--check` reports `FAIL microphone` on a machine without one (CI).

**GitHub Actions:** `.github/workflows/platforms.yml` runs all of this on Windows, macOS (Intel and
Apple silicon) and Ubuntu: non-interactive install with tiny, `--check`, unit tests, the copy the
installer started (and stopping it), FLEURS accuracy and speed for the models in its `models`
input, `windows_paste.py`, and `e2e_desktop.py` / `e2e_x11.py`. It is started by hand (Actions →
"Windows, macOS and Linux" → Run workflow) once it is on the default branch.

## 5. Verify with the user (one short session; announce it first)
1. **Linux Wayland:** the first start shows the desktop's shortcut dialog, which they approve.
   **macOS:** they allow Dictate under Microphone, Accessibility and Input Monitoring (README).
   **X11, Windows:** nothing to approve.
2. They open a text editor, hold the key, say a sentence, and release. Check the log for
   `transcribed … in … s` and `typed; release -> done … s`. Then a tap, a sentence, and a second
   tap: the log says `tapped: dictating until the next press`.
3. Repeat in a terminal. Check that the key itself no longer reaches the app (numpad Del types no
   "." and deletes nothing; Right Ctrl/Option alone does nothing).
4. With *Type while speaking* on and a longer sentence, words should appear while the key is
   held. The log says `first live words typed X s after the key went down`.
5. Check that the tray icon is visible and its menu switches English / Slovenčina / Auto, the
   speech model and graphics card / processor.
6. **A lone-modifier key** (Right Ctrl, Right Option): a shortcut with it still works (Right
   Ctrl+C copies; on a Slovak Mac layout Right Option+2 types @); the log says the dictation was
   cancelled.
7. **Large text**, if they use it: the panel appears while dictating without taking the focus (the
   text still lands in the editor); the settings window works with Tab, arrows, Space and Esc.
8. **Windows:** an app run as administrator gets the text on the clipboard with a notification;
   Win+V clipboard history doesn't show dictated text. **macOS:** the earlier clipboard comes back.

## Platform paths: what to check and how to fix
- **X11** (`X11Hotkey`, `XTestKeyboard` and `SelectionOwner(bridged=False)` in dictate.py), tested
  on LMDE 7 with Cinnamon 6.6:
  - The key is grabbed on the root window with the combination's modifiers, for all NumLock and
    CapsLock combinations.
  - The grab is released at once, so our own Shift+Insert reaches the app during the hold. (The
    key's release then reaches the app too; that stray KeyRelease is harmless.)
  - The release is detected by polling `query_keymap()`. A lone modifier (Right Ctrl) held with
    another key is a shortcut: the controller gets `cancel` and drops the recording.
  - Auto-repeat is turned off for that one key, again on every XI2 HierarchyChanged event (a
    keyboard that is plugged in, or comes back after a suspend, starts out repeating), and again
    as soon as a repeat arrives. Each repeat re-activates the grab: one long hold used to become
    ~20 dictations, and live typing's paste was swallowed.
  - **"another program already uses KP_Delete":** unbind the key in the desktop's keyboard
    settings. Under muffin a core grab can succeed even when the window manager holds the key
    through an XI2 grab, so don't rely on that error alone.
  - `tests/x11_paste.py` checks all of this in a private Xvfb, without touching the user's
    screen. LMDE lacks Xvfb, but `apt-get download xvfb && dpkg -x xvfb_*.deb root` gives a working
    binary without root.
  - If XTEST is missing, install the X server's XTEST support (standard on Xorg).
  - **Clipboard:** apps ask our process directly; there's no compositor bridge to wait for.
  - **Tray:** Cinnamon shows StatusNotifierItems through xapp-sn-watcher, but labels may not
    appear. That's cosmetic.
- **KDE Plasma Wayland (Bazzite):**
  - Same portal flow as GNOME. KDE shows its own approval dialog; `Deactivated` (key release) is
    supported in Plasma 6.
  - `SelectionOwner(bridged=True)` waits up to 0.4 s for the compositor to fetch `TARGETS` after
    we take the X11 selections. If the log keeps saying "the clipboard handoff could not be
    confirmed", KWin isn't fetching them eagerly: construct it with `bridged=False` when
    `XDG_CURRENT_DESKTOP` contains KDE, and re-test.
  - `/dev/uinput` is usually writable on Bazzite (Steam udev rules).
- **wlroots (Sway, Hyprland):**
  - There's no GlobalShortcuts portal: `PortalShortcut` sees UnknownMethod/UnknownInterface, emits
    `no_shortcuts` and stops retrying; the tray tells the user to bind a key to `dictate.py --toggle`.
  - Push-to-talk: `bindsym --no-repeat KEY exec … --start` and `bindsym --release KEY exec … --stop`
    (Hyprland: `bind`, `bindr`). `control.py` sends a datagram to `RUNTIME_DIR/dictate-control`
    (`ControlServer`, mode 0600); dictate.py hands these flags over before importing numpy, so a
    binding answers at once. They reach `Controller.handle("remote", …)`: start/stop are press/release.
  - Typing through uinput and the XWayland clipboard should work as on GNOME. Untested.
- **Windows** (`windows.py`, ctypes only):
  - The key: a `WH_KEYBOARD_LL` hook on its own thread. Numpad Del is scan code 0x53 without the
    extended flag (the Delete key has it). The callback only decides and queues; Windows silently
    drops slow hooks, so the hook is renewed every 60 s while the key is up. Keys other programs
    inject count (remappers, on-screen keyboards); only ours, marked `dwExtraInfo = MARK`, pass.
  - Which modifiers are down comes from `GetAsyncKeyState` (the hook misses releases, e.g. after
    Win+L). A release the hook missed is inferred when the key's repeats stop for 1.5 s. A
    combination with Alt or Win sends the unassigned key 0xE8 before it is swallowed, so Windows
    doesn't open the window menu or Start.
  - A lone modifier held with another key: the hook cancels and replays the modifier and the key.
  - Typing: Shift+Insert through one `SendInput` call (`sizeof(INPUT)` must be 40; unit-tested).
  - Clipboard: a message-only window with delayed rendering, so `WM_RENDERFORMAT` tells us the app
    fetched the text. If nothing fetches it, the app may be elevated (UIPI drops our keys): the
    text is left on the clipboard. Our text is marked out of clipboard history and cloud sync.
  - One copy per session (`Local\io.github.m1omg.dictate` mutex); starting it again opens the
    settings window. Under `pythonw.exe` there is no stderr: it logs to `dictate.log`.
  - GPU: cuBLAS (`cublasLt64_12.dll`, then `cublas64_12.dll`) and ROCm (`amdhip64_7.dll`,
    `hipblas.dll`) are preloaded by path; models go to CTranslate2 as 8.3 short paths when the
    profile path isn't ASCII. The NVIDIA and AMD paths haven't run on real hardware yet.
  - `install.ps1` is ASCII and runs on Windows PowerShell 5.1: stderr of native programs under
    `$ErrorActionPreference = "Stop"` becomes an error (hence `Invoke-Quiet`), TLS 1.2 is switched
    on, and a running copy is stopped first because Windows keeps its DLLs locked. If
    `import ctranslate2` fails, the Visual C++ runtime from onnxruntime is copied next to it.
- **macOS** (`macos.py`, pyobjc):
  - Permissions belong to `Dictate.app`, a stay-open AppleScript applet (`osacompile -s`) that
    starts Python and quits when it ends; macOS asks in its name. Its Info.plist gets the bundle id,
    `LSUIElement` and the microphone text (osacompile's template already has that key: `Set`, else
    `Add`). It is ad-hoc signed once; a stamp file records the script's checksum.
  - The key: a `CGEventTap` on its own run loop. An active tap needs Accessibility (and Input
    Monitoring to see keys); without them the tap can't be created: the tray shows a problem, the
    right Settings pane opens, and it retries every 3 s. Modifiers come as `flagsChanged` events;
    left and right are told apart by device bits (Right Option 0x40).
  - Typing: Cmd+V from a private event source with explicit flags (a held Option doesn't turn it
    into Cmd+Option+V), marked so our own tap ignores it. The pasteboard text is marked transient
    and kept off Universal Clipboard (`NSPasteboardContentsCurrentHostOnly`).
  - A key without a Mac keycode (Pause, Menu) falls back to Right Option, with a notification.
    When macOS disables the tap (a slow callback, secure input), it is re-enabled, and a release
    missed meanwhile is caught with `CGEventSourceKeyState`.
  - The menu bar icon is a template image (it follows light and dark menu bars); pystray's
    `_assert_image` is replaced for that, so check it after a pystray upgrade.
  - pystray needs the main thread (AppKit): the controller runs on another thread, and SIGTERM
    (the applet quitting) arrives through `PyObjCTools.MachSignals`.
  - Intel Macs: Python 3.12 and `onnxruntime<1.20` (the last x86_64 wheels for macOS 11–12).
  - Don't quit the app with `osascript -e 'quit app "Dictate"'` in automation: it waits for an
    Automation permission. `pkill -TERM -f "venv/bin/python -X utf8 dictate.py"` stops Python, and
    the applet quits within 5 s.
- **Large text** (`bigui.py`, Tk): the panel and the settings window are separate processes. Text
  is drawn with Pillow (FreeType) into images, because the private Python's Tk on Linux has no Xft
  and falls back to tiny bitmap fonts. Marks (dot, tick, radio, check box) are drawn as shapes:
  many fonts lack ● ○ ☑ ✓.
  - The panel never takes focus: override-redirect and an empty input shape on X11;
    `WS_EX_NOACTIVATE|TOOLWINDOW|TRANSPARENT` on Windows, where the window is mapped once,
    off-screen, when the panel starts (with dictation) and is only moved after that, since a Tk
    window activates whenever it is shown; an AppKit `NSPanel` with
    `NSWindowStyleMaskNonactivatingPanel` on macOS (a Tk window brings its app to the front). All
    its timing uses `after()` or `callLater` with wall-clock delays, never frames.
  - The settings window draws every row as a picture on one canvas (`Row`; no widget per row), so
    it looks the same on every system (Aqua ignores most `tk.Button` options). The canvas has the
    keyboard focus; `_navigate` moves the focus frame (a second picture of the focused button) and
    Space/Enter choose. Pictures are kept by what they show (`Settings.pictures`), so a choice draws
    only the rows that changed, and `photo()` hands them to Tk through Pillow's ImageTk, else raw
    PPM, else PNG. Before (a `tk.Label` and fresh PNGs for every row on every change) one click took
    0.5 s on the CachyOS PC and seconds on the 2017 MacBook Air, and every passive rebuild scrolled
    back to the focused button. It polls `state.json` and `dictate-status.json` every second and
    rebuilds when what it shows changes, keeping the buttons in view where they are. Scroll events
    are added up and applied once per idle moment. `tests/bigui_window.py` (CI on all three
    systems) checks this and prints the timings. On a Retina Mac its pictures are scaled up by Tk
    (slightly soft); the panel is drawn at the screen's pixel density.
  - Key capture reads the key's code where Tk's key name is unreliable: on Windows the virtual-key
    code (`event.keycode`) and the extended flag (0x40000 in `event.state`), because Tk names the
    numpad by its character, and with NumLock off its Del is Delete without the extended flag; on
    macOS the keycode in the top byte (`event.keycode >> 24`), because Tk names Command `Meta_L`
    and fn `Super_L`, and Option changes letters (∂). Windows repeats held modifiers: a key
    already down is ignored.

## How it works (for debugging)
- **The model stays loaded.** The `Worker` thread loads it at start-up and keeps it. Never load the
  model per key press; that's what makes dictation tools feel slow.
- **Models and devices.** The menu's choices (`UiState`, `state.json`) say which model runs on the
  graphics card and which on the processor, and where to run. `Worker.want()` queues a load; it
  happens on the worker thread when nothing is being dictated (a dictation during a load waits for
  it). At start-up a chosen model that isn't downloaded (dictation restarted during its download)
  is replaced by an installed one, then downloaded. The old model is freed first (`release_memory()`: `gc` and glibc's `malloc_trim`, or memory
  grows with each switch). A missing model is downloaded by a `dictate.py --download NAME`
  subprocess (`ModelSwitch`); `models.download()` fills `models/.partial-NAME`, checks every file,
  then renames it. The GPU ladder tries the compute types CTranslate2 reports (float16,
  int8_float16, int8, float32); a failed or hung GPU load (`Watchdog.LOAD_LIMIT`) falls back to
  the processor.
- **The settings window** writes `state.json`; the daemon's `StateWatcher` polls its mtime every
  0.5 s and applies changes (a new key restarts the program). The daemon writes
  `RUNTIME_DIR/dictate-status.json` for the window, and the window's *Stop dictation* writes `quit`
  to `RUNTIME_DIR/dictate-command` (Linux with systemd: `systemctl --user stop`).
- **Keys** (`keys.py`): one trigger string (`KP_Delete`, `Control_R`, `Ctrl+Alt+D`) mapped to an
  X11 keysym and modifier mask, the portal's format, a Windows scan code / virtual key, and a macOS
  keycode or modifier bit. Letters, digits and typing keys alone are refused.
- **Typing is layout-independent.**
  - Text goes to CLIPBOARD and PRIMARY as `UTF8_STRING` only. Offering STRING as well corrupts
    accents on GNOME (mutter #5057).
  - Then Shift+Insert is pressed (Cmd+V on macOS). GUI apps paste CLIPBOARD; terminals (VTE,
    kitty, …) paste PRIMARY.
  - Before pressing it, the paster waits until Ctrl/Alt/Shift/Win are up (a combination key such
    as Ctrl+Alt+D would otherwise turn it into Ctrl+Alt+Shift+Insert).
  - Claude Code collapses pastes over 800 characters, so text is pasted in chunks of at most 750.
- **Live typing (`Streamer`, LocalAgreement).**
  - The window is the audio since the last committed sentence, re-transcribed every 0.4 s.
  - Commit the prefix that the last two passes agree on, minus its last word (unless that word
    ends a sentence and the speaker has paused for 0.8 s).
  - After 2 s of silence (`Worker.QUIET`, Silero VAD) live passes wait for speech, and the final
    pass skips the silence when nothing is pending. Whisper invents words for windows of silence,
    and identical passes over silence agree with each other, so they used to get typed (worst in
    tap mode, where people pause for long).
  - On the processor with live typing off, no preview passes run (they would delay the final one).
  - Auto-detect waits for 1.5 s of speech; `tests/bench_detect.py` shows Slovak is confidently
    misread as English below that. Real Slovak dictation was still read as English at 95-100 %
    after ~2 s, and whisper then translates. With live typing, until the first word is typed
    every pass checks the language again (a flip restarts the streamer, which costs nothing as
    nothing was typed), and no word is typed before 3 s of speech (`Worker.AUTO_TYPE_AFTER`;
    settled words wait in `Session.held`). Instant mode and the preview without live typing keep
    checking for the first `AUTO_SETTLED` (6 s) of speech (`Session.settled`).
  - **Dictations that switch language** (auto mode). Whisper transcribes a pass in one language and
    translates everything else, so one language per recording turned every switch into a
    translation (`tests/bench_mixed.py`, large-v3-turbo, no live typing: 44 % of the words wrong
    on FLEURS sentences joined across languages). Now:
    - `speech_regions()` splits the recording at pauses of `PART_PAUSE` (0.3 s; 0.2 s split inside
      sentences and caused false switches). `Transcriber.shares()` detects each stretch's language
      (first 8 s of it) padded to 10 s (`PIECE_FRAMES`) instead of 30 s: ~80 ms instead of ~300 ms
      on the RTX 3060, as accurate from 1.5 s of speech. Padded to 5 s, unpadded, or sliced out of
      one encoder pass over the whole recording, Whisper took nearly all Slovak for English;
      batching pieces saved nothing (the GPU is busy already).
    - `language_evidence()` turns a detection into clipped log-odds weighted by length, an English
      verdict on less than 2 s counting 0.4x (short Slovak is often heard as English, short English
      never as Slovak). `decide_languages()` is a two-state Viterbi with `SWITCH_COST` 0.75 per
      change: a stretch in the middle switches only on strong evidence, so a short English-seeming
      phrase inside Slovak stays Slovak. On the processor only the first, the last and the longest
      stretch are detected (`DETECTIONS`).
    - A part in another language than most of the recording is kept in it only if it is *written*
      better in it (`Worker._better_language`): decoded both ways (at most two passes for a whole
      unsure dictation; an unsure English pass of a part in a Slovak recording rejects it at once), its own
      language must be more confident by `SWITCH_MARGIN` (0.1 log-probability per token,
      `confidence()`) and say other words; otherwise it stays in the main language (log:
      `language part of 3.7 s: sk (sk -0.25, en -0.61 per token)`). Why: in the user's real
      dictation the detection put 3.7 s of Slovak at 100 % English even padded to 30 s, and the
      English pass made up "Give me a CachyOS to get some now" (the vocabulary as a guess). On
      FLEURS the right language was always the more confident on 1.5 s pieces (45/45); on whole
      sentences large-v3-turbo writes what it hears whatever the language token (both passes give
      the same words, so staying in the main language costs nothing).
    - The main language is checked too when it is English and a part's pass isn't sure of itself
      (`PART_ENGLISH_SURE`, -0.15 per token: Slovak was heard in the recording already, and "OK,
      now how it is. OK. Toto je ovele, ovele lepšie" came out at -0.26; FLEURS English parts
      -0.05 to -0.13, so the benchmark's passes stayed the same, 76). 2026-10-16: a Slovak dictation was split into
      7.7 s of Slovak and 9.8 s "English", and the longer English part, never checked, came out
      "Prepizhlas un tekst. Mislim, skorvo volnam čase". Neighbouring parts that end up in the same
      language are then transcribed again as one pass ("prepis hlasu na text. Myslím skôr vo voľnom
      čase", as with the menu set to Slovak; the parts alone gave "Prepis, hlas un tekst"). A part
      whose two passes gave the same words is in the language its words look like (`looks_slovak`):
      kept in the main language, an English part went into one Slovak pass with its neighbours,
      which translated it (FLEURS mixed 5 % -> 33 % wrong); kept apart, a Slovak sentence's end
      taken for English was cut off ("pretimesi úplne. Dokončil robotu."). A mostly Slovak
      recording isn't checked that way: the detection hardly ever takes English for Slovak, and its
      Slovak parts get their pass only once it is known which neighbours they are joined with (a
      pass per part, then one over the joined parts, made a 19 s dictation take 2.4 s instead of 1.8).
    - The same check runs on a whole dictation in auto mode that is all "English" when its pass is
      below `ENGLISH_SURE` (-0.3 per token; on the user's voice English came out at -0.02 to -0.23,
      Slovak in an English pass at -0.34 to -0.78) (`_final_text`): real Slovak came out translated, "I'm trying to give the
      2 check." (-0.80) for "Skúšam dať ten dvojček" (-0.31). Switched, it gets a normal Slovak pass.
    - Checked 2026-10-17: `tests/bench_mixed.py --quick` 5.4 % / 7.8 % at the same speed; 45 FLEURS
      sentences in auto mode unchanged; of the user's 80 recordings only the 4 broken ones changed,
      all fixed.
    - Without live typing, `_final_text` transcribes each part on its own (`_final_parts`; log:
      `languages: sk 0.0-7.9 s, en 7.9-15.2 s`); one part: one pass, as before. Stretches the
      previews already checked are reused (`Session.checked`, within 0.15 s).
    - Live typing (graphics card only): after the start, `_follow_language` checks each stretch that
      starts after a pause once it has `CHECK_AFTER` (1.5 s) of speech or has ended. Until then
      `Session.hold_from` keeps its words from being typed (safe mode). A stretch in the other
      language (confirmed by `_better_language` too) starts a new part in the middle of the pause
      before it: `Streamer.restart_at()` drops
      the untyped words from there and starts the window and the prompt there (`prompt_from`: a
      prompt in the other language pulls Whisper back into it); `Session.parts` records the
      switches. After release the same check runs on the tail, and held words are transcribed
      again with it. Instant mode just retypes; after release it compares `language_parts()` of
      the whole recording with the live parts and retypes all of it if they disagree.
    - Measured (`tests/bench_mixed.py`, FLEURS, RTX 3060): see README → Accuracy and speed.
      Single-language dictations of three FLEURS sentences show the same WER before and after;
      their WER includes Whisper sometimes dropping one of two sentences by different speakers
      (FLEURS), which happens with or without parts. `tests/unit_languages.py` covers the
      decisions, the parts and live switching with a stand-in model.
  - A tap (shorter than `Controller.TAP`) latches the dictation only while the menu's *Tap to start
    and stop* is on (`state.json` "tap", config `tap_to_toggle`); off, a short press is just a
    short hold.
  - The status pop-up (`TopBar.popup_mode()`: "large" = `big_panel`, else `state.json` "popup"
    auto/on/off, auto = small while the loaded model runs on the processor, `Transcriber.on_cpu`,
    also after a graphics card failed): the same panel process
    (`bigui.py panel`) at about 16 px and 26 em wide ("size": "small"). While the whole recording
    is transcribed, `Worker._final` sends `working` = {"since": time.time(), "expected": pace x
    seconds}; `Worker.pace` (seconds of work per second of audio, an average over dictations of 2 s
    or more) starts over with every model load. The panel redraws itself every 0.5 s from that
    (`bigui.progress_view`): seconds, a bar, *About N s left*, *Almost done…*, *Taking longer
    than usual…* (past 2 x expected + 5 s); without an estimate, a piece travels along the bar.
    Live-typed dictations send no count (only their tail is transcribed) (`tests/unit_popup.py`).
  - Start at login (menu, settings window, installers): `login_item()` picks the systemd unit's
    enable link (when `~/.config/systemd/user/dictate.service` exists), the XDG autostart entry,
    the LaunchAgent, or the Startup-folder shortcut (a copy of the Start menu's `Dictate.lnk`);
    `starts_at_login()` reads the system every time (also the desktop's `Hidden=` /
    `X-GNOME-Autostart-enabled=false` and Windows' StartupApproved switch), so it can't drift
    from what the system does. Switching never stops or starts the running copy
    (`tests/unit_login.py`).
  - Instant typing (`state.json` "instant", config `instant_typing`; needs a keyboard with
    `backspace()`, i.e. uinput or XTEST, so not yet Windows/macOS): every live pass renders the
    whole text (committed + pending words, `render_words`) and `Worker._show` deletes only the end
    that differs from `Session.shown`, then types the rest (`PasteItem.delete`, `.full`). It never
    deletes more than the dictation typed. No 3 s hold in auto mode; instead the language is
    re-checked until `Worker.AUTO_SETTLED` (6 s) of speech and a flip restarts the streamer, which
    retypes; after release the whole recording may overrule the language once more
    (`_final_instant`). Measured: first words 1.5 s (en) / 1.9 s (sk); characters taken back ~20
    per English and ~90 per Slovak sentence; final WER equal to the safe mode
    (`tests/bench_live.py --quick`, `tests/unit_instant.py`).
  - Short clips in auto mode (< `Worker.SHORT` = 2 s of speech, `speech_total`): an "en" verdict
    keeps the previous dictation's language if that wasn't English (whisper takes short Slovak for
    English, rarely the reverse). Vocabulary hints are left out below 1 s of speech.
  - **Long dictations** (`Transcriber.PIECE_LIMIT`, `_run_pieces`, `split_speech`): in one window
    Whisper leaves out whole sentences when it holds a lot of speech (`tests/bench_long.py`, 4 joined
    Slovak FLEURS sentences: 12.8 % wrong, 3 of 20 lost a sentence). A pass (not live typing, not on
    a processor) with more than 20 s of speech is cut at the recording's longest pauses into pieces
    of at most 20 s; each piece's speech is what `vad_filter` would keep (silences of 2 s and more
    out), and the pieces go to `BatchedInferencePipeline` with `clip_timestamps` (each clip decoded on
    its own, not merged into 30 s windows) as one batch; the segments' times are mapped back with
    faster-whisper's `SpeechTimestampsMap`. Cutting after the silences were taken out (where a long
    pause looks short) gave 8.7 % instead of 6.1 %; a 15 s limit gained nothing; timestamps or no VAD
    in one window didn't help either. 2026-10-21, after the user found Slovak worse "in all models":
    FLEURS one-shot and auto mode were the same as the 10-12 version for turbo, large-v3 and medium,
    the model files matched Hugging Face's checksums and the libraries hadn't changed since 10-02; the
    user's dictations are long (median 14-17 s, many 30-60 s).
    2026-11-02, on 50 of the user's own recordings: always cutting broke sentences at pauses for
    thought, which are as long as those between sentences (0.5-2.3 s; "Spraviš mi... Hru", 9 of 10
    dictations over 20 s changed). Now the whole pass stays unless a Slovak one (`Transcriber._recover_lost`)
    wrote under `LOST_RATE` characters per second of speech and pieces write `PIECE_GAIN` as many words:
    the user's 10 long ones read as with one pass, FLEURS long Slovak 10.7 % (always cut 10.2 %, never 17.5 %).
  - **`classic_transcription = true`** (off by default): auto mode as on 2026-10-04 — one detection of the
    whole recording (live: once, never changed), one pass with the vocabulary, no parts, no English check,
    no pieces. The user found the later checks slower and Slovak no better on their voice; checked equal to
    56ec07d: FLEURS 151/151 identical texts, final pass 0.92 s against 0.90 s (noise), 4/4 own recordings.
    2026-11-02, one exception: Slovak taken for English came out Polish ("Czemu się inaczej winujesz?",
    FLEURS "To kto z powodu mało wszystko"), so classic mode keeps the English check of `_final_text`:
    `unsure_english()` (under `ENGLISH_SURE`, or letters English doesn't have) -> `_better_language` with
    the English pass reused: one more pass, only then. The user's 60 recordings: real English -0.07 to
    -0.28 per token, the three taken for English -0.42 to -0.78.
  - **Clipboard kept in all formats (X11)**: the user lost what they had copied whenever it wasn't plain
    text (only UTF8_STRING was saved; 37 of 562 dictations restored nothing, formatted text and copied
    files came back as text) and the middle-click selection never came back. Now `Paster.prepare()`
    starts `SelectionOwner.snapshot()` as the dictation ends (`Controller._finish`), while it is
    transcribed: every target of CLIPBOARD and PRIMARY but `META` and, of images, only one (PNG), most
    used first (`FIRST`), within 1.5 s and 64 MB; `restore()` owns each selection still holding our text
    again with those formats, sending big ones in parts (ICCCM INCR, `_send` / `_send_next`). Bridged
    (XWayland) stays text only. A 3 MB image: 14 ms to save, 14 ms to paste back
    (`tests/x11_clipboard.py`, on SECONDARY: the user's clipboard isn't touched). Note the X thread's
    `threading.Thread._name`: the atom-name helper is `_atom_name`.
  - **Transcription in the menu** (2026-11-03, the user's wish): classic is the default
    (`DEFAULTS["classic_transcription"] = True`) and a menu choice like the others: `UiState` key
    `classic` (starting value: the setting), tray submenu 45 (450 Classic, 451 Newer), settings-window rows
    `mode:classic` / `mode:newer` (web settings radio group `mode`). `transcription_follows_menu()` keeps
    `cfg.classic_transcription` (what Transcriber and Worker read) equal to the choice, also when the
    settings window saves it. Tests of the newer way set `cfg.classic_transcription = False` themselves.
  - **`classic-mode.sh`** sets `classic_transcription = true` and `vocabulary_languages = ["en"]` on the
    user's other computers (two Linux, an Intel Mac on Monterey: plain POSIX sh, tested with dash and bash):
    edits config.toml with the app's Python (tomllib check that only those two change, a backup), updates
    through `update.py` (or, before the updater existed, the newest installer from the GitHub ZIP), and
    restarts with `update.restart_dictation` + `wait_ready`. `--undo`, `--dry-run`, `--no-update`.
  - **`vocabulary_languages`** (default `["en", "sk"]`): passes in other languages get no vocabulary hint.
    The user's English words pulled Slovak towards English spelling ("transkryptov", "ďalšimi", "tuná" left
    out); with `["en"]` FLEURS Slovak 13.8 -> 12.3 % (14 clips better, 6 worse), English texts identical
    (51/51), no change in speed (paired, best of 2: +10 ms Slovak, +37 ms for the unchanged English = noise).
  - Bigger models: large-v3 and large-v2 are offered; on FLEURS neither beats large-v3-turbo for
    both languages (v3: 3.9 % / 6.6 %, v2: 3.2 % / 10.2 %, both ~1.5x slower). large-v3 leaves out
    and makes up sentences in long Slovak dictations (18.5-20 %, in pieces 12-13 %; turbo 6 %).
  - Other speech models were tried and taken out again: KInIT's Slovak Whisper fine-tunes and
    Qwen3-ASR for English (bc74d12..826bacb, 2026-10-08). They did better on FLEURS, but in the
    user's own dictation plain large-v3-turbo was faster and made fewer mistakes, so 2026-10-12 the
    program went back to Whisper models only. Don't bring them back without asking the user.
  - No vocabulary hints on windows shorter than 2 s (Whisper echoes them).
  - Earlier, simpler variants were clearly worse (Slovak WER 15.9 %, invented words). Re-run
    `tests/bench_live.py` after any change.
- **Parakeet, Canary and the language detector** (`cppmodels.py`, 2026-12-01, the user's wish after
  trying Handy): transcribe.cpp (`transcribe-cpp` from PyPI, 0.5.2: CPU + Vulkan on Linux and Windows,
  Metal on Apple silicon, CPU on Intel Macs; CUDA is "planned" upstream) runs the same GGUF files Handy
  downloads (`models.GGUF`: repository, revision, file, size and sha256 pinned from Handy's catalog;
  `models.download` checks the checksum). `Transcriber.kind` is "whisper", "parakeet" or "canary";
  `run()` dispatches (`_run_cpp`: over 40 s cut at the longest pauses into pieces of at most 30 s, as
  Handy does) and returns faster-whisper-like segments (`cppmodels.segments_of`).
  - Parakeet (`writes_language`): no language is decided; the Worker skips detection (`auto` is False
    for it) and takes the text's language from `looks_slovak` (`Worker.written_in`) for fillers and
    spelling fixes. Mixed English/Slovak dictations come out in one pass (FLEURS pairs: Ultra 4.7 %,
    v3 7.2 %; Whisper or Canary with one language 55-57 %). It can't translate. Word and token times
    (`timestamps="token"`): live and instant typing work. `vocabulary` is phrase boosting there (an
    Aho-Corasick bonus on a term the model started; it can't invent a word). Slips lean Czech.
  - Canary (`models.needs_language`): told the wrong language it translates fluently, so it always
    uses the detector; no word times in this port, so `types_live` is False (no live passes, the
    menu greys *Type while speaking*); no vocabulary; translation both ways (`cfg.translate`, the
    menu's Translate; Whisper does into English with `task="translate"`). In the newer transcription
    its parts go in the detector's languages: `_better_language` (confidence) is Whisper-only.
  - The detector (`models.DETECTOR`, VoxLingua107 ECAPA, 45 MB, CPU, ~20-40 ms) decides auto mode for
    Whisper too while the menu's "Auto-detect with the language detector" is on (the default, the
    user's choice): `detect()` hears `speech_only()` (VAD, at most 30 s), `shares()` a stretch itself.
    FLEURS: 42/45 at 1 s of speech, 43/45 at 1.5 s, 45/45 from 2 s (Whisper: 25/30 at 1 s). Missing or
    broken: Whisper's own. ModelSwitch downloads it when needed; the installers always do.
  - Sound-alikes need Whisper's forced alignment: skipped for Parakeet and Canary.
  - GPU: `gpu_for(name)` per engine (`gpu_whisper`: CT2 CUDA/ROCm; `gpu_cpp`: `cppmodels.gpus()`, Vulkan
    or Metal devices, discrete first, llvmpipe ignored). Vulkan speed on the user's RTX 3060 and RX 6700
    XT is not measured yet; CPU numbers are in "Choosing a model".
  - `tests/unit_engines.py` (stand-in sessions and engine; a real pass on noise when a Parakeet model is
    installed); `tests/bench_asr.py parakeet-ultra --cpu` works as for Whisper. `tests/bench_live.py
    parakeet-ultra --cpu --quick` on the 4-core Xeon: first words 1.8 s en / 3.3 s sk (instant 1.3 / 2.0 s),
    96-100 % typed before release, live WER = one-shot (1.3 % / 4.5 %), auto mode as fast (0/12 wrong).
    `tests/e2e_x11.py` takes E2E_MODEL and E2E_LIVE=1: Parakeet Ultra, Canary and turbo 0/32 word errors.
- **Menu features of 2026-12-01** (each switchable, as the user asked; `tests/unit_comfort.py`):
  - *Microphone*: `MICROPHONES` (pw-dump's Audio/Source nodes, pactl's sources without monitors,
    PortAudio's inputs of the default host API), read in the background at most every 5 s; the
    recorder gets `--target`/`--device`/a PortAudio index; a chosen one that isn't connected records
    from the default (`Microphones.usable`). *Show the microphone level*: `Recorder.level()` (RMS of
    the last 0.1 s, -55..0 dBFS) sent by the controller's tick at most every 0.1 s
    (`TopBar.show_level`) as the panel's "bar" while listening.
  - *Esc cancels*: `arm_escape(on)` on the key's thread while a dictation records: X11 grabs plain Esc
    on the root window (woken through a pipe), Windows' hook and macOS's tap swallow it; not on
    Wayland (binding Esc in the portal would take it from every app): `dictate.py --cancel` there.
  - *Last dictation* / *Recent dictations*: `Worker.recent` (5, memory only, never logged) and
    `Worker.last` (the audio); *Try it with* loads a second `Transcriber` beside the running one for one
    pass (`_retry`, on the worker thread), then frees it; the text goes on the clipboard
    (`PasteItem.copy_only`) and into the recent list.
  - *Free memory when not dictating* (`unload_after_minutes`): `Worker._unload_due`/`_unload` free the
    model; the next `begin()` asks for it again while the recording goes on.
  - *Compare models on your voice*: the switch keeps up to 200 recordings (`KEEP_FOR_COMPARISON`);
    `dictate.py --compare` (`compare.py`, low priority) runs every installed model on them and opens
    `APP_DIR/comparison.html` (texts side by side, recordings playable, click the best, the page counts).
- **Handy's "beep but no text"** (the user's experience with it): Handy drops non-speech frames while
  recording (Silero at 0.3), opens the microphone per press, and restores the clipboard after a fixed
  delay (its #502, #1165, #1899). Dictate keeps the whole recording, beeps only on the first audio,
  and on X11 knows when the app took the text: keep it that way.
- **Vocabulary and spelling fixes.** `vocabulary` goes to every pass as faster-whisper `hotwords` (a
  prompt), so Whisper also writes those words for similar sounds: on the user's recordings
  "CachyOS" took "kešu" (Slovak cashew) and "cashew nuts" ("Cachy Orešky", "CachyOS nuts").
  Without CachyOS in it, "cashew" stayed itself and a spoken "CachyOS" came out "Cashew OS", which
  `replacements` (`fix_spelling()`: whole words, any capitals, a space also matching a hyphen or
  nothing, longest first, a capital at a sentence start; `[replacements.sk]` only in Slovak text)
  turns into CachyOS. It runs in `clean_text` and on each piece `LiveText.add` types (a phrase
  split over two typed pieces isn't fixed). Put look-alike words there, not in `vocabulary`.
- **Sound-alikes** (`sound_alikes`, `Transcriber.prefer_alikes`): a word the user says next to a
  common one that sounds close. "Krea" (in the vocabulary) still came out "Korea"; no hint, prompt
  or sentence changed that, and a spelling fix would take the country too. Where the final text has
  the written word, the segment's text is scored against its audio with each word (CTranslate2's
  `align()` text-token probabilities, the vocabulary as the prompt, the language token of what the
  sentence looks like; ~0.3 s, mostly the 30 s encoder pass, only when the word is there), and the
  alike is typed unless the written word is more probable by `ALIKE_MARGIN` (3.0 of the segment's
  log-probability). A sentence describing Krea in the scoring prompt lowered both words' gaps
  alike (it would have taken "Korea has really good food"), so it isn't used. The user's voice: "Korea" said led by 3.6-10.5, "Krea" said and written Korea
  by 2.3-2.6 (and 5-6 in two earlier takes, which stay wrong). Called by `_final_text` and
  `_final_parts`, not by live typing.
- **Recordings to test on** (`keep_recordings = N` in config.toml, default 0): `Worker._final` keeps
  the last N dictations as 16 kHz WAV files in `APP_DIR/recordings` (mode 0700; the name says the
  mode, the language decided and the length), deleting older ones. Only with the user's consent;
  switch it off and delete them when the tests are done. Run them through `Transcriber` like the
  FLEURS files, at low priority and after asking (the user notices GPU load while working).
- **Updates** (`update.py`, standard library only): *Check for updates* asks GitHub's API for main's
  newest commit and the git blob SHA-1 of its root files, and compares them with the installed
  program files (`PROGRAM`: what the installers copy), so it works however the program was
  installed (git, ZIP, an earlier update); files that differ count as older. *Install the update*
  runs `update.py --run SHA DATE` as a process of its own: from inside the systemd service
  (`/proc/self/cgroup`) through `systemd-run --user --unit=dictate-update`, since the installer's
  `systemctl --user restart` ends every process in the service; elsewhere detached (its name
  isn't matched by the installers' `pkill -f …dictate.py` or install.ps1's stop filter). It
  downloads `codeload.github.com/…/zip/SHA`, refuses paths outside its folder, backs up the
  program files (and the unit) to `previous/`, and runs that version's installer with
  `DICTATE_KEEP=keep` and the saved interface language, without a terminal. Success = a dictation
  with another pid reports a loaded model in `dictate-status.json` and is still there 5 s later
  (`READY_LIMIT` 300 s); otherwise the previous files come back (files the update added go) and
  dictation is restarted the installer's way. The outcome goes to `update-result.json`, which
  the running dictation's `StateWatcher` picks up and announces (the new version starts before
  the update knows it worked). It mustn't import the program's packages: on Windows the
  installer has to replace their files. The venv itself isn't rolled back. GitHub's API allows
  60 checks an hour per address. CI updates the Windows and macOS installs to the version under
  test (`update.py --run $GITHUB_SHA`); `tests/unit_update.py` stands in for GitHub on 127.0.0.1.
  The Linux/systemd path was tested live on the CachyOS PC (2026-10-07): the tray's clicks sent
  over D-Bus (dbusmenu `Event` 34, then 35) ran the update in `dictate-update.service`, which
  outlived the service's restart; new version ready 11 s after the click.
- **Interface language** (`i18n.py`): English is the source; `t("Sounds")` looks it up in `SK` while
  `state.json` "ui_language" is "sk". Values go in through placeholders (`t("Hold {key} to dictate",
  key=…)`, positional-only, so a placeholder may be called `text`), never f-strings: the table
  couldn't match them. Texts reaching `t()` through a variable (model descriptions, colour names,
  clipboard reasons, `LOGIN_KINDS`) are listed in `tests/unit_i18n.py`, which checks that every
  text has a translation with the same placeholders and none is left over. Logs stay English: a
  reason like "the screen is locked" is kept in English and translated where it is shown.
  install.sh's lines are `L 'English' 'Slovak'` (printf `%s` for values); install.ps1 stays ASCII
  for Windows PowerShell 5, so its Slovak is written as `\u` escapes that `L` decodes (values
  through `-f`); the test compares both with the table. The menu's *Menu language · Jazyk ponúk*
  submenu and heading are in both languages on purpose.
- **Settings for screen readers** (`websettings.py`): `bigui.SettingsModel` holds the rows and the
  actions of the settings window without Tk; `bigui.Settings` draws them as Tk pictures, and the
  web page renders the same rows as HTML (radio groups by id prefix, named from `state()`'s
  "groups"). The page's script redraws only when the rows' ids change and otherwise updates in
  place, so the focus and the screen reader's place stay. Requests must carry the right
  `Host: 127.0.0.1:<port>` (DNS rebinding), the random token in the path, and for changes
  `Content-Type: application/json` (other sites can't send that without a preflight); a CSP nonce
  allows only the page's own script and style. It writes `RUNTIME_DIR/dictate-web.json` (a second
  start reopens the running page) and ends 30 s after the last request (the page asks every
  second). `screen_reader_on()` (AT-SPI's `ScreenReaderEnabled` on Linux, `SPI_GETSCREENREADER`,
  `NSWorkspace.isVoiceOverEnabled`) makes `bigui.py settings` open the page instead
  (`tests/unit_websettings.py`).
- **Touchpads in the settings window:** Tk 9 on macOS reports two-finger scrolling as
  `<TouchpadScroll>` (dx and dy packed into one number, `touchpad_dy`), not `<MouseWheel>`. Tk 8.6
  on macOS sends a touchpad as many `<MouseWheel>` events of a line or two each; `wheel_pixels`
  scrolls by the delta (a third of the window per event made a swipe fly past everything).
- **AMD (ROCm):**
  - CTranslate2's ROCm build isn't on PyPI. install.sh and install.ps1 extract it from the
    release zip (checksums pinned; update them with the version in requirements.txt), and install
    AMD's ROCm 7 runtime wheels (`rocm-sdk-core`, `rocm-sdk-libraries`, `rocm-sdk-device-<gfx>`)
    from repo.amd.com/rocm/whl-multi-arch. ROCm 10 (stable.repo.amd.com/rocm/whl-next) changes the
    SONAMEs, so it needs a CTranslate2 built against it.
  - The Linux build links `libamdhip64.so.7`, `libhipblas.so.3` and `libhiprand.so.1` directly, so
    `preload_gpu_libraries()` must run before anything imports ctranslate2 or faster_whisper.
  - Its kernels cover gfx1030, gfx1100-1102, gfx1150/1151 and gfx1200/1201. On Linux, other RDNA2
    cards (RX 6700 XT = gfx1031) run the gfx1030 code under `HSA_OVERRIDE_GFX_VERSION=10.3.0`,
    which dictate.py derives from the installed `rocm-sdk-device-gfx*` package.
  - CTranslate2's default allocator (`hipMallocAsync`) hung forever in the first allocation on an
    RX 6700 XT (ROCm 7.14.1, kernel 6.12; `AMD_LOG_LEVEL=3` stops at "VMEM alloc: pool"), so
    dictate.py sets `CT2_CUDA_ALLOCATOR=cub_caching`.
  - That allocator is per thread: a GPU `StorageView` kept past its model segfaults at
    interpreter exit. Keep GPU tensors inside the model's lifetime in test scripts.
  - RX 6700 XT, LMDE 7: one-shot WER en 3.9 % / sk 5.9 %, 0.40 s / 0.48 s per sentence,
    auto-detect 15/15 and 30/30; release -> typed about 0.8 s with live typing.
- **Hangs.** `Watchdog` restarts the program (`os.execv`, same PID; a new process on Windows) when
  one model pass runs longer than 30 s plus a quarter of its audio, after dumping all thread
  stacks to the log (at most once per 10 minutes). A hang was seen once on ROCm (04:36,
  2026-10-03), cause unknown; a candidate is faster-whisper's seek loop, which doesn't advance
  when the model emits two timestamps at 0.00 and the segment has no words. Read the stacks before
  changing anything.
- **Packaging pitfalls already solved:**
  - A private uv Python, so a system Python upgrade can't break the venv (3.14; 3.12 on macOS).
  - ctranslate2 4.8.2 only needs `libcublas.so.12` (`cublas64_12.dll`); it comes from pip and is
    preloaded with ctypes. CPU-only machines don't get the CUDA wheels.
  - Models are pre-downloaded with `snapshot_download` and loaded from local folders with
    `HF_HUB_OFFLINE=1` (faster-whisper's own downloader breaks with newer huggingface-hub).
    `--setup` and `--download` switch it off for themselves.
  - `av<19` is pinned.
  - `XDG_CACHE_HOME` is redirected because onnxruntime would write into `~/.cache`.
  - `OPENBLAS_NUM_THREADS=1` is set before numpy is imported (top of dictate.py): numpy's OpenBLAS
    started a thread per core for each matrix product (the model's input features) and left them
    spinning, so dictating kept 3 of 12 cores busy for nothing (2026-10-21: the service had used
    1 h 50 min of processor time in 7 h 50 min, 3 s per second of dictation; a 19 s dictation's
    previews 60 s -> 17 s, its final pass 3.3 s -> 0.6 s, equally fast).
  - `pw-record` and `pw-play` run with `LC_ALL=C` because they parse numbers with the locale.
  - Windows and macOS record through PortAudio (sounddevice); a device that can't do 16 kHz is
    resampled block by block (`tests/unit_audio.py`), and the device list is re-read after each
    recording so a headset plugged in later becomes the default.
- **Test-harness pitfalls:**
  - `timeout` without `--foreground` stops interactive children.
  - A harness that owns the clipboard overwrites the user's clipboard. Save and restore it.
  - Point every OS's folders at a temporary one: XDG variables on Linux, `LOCALAPPDATA` on
    Windows, `HOME` on macOS. Redirecting only the XDG ones let a test rewrite the real
    `state.json` on Windows.
  - `e2e_desktop.py` replaces sounddevice with a stand-in module through `PYTHONPATH`; it plays
    FLEURS files in real time.
  - Pillow deprecates `Image.getdata()`: count pixels with numpy.
  - Arch/CachyOS has no Xvfb installed: fetch `xorg-server-xvfb` for the installed xorg-server
    version from an Arch mirror into a scratch folder (check its sha256 against the mirror's
    `extra.db`) and point `XVFB=` at it; no root needed. On CachyOS, `x11_paste.py`'s four paste
    checks fail with that Xvfb (also for older commits); they pass on GitHub's Ubuntu.
  - install.ps1 can be parsed on Linux with PowerShell's tarball
    (`[System.Management.Automation.Language.Parser]::ParseFile`); set
    `POWERSHELL_TELEMETRY_OPTOUT=1` and point `XDG_CACHE_HOME`/`XDG_DATA_HOME` elsewhere, or it
    writes `~/.cache/powershell` and `~/.local/share/powershell`.
  - The settings page's script can be tested in headless Chrome (`--headless=new --dump-dom
    --virtual-time-budget=…`) with `HOME` and `--user-data-dir` in a scratch folder.
  - GitHub's runners have no microphone and no GPU. A workflow can be started by hand only from
    the default branch: to test another branch before it is merged, add a temporary `push`
    trigger for it (and `[skip ci]` in a commit message pushes without a run).
