"""Large-text mode for dictate (for low vision): a big status panel while you dictate, and a big
settings window. Both are Tk windows whose text Pillow draws, at any size, smooth and in a
high-contrast colour scheme (the private Python's Tk on Linux has no smooth fonts of its own).
Each runs as its own process:

    python bigui.py panel      started by dictate; reads one JSON object per line on stdin
    python bigui.py settings   the settings window; it changes state.json, which dictate watches

All timing uses timers (Tk's after), never screen frames.
"""
from __future__ import annotations

import base64
import functools
import io
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

import i18n
from i18n import t

HERE = Path(__file__).resolve().parent
WINDOWS, MACOS = sys.platform == "win32", sys.platform == "darwin"
SCHEMES = {  # name: (text, background, accent for the recording dot and problems)
    "yellow-on-black": ("#ffff00", "#000000", "#ff6060"),
    "white-on-black": ("#ffffff", "#000000", "#ff6060"),
    "black-on-white": ("#000000", "#ffffff", "#c00000"),
    "black-on-yellow": ("#000000", "#ffff00", "#b00000"),
}
SCHEME_LABELS = {"yellow-on-black": "Yellow on black", "white-on-black": "White on black",
                 "black-on-white": "Black on white", "black-on-yellow": "Black on yellow"}
SCALES = (1.0, 1.5, 2.0, 2.5, 3.0)
BASE_PX = 22  # text height at size 1x (the panel uses 1.25 times this)


def dpi_aware() -> None:
    """Windows: draw at the screen's real resolution instead of being scaled up blurry."""
    if WINDOWS:
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            pass


def font_file() -> str | None:
    """A bold system font that has every Slovak letter."""
    if WINDOWS:
        fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
        candidates = [fonts / "segoeuib.ttf", fonts / "arialbd.ttf"]
    elif MACOS:
        candidates = [Path("/System/Library/Fonts/Supplemental/Arial Bold.ttf"), Path("/Library/Fonts/Arial Bold.ttf"),
                      Path("/System/Library/Fonts/Helvetica.ttc")]
    else:
        candidates = []
        if shutil.which("fc-match"):
            out = subprocess.run(["fc-match", "-f", "%{file}", "sans-serif:bold"], capture_output=True, text=True)
            candidates.append(Path(out.stdout.strip()))
        candidates += [Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
                       Path("/usr/share/fonts/dejavu-sans-fonts/DejaVuSans-Bold.ttf"),
                       Path("/usr/share/fonts/TTF/DejaVuSans-Bold.ttf")]
    return next((str(p) for p in candidates if p.is_file()), None)


@functools.cache
def font(px: int):
    path = font_file()
    try:
        return ImageFont.truetype(path, px) if path else ImageFont.load_default(size=px)
    except OSError:
        return ImageFont.load_default(size=px)


def wrap(text: str, f, width: int) -> list[str]:
    """Split text into lines no wider than width; a word longer than a line (a web address) is cut."""
    lines, line = [], ""
    for word in text.split():
        candidate = f"{line} {word}".strip()
        if line and f.getlength(candidate) > width:
            lines.append(line)
            candidate = word
        while f.getlength(candidate) > width and len(candidate) > 1:  # one huge word
            cut = len(candidate)
            while cut > 1 and f.getlength(candidate[:cut]) > width:
                cut -= 1
            lines.append(candidate[:cut])
            candidate = candidate[cut:]
        line = candidate
    if line:
        lines.append(line)
    return lines


def _photo_imagetk(image: Image.Image):
    from PIL import ImageTk
    return ImageTk.PhotoImage(image)


def _photo_ppm(image: Image.Image) -> tk.PhotoImage:
    buf = io.BytesIO()
    image.save(buf, "PPM")
    return tk.PhotoImage(data=buf.getvalue(), format="ppm")


def _photo_png(image: Image.Image) -> tk.PhotoImage:
    buf = io.BytesIO()
    image.save(buf, "PNG", compress_level=1)
    return tk.PhotoImage(data=base64.b64encode(buf.getvalue()))


# How pictures reach Tk, fastest first: Pillow copies the pixels straight in (0.2 ms for a settings
# row), raw PPM data (0.6 ms), PNG (1.2 ms, but every Tk reads it). One that fails here (a Tk that
# Pillow wasn't built for) is dropped for good.
PHOTO_WAYS = [_photo_imagetk, _photo_ppm, _photo_png]


def photo(image: Image.Image):
    while len(PHOTO_WAYS) > 1:
        try:
            return PHOTO_WAYS[0](image)
        except Exception:
            del PHOTO_WAYS[0]
    return PHOTO_WAYS[0](image)


def draw_mark(draw: ImageDraw.ImageDraw, mark: str, x: int, y: int, size: int, colour: str, bg: str) -> None:
    """A choice's mark as a shape, so it shows in every font (many lack ● ○ ☑ ☐ ▸ ✓): "radio:on" a
    filled ring, "radio:off" an empty one, "check:on" a ticked box, "check:off" an empty box,
    "dot" a filled circle, "tick" a tick, "" a pointer (a plain button)."""
    w = max(2, size // 8)
    box = (x, y, x + size, y + size)
    if mark.startswith("radio"):
        draw.ellipse(box, outline=colour, width=w)
        if mark.endswith(":on"):
            inset = size // 4
            draw.ellipse((x + inset, y + inset, x + size - inset, y + size - inset), fill=colour)
    elif mark.startswith("check"):
        draw.rectangle(box, outline=colour, width=w)
        if mark.endswith(":on"):
            draw_mark(draw, "tick", x + size // 6, y + size // 6, size * 2 // 3, colour, bg)
    elif mark == "dot":
        draw.ellipse(box, fill=colour)
    elif mark == "tick":
        draw.line([(x, y + size * 0.55), (x + size * 0.38, y + size * 0.9), (x + size, y + size * 0.1)],
                  fill=colour, width=max(2, size // 5), joint="curve")
    else:
        draw.polygon([(x + size * 0.2, y + size * 0.1), (x + size * 0.9, y + size / 2), (x + size * 0.2, y + size * 0.9)],
                     fill=colour)


def text_image(lines: list[tuple[str, str]], width: int, px: int, bg: str, pad: int,
               mark: str | None = None) -> Image.Image:
    """Lines of (text, colour) drawn left-aligned on a width x (as needed) image; with a mark, it is
    drawn before the first line (and every line is indented past it)."""
    f = font(px)
    step = int(px * 1.3)
    image = Image.new("RGB", (width, pad * 2 + step * max(1, len(lines))), bg)
    draw = ImageDraw.Draw(image)
    indent = mark_width(px) if mark is not None else 0
    for i, (text, colour) in enumerate(lines):
        draw.text((pad + indent, pad + i * step), text, font=f, fill=colour)
    if mark is not None and lines:
        size = int(px * 0.75)
        ascent = f.getbbox("Hx")
        draw_mark(draw, mark, pad, pad + (ascent[1] + ascent[3]) // 2 - size // 2, size, lines[0][1], bg)
    return image


def framed(image: Image.Image, border: int, colour: str) -> Image.Image:
    """The image inside a frame border pixels wide."""
    out = Image.new("RGB", (image.width + 2 * border, image.height + 2 * border), colour)
    out.paste(image, (border, border))
    return out


def mark_width(px: int) -> int:
    """The room a mark takes before the text."""
    return int(px * 1.2)


_monitor: tuple[float, tuple[int, int, int, int]] | None = None


def primary_monitor(root: tk.Tk) -> tuple[int, int, int, int]:
    """x, y, width, height of the primary monitor's usable area (above the Windows taskbar and the
    macOS Dock), asked again every few seconds (a monitor can be plugged in or out)."""
    global _monitor
    now = time.monotonic()
    if _monitor is None or now - _monitor[0] > 5:
        _monitor = (now, _find_primary_monitor(root))
    return _monitor[1]


def _find_primary_monitor(root: tk.Tk) -> tuple[int, int, int, int]:
    if WINDOWS:
        try:
            import ctypes
            from ctypes import wintypes

            class MONITORINFO(ctypes.Structure):
                _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT), ("rcWork", wintypes.RECT),
                            ("dwFlags", wintypes.DWORD)]
            user32 = ctypes.windll.user32
            user32.MonitorFromPoint.restype = ctypes.c_void_p
            user32.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
            user32.GetMonitorInfoW.argtypes = [ctypes.c_void_p, ctypes.POINTER(MONITORINFO)]
            info = MONITORINFO(cbSize=ctypes.sizeof(MONITORINFO))
            user32.GetMonitorInfoW(user32.MonitorFromPoint(wintypes.POINT(0, 0), 1), ctypes.byref(info))
            r = info.rcWork
            return r.left, r.top, r.right - r.left, r.bottom - r.top
        except Exception:
            pass
    elif MACOS:
        try:
            from AppKit import NSScreen
            screen = NSScreen.screens()[0]  # the one with the menu bar
            full, usable = screen.frame(), screen.visibleFrame()  # (AppKit counts y from the bottom)
            top = full.size.height - (usable.origin.y + usable.size.height)
            return int(usable.origin.x), int(top), int(usable.size.width), int(usable.size.height)
        except Exception:
            pass
    else:
        try:
            from Xlib import display
            d = display.Display()
            monitors = d.screen().root.xrandr_get_monitors().monitors
            m = next((m for m in monitors if m.primary), monitors[0])
            d.close()
            return m.x, m.y, m.width_in_pixels, m.height_in_pixels
        except Exception:
            pass
    return 0, 0, root.winfo_screenwidth(), root.winfo_screenheight()


# --- the status panel ------------------------------------------------------------------------
def panel_image(msg: dict, width: int, px: int) -> Image.Image:
    """The panel's picture for a message: the title (with its mark), a note, then the last lines of
    what was heard (three, or two in the small pop-up), and a progress bar, in a frame. width and px
    (the text height) are in pixels."""
    fg, bg, accent = SCHEMES.get(msg.get("colors"), SCHEMES["yellow-on-black"])
    pad = px // 2
    f = font(px)
    room = width - 2 * pad - (mark_width(px) if msg.get("mark") else 0)
    lines = [(line, accent if msg.get("accent") else fg) for line in wrap(msg.get("title", ""), f, room)]
    lines += [(line, fg) for line in wrap(msg.get("note", ""), f, room)]
    words = wrap(msg.get("text", ""), f, room)
    keep = 2 if msg.get("size") == "small" else 3
    if len(words) > keep:  # the last lines: what was just said
        words = ["…" + words[-keep]] + words[1 - keep:]
    lines += [(line, fg) for line in words]
    image = text_image(lines, width, px, bg, pad, msg.get("mark"))
    if "bar" in msg or "bar_phase" in msg:
        image = with_bar(image, msg, pad, px, fg, bg)
    return framed(image, max(2, px // 8), fg)


def with_bar(image: Image.Image, msg: dict, pad: int, px: int, fg: str, bg: str) -> Image.Image:
    """The image with a progress bar under it: filled to msg["bar"] (0-1), or, while nobody knows how
    long it takes, a piece that travels along it (msg["bar_phase"], 0-1), so it visibly keeps going."""
    height = max(6, px // 3)
    out = Image.new("RGB", (image.width, image.height + height + pad // 2), bg)
    out.paste(image, (0, 0))
    draw = ImageDraw.Draw(out)
    x0, x1, y0 = pad, image.width - pad, image.height - pad // 2
    draw.rectangle((x0, y0, x1, y0 + height), outline=fg, width=max(1, height // 4))
    if "bar" in msg:
        draw.rectangle((x0, y0, x0 + int((x1 - x0) * max(0.0, min(1.0, float(msg["bar"])))), y0 + height), fill=fg)
    else:
        piece = (x1 - x0) // 4
        phase = float(msg["bar_phase"]) % 1.0
        start = x0 + int((x1 - x0 - piece) * (1 - abs(1 - 2 * phase)))  # there and back
        draw.rectangle((start, y0, start + piece, y0 + height), fill=fg)
    return out


def progress_view(msg: dict, now: float) -> dict:
    """A message with "working" ({"since": time.time(), "expected": seconds or None}) as it looks at
    this moment: the seconds so far after the title, and a bar filled against the expected time, or a
    travelling piece before there is an estimate (the first dictation after the model loaded)."""
    work = msg.get("working")
    if not work:
        return msg
    i18n.set_language(msg.get("lang", "en"))
    elapsed = max(0.0, now - float(work.get("since", now)))
    expected = work.get("expected")
    out = dict(msg, title=f"{msg.get('title', '')}  {int(elapsed)} s")
    if expected and expected > 0:
        left = expected - elapsed
        out["bar"] = min(0.97, elapsed / expected)
        out["note"] = (t("About {seconds} s left", seconds=max(1, round(left))) if left >= 1
                       else t("Almost done…") if elapsed < 2 * expected + 5 else t("Taking longer than usual…"))
    else:
        out["bar_phase"] = (elapsed / 3.0) % 1.0
    return out


def panel_px(msg: dict, dpi_scale: float) -> int:
    """The text height in pixels: the small pop-up at about the size of the desktop's own text, the
    big panel at the chosen size (1-3 times)."""
    if msg.get("size") == "small":
        return int(BASE_PX * 0.75 * dpi_scale)
    return int(BASE_PX * 1.25 * float(msg.get("scale", 2.0)) * dpi_scale)


def panel_width(msg: dict, screen_width: float, px: int) -> int:
    return int(min(screen_width * 0.8, px * 26) if msg.get("size") == "small" else screen_width * 0.8)


class Panel:
    """A large always-on-top strip that never takes the keyboard focus (Linux and Windows; macOS:
    MacPanel). Messages, one JSON object per line:
    {"show": true, "title": "Listening — EN", "mark": "dot", "text": "words heard so far", "accent": true,
     "hide_after": 3, "scale": 2.0, "colors": "yellow-on-black", "position": "bottom"} or {"show": false}."""

    def __init__(self):
        dpi_aware()
        self.root = root = tk.Tk()
        root.withdraw()
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        self.label = tk.Label(root, bd=0, highlightthickness=0)
        self.label.pack()
        self.image = None
        self.mapped = False
        self.hide_job = None
        self.current: dict | None = None  # the message shown (redrawn every half second while it counts)
        self.tick_job = None
        self.messages: queue.Queue = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()
        if WINDOWS:  # mapped once, now and off-screen, then only moved: a Tk window activates when shown
            root.geometry("1x1+-32000+-32000")
            windows_no_activate(root)
            self.mapped = True
        root.after(50, self._poll)

    def _read(self):
        for line in sys.stdin:
            try:
                self.messages.put(json.loads(line))
            except ValueError:
                pass
        self.messages.put(None)  # dictate has ended

    def _poll(self):
        try:
            while True:
                msg = self.messages.get_nowait()
                if msg is None:
                    self.root.destroy()
                    return
                try:
                    self.apply(msg)
                except Exception as e:  # one bad message must not stop the panel
                    print(f"panel: {e!r}", file=sys.stderr)
        except queue.Empty:
            pass
        self.root.after(50, self._poll)

    def apply(self, msg: dict) -> None:
        for job in (self.hide_job, self.tick_job):
            if job:
                self.root.after_cancel(job)
        self.hide_job = self.tick_job = None
        if not msg.get("show"):
            self.current = None
            self.hide()
            return
        self.current = msg
        self.draw()
        if msg.get("hide_after"):
            self.hide_job = self.root.after(int(float(msg["hide_after"]) * 1000), self.hide)

    def draw(self) -> None:
        msg = progress_view(self.current, time.time())
        x0, y0, sw, sh = primary_monitor(self.root)
        px = panel_px(msg, self.root.winfo_fpixels("1i") / 96)
        framed = panel_image(msg, panel_width(msg, sw, px), px)
        self.image = photo(framed)
        self.label.configure(image=self.image)
        x = x0 + (sw - framed.width) // 2
        y = y0 + (sh - framed.height - sh // 20 if msg.get("position", "bottom") == "bottom" else sh // 20)
        self.show(x, y, framed.width, framed.height)
        if self.current.get("working"):
            self.tick_job = self.root.after(500, self.draw)

    def show(self, x: int, y: int, w: int, h: int) -> None:
        self.root.geometry(f"{w}x{h}+{x}+{y}")
        if not self.mapped:
            self.mapped = True
            self.root.deiconify()  # override-redirect: the window manager never focuses it
            x11_click_through(self.root)
        if not WINDOWS:  # (there it is topmost already; raising it could activate it)
            self.root.lift()

    def hide(self) -> None:
        self.hide_job = None
        if self.tick_job:
            self.root.after_cancel(self.tick_job)
            self.tick_job = None
        if WINDOWS:  # moved away: it is never shown again, which could activate it
            self.root.geometry("+-32000+-32000")
        elif self.mapped:
            self.root.withdraw()
            self.mapped = False


def windows_no_activate(root: tk.Tk) -> None:
    """Map the panel, give the focus back to the window that had it, and make the panel a topmost
    tool window that never takes the focus and lets clicks through, opaque."""
    import ctypes
    user32 = ctypes.windll.user32
    user32.GetForegroundWindow.restype = ctypes.c_void_p
    user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
    user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
    user32.GetWindowLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int]
    user32.SetWindowLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t]
    user32.SetLayeredWindowAttributes.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_ubyte, ctypes.c_uint32]
    previous = user32.GetForegroundWindow()
    root.deiconify()
    root.update()
    hwnd = int(root.wm_frame(), 16)
    style = user32.GetWindowLongPtrW(hwnd, -20)  # GWL_EXSTYLE
    # WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_TOPMOST | WS_EX_TRANSPARENT | WS_EX_LAYERED
    user32.SetWindowLongPtrW(hwnd, -20, style | 0x08000000 | 0x80 | 0x8 | 0x20 | 0x80000)
    user32.SetLayeredWindowAttributes(hwnd, 0, 255, 2)  # LWA_ALPHA 255: opaque (layered: clicks go through)
    if previous and user32.GetForegroundWindow() != previous:
        user32.SetForegroundWindow(previous)  # mapping it took the focus: give it back


class MacPanel:
    """macOS: the panel as an AppKit panel that never activates. (A Tk window brings its app to the
    front whenever it is shown, which takes the focus from the app being dictated into.) It is
    drawn with twice the pixels on a Retina screen, so the text stays sharp."""

    def __init__(self):
        import AppKit
        from PyObjCTools import AppHelper
        self.AppKit, self.AppHelper = AppKit, AppHelper
        self.app = AppKit.NSApplication.sharedApplication()
        self.app.setActivationPolicy_(AppKit.NSApplicationActivationPolicyAccessory)  # no Dock icon
        panel = AppKit.NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            ((0, 0), (10, 10)), AppKit.NSWindowStyleMaskBorderless | AppKit.NSWindowStyleMaskNonactivatingPanel,
            AppKit.NSBackingStoreBuffered, False)
        panel.setLevel_(AppKit.NSStatusWindowLevel)  # above other windows and the Dock
        panel.setIgnoresMouseEvents_(True)
        panel.setHidesOnDeactivate_(False)
        panel.setCollectionBehavior_(AppKit.NSWindowCollectionBehaviorCanJoinAllSpaces
                                     | AppKit.NSWindowCollectionBehaviorStationary
                                     | AppKit.NSWindowCollectionBehaviorFullScreenAuxiliary)
        self.view = AppKit.NSImageView.alloc().initWithFrame_(((0, 0), (10, 10)))
        self.view.setImageScaling_(AppKit.NSImageScaleAxesIndependently)
        panel.setContentView_(self.view)
        self.panel = panel
        self.generation = 0  # which message a delayed hide belongs to
        threading.Thread(target=self._read, daemon=True).start()

    def run(self) -> None:
        self.app.run()

    def _read(self):
        for line in sys.stdin:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            self.AppHelper.callAfter(self._apply, msg)
        self.AppHelper.callAfter(self.app.terminate_, None)  # dictate has ended

    def _apply(self, msg: dict) -> None:
        try:
            self.apply(msg)
        except Exception as e:  # one bad message must not stop the panel
            print(f"panel: {e!r}", file=sys.stderr)

    def apply(self, msg: dict) -> None:
        self.generation += 1
        if not msg.get("show"):
            self.panel.orderOut_(None)
            return
        self.draw(msg, self.generation)
        if msg.get("hide_after"):
            self.AppHelper.callLater(float(msg["hide_after"]), self._hide, self.generation)

    def draw(self, original: dict, generation: int) -> None:
        if generation != self.generation:  # something newer is shown
            return
        AppKit = self.AppKit
        msg = progress_view(original, time.time())
        screen = AppKit.NSScreen.screens()[0]  # the one with the menu bar
        usable, pixels = screen.visibleFrame(), screen.backingScaleFactor()  # (above the Dock)
        px = panel_px(msg, pixels)
        image = panel_image(msg, panel_width(msg, usable.size.width * pixels, px), px)
        buf = io.BytesIO()
        image.save(buf, "PNG", compress_level=1)
        data = buf.getvalue()
        picture = AppKit.NSImage.alloc().initWithData_(AppKit.NSData.dataWithBytes_length_(data, len(data)))
        w, h = image.width / pixels, image.height / pixels
        picture.setSize_((w, h))
        self.view.setImage_(picture)
        x = usable.origin.x + (usable.size.width - w) / 2
        gap = usable.size.height / 20
        y = (usable.origin.y + gap if msg.get("position", "bottom") == "bottom"
             else usable.origin.y + usable.size.height - h - gap)  # (AppKit counts y from the bottom)
        self.panel.setFrame_display_(((x, y), (w, h)), True)
        self.panel.orderFrontRegardless()  # shown without activating the app
        if original.get("working"):
            self.AppHelper.callLater(0.5, self.draw, original, generation)

    def _hide(self, generation: int) -> None:
        if generation == self.generation:  # nothing newer was shown meanwhile
            self.panel.orderOut_(None)


def x11_click_through(root: tk.Tk) -> None:
    """Clicks go through the panel to the window under it (an empty input shape)."""
    try:
        from Xlib import display
        from Xlib.ext import shape
        root.update_idletasks()
        d = display.Display()
        window = d.create_resource_object("window", int(root.wm_frame(), 16))
        window.shape_rectangles(shape.SO.Set, shape.SK.Input, 0, 0, 0, [])
        d.sync()
        d.close()
    except Exception:
        pass


# --- the settings window -----------------------------------------------------------------------
MODIFIER_OF = {"Control_L": "ctrl", "Control_R": "ctrl", "Alt_L": "alt", "Alt_R": "alt", "Shift_L": "shift",
               "Shift_R": "shift", "Super_L": "super", "Super_R": "super"}
SOLO_KEYS = {"Fn", "ISO_Level3_Shift"}  # held like modifiers, but they can be the key only on their own
# (fn with another key is how Mac keyboards type F1-F12 and forward Delete: that key counts.)
WINDOWS_EXTENDED = 0x40000  # in a Tk key event's state on Windows: an extended key (numpad Enter, not Enter)


def touchpad_dy(delta: int) -> int:
    """The vertical movement in a <TouchpadScroll> event's delta: Tk packs x into its high 16 bits and
    y into its low 16 bits, each signed (tk::PreciseScrollDeltas)."""
    dy = delta & 0xFFFF
    return dy - 0x10000 if dy & 0x8000 else dy


def wheel_pixels(num: int, delta: int, line: int) -> int:
    """How far one mouse-wheel event scrolls, in pixels (positive: towards the top). A wheel's notch
    moves three lines of text. X11 reports a notch as button 4 or 5, Windows and Tk 9 as 120 of delta;
    Tk 8.6 on macOS gives lines, a touchpad or a Magic Mouse many small ones (each used to scroll a
    third of the window: a swipe flew past everything)."""
    if num in (4, 5):
        notches = 1.0 if num == 4 else -1.0
    elif abs(delta) >= 120:
        notches = delta / 120
    else:
        notches = delta / 3
    return round(notches * 3 * line)


def row_image(look: tuple, focused: bool = False) -> Image.Image:
    """A settings row's picture. look is ("text", text, colour, background, width, px, wrap width,
    pad) for a heading or a line of text, or ("button", label, mark, colour, background, width, px,
    pad, ring, frame, focus frame): a button sits in a frame ring pixels wide, of the window's
    background, or of the accent colour while it has the focus."""
    if look[0] == "text":
        _, text, fg, bg, width, px, room, pad = look
        lines = [(line, fg) for line in wrap(text, font(px), room)] or [("", fg)]
        return text_image(lines, width, px, bg, pad)
    _, label, mark, colour, bg, width, px, pad, ring, frame, focus_frame = look
    inner = width - 2 * ring
    lines = wrap(label, font(px), inner - 2 * pad - mark_width(px))
    image = text_image([(line, colour) for line in lines], inner, px, bg, pad, mark)
    return framed(image, ring, focus_frame if focused else frame)


def signature(rows: list[tuple]) -> list[tuple]:
    """What a list of rows shows (without the buttons' actions): rebuilt only when this changes."""
    return [row[:5] if row[0] == "button" else row for row in rows]


def sentence(text: str) -> str:
    return text if text[-1:] in (".", "…", "!", "?") else text + "."


class SettingsModel:
    """The choices of the settings windows (rows()) and what choosing one does, without a window: the
    big window (Settings, Tk) draws them as large buttons, the browser page (websettings.py) as a
    form that screen readers can read. Both save state.json, which dictate watches."""
    web = False  # the browser page: it captures a new key itself and has no "open in the browser" button

    def __init__(self):
        sys.path.insert(0, str(HERE))
        import dictate
        import keys
        import models
        self.d, self.keys, self.models = dictate, keys, models
        self.cfg = dictate.load_config()
        self.ui = dictate.UiState(self.cfg)
        i18n.set_language(self.ui.ui_language)
        self.state_mtime = self._mtime()
        self.capturing = False
        self.message = ""  # at the top (e.g. "Dictation is stopping")
        self.key_message = ""  # in the key section (the capture prompt and its outcome)
        self.focus_id = None  # the button to focus after the next rebuild
        self.update_note = ""  # in the updates section: checking, the outcome
        self.update_found = None  # update.Check of a newer version
        self.checking = False

    # --- what the window does (the big window draws again; the browser page asks every second) ---
    def refresh(self) -> None:
        pass

    def later(self, seconds: float, action) -> None:
        threading.Timer(seconds, action).start()

    def close(self) -> None:
        pass

    # --- reading and writing the choices ---
    def _mtime(self) -> float:
        try:
            return self.d.STATE_PATH.stat().st_mtime
        except OSError:
            return 0.0

    def reload(self) -> None:
        """Take over a choice made elsewhere (the tray menu, the other settings window)."""
        if self._mtime() != self.state_mtime:
            self.state_mtime = self._mtime()
            self.ui = self.d.UiState(self.cfg)
            i18n.set_language(self.ui.ui_language)

    def status(self) -> dict:
        """What the running dictation reports (in dictate.STATUS_PATH), or {} if it isn't running."""
        try:
            import psutil
            status = json.loads(self.d.STATUS_PATH.read_text(encoding="utf-8"))
            return status if psutil.pid_exists(status["pid"]) else {}
        except (OSError, ValueError, KeyError, TypeError, ImportError):
            return {}

    def set(self, **changes) -> None:
        self.ui.set(**changes)
        self.state_mtime = self._mtime()
        if "ui_language" in changes:
            i18n.set_language(self.ui.ui_language)
        self.refresh()

    def toggle_login(self) -> None:
        on = not self.d.starts_at_login(self.cfg.app_id)
        try:
            self.d.set_start_at_login(on, self.cfg.app_id)
        except OSError as e:
            self.message = t("Could not change starting at login: {error}", error=e)
            self.refresh()
            return
        self.message = ""
        self.set(autostart=on)  # (the installers keep this choice)

    def stop(self) -> None:
        try:  # the systemd service (else it would start dictation again): stopped through systemd
            service = not WINDOWS and not MACOS and "dictate.service" in subprocess.run(
                ["systemctl", "--user", "list-units", "--state=active", "dictate.service"],
                capture_output=True, text=True, timeout=5).stdout
        except (OSError, subprocess.TimeoutExpired):  # no systemd (Devuan, Void, Alpine)
            service = False
        if service:
            subprocess.Popen(["systemctl", "--user", "stop", "dictate.service"])
        else:
            self.d.RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
            self.d.COMMAND_PATH.write_text("quit\n", encoding="utf-8")
        self.message = t("Dictation is stopping.")
        self.later(1.5, self.refresh)

    def capture(self) -> None:
        self.capturing = True
        self.key_message = t("Press the new dictation key, or a key combination like Ctrl+Alt+D, now. Esc cancels.")
        self.refresh()

    def cancel_capture(self) -> None:
        self.capturing, self.key_message, self.focus_id = False, t("The key was not changed."), "key:change"
        self.refresh()

    def key_problem(self, error: str) -> None:
        """A key that can't be the dictation key was pressed during a capture."""
        self.key_message = t("{problem} Try another key or combination; Esc cancels.",
                             problem=sentence(error[0].upper() + error[1:]))
        self.refresh()

    def set_key(self, trigger: str) -> None:
        self.capturing = False
        wayland = os.environ.get("XDG_SESSION_TYPE") == "wayland" and not WINDOWS and not MACOS
        label = self.keys.label(self.keys.parse(trigger), sys.platform)
        self.key_message = (t("New key: {key}. Dictation restarts to use it, and your desktop asks you to approve it.",
                              key=label) if wayland else t("New key: {key}. Dictation restarts to use it.", key=label))
        self.focus_id = "key:change"
        self.set(trigger=trigger)

    def check_update(self) -> None:
        if self.checking:
            return
        self.checking, self.update_found, self.update_note = True, None, t("Checking for updates…")
        self.refresh()
        threading.Thread(target=self._check_update, name="update-check", daemon=True).start()

    def _check_update(self) -> None:
        """(On its own thread: it only sets what rows() shows; both windows look again every second.)"""
        import update
        result = update.check()
        self.update_found = result if result.state == "available" else None
        self.update_note = (t("This is the newest version (from {date}).", date=result.date) if result.state == "current"
                            else t("The version from {date} is available: {summary}.", date=result.date,
                                   summary=result.summary.rstrip(".")) if result.state == "available"
                            else update.problem(result))
        self.checking = False

    def install_update(self) -> None:
        import update
        found = self.update_found
        if found is None:
            return
        try:
            update.start(found.sha, found.date)
        except OSError as e:
            self.update_note = t("The update could not start: {error}", error=e)
        else:
            self.update_found = None
            self.update_note = t("Updating: dictation stops for about a minute while the new version is installed, and "
                                 "says when it is back.")
        self.refresh()

    def open_web(self) -> None:
        """The same settings as a page in the web browser, which screen readers can read."""
        try:
            subprocess.Popen([sys.executable, str(HERE / "websettings.py")], stdin=subprocess.DEVNULL,
                             start_new_session=not WINDOWS, creationflags=0x08000000 if WINDOWS else 0)
        except OSError as e:
            self.message = str(e)
            self.refresh()

    # --- the rows ---
    def rows(self) -> list[tuple]:
        """("heading" or "text", text), or ("button", id, label, mark, enabled, action[, colour scheme]):
        mark is "radio:on", "check:off", ... or "" for a plain button; the id stays the same across
        rebuilds, so the keyboard focus stays where it was."""
        ui, models, status = self.ui, self.models, self.status()
        on = lambda b: "on" if b else "off"  # noqa: E731
        gpu_ok = status.get("gpu_available") is not False
        on_gpu = ui.device != "cpu" and gpu_ok
        model_key = "gpu_model" if on_gpu else "cpu_model"
        current = getattr(ui, model_key)
        rows = [("heading", t("Dictate settings"))]
        if status:
            tip = (status.get("tip") or "").strip()
            rows.append(("text", t("Dictation is running.") + (f" {sentence(tip)}" if tip else "")
                         + (" " + t("Model: {model}.", model=status["model"]) if status.get("model") else "")))
        else:
            rows.append(("text", t("Dictation is not running.")))
        if self.message:
            rows.append(("text", self.message))
        rows.append(("heading", t("Language you dictate in")))
        for code in self.d.LANGUAGES:
            rows.append(("button", f"lang:{code}", self.d.language_name(code), f"radio:{on(ui.language == code)}", True,
                         lambda c=code: self.set(language=c)))
        rows.append(("button", "detector", t("Auto-detect with the language detector (faster, more reliable)"),
                     f"check:{on(ui.detector == 'voxlingua')}", True,
                     lambda: self.set(detector="whisper" if ui.detector == "voxlingua" else "voxlingua")))
        rows.append(("heading", t("Translate")))
        for code, label in (("off", t("Off: type what was said")), ("en", t("Into English (Canary, Whisper)")),
                            ("sk", t("Into Slovak (Canary)"))):
            rows.append(("button", f"translate:{code}", label, f"radio:{on(ui.translate == code)}", True,
                         lambda c=code: self.set(translate=c)))
        rows.append(("heading", t("Transcription")))
        rows.append(("button", "mode:classic", t("Classic: one language per dictation, faster"), f"radio:{on(ui.classic)}",
                     True, lambda: self.set(classic=True)))
        rows.append(("button", "mode:newer", t("Newer: a dictation may switch between English and Slovak, slower"),
                     f"radio:{on(not ui.classic)}", True, lambda: self.set(classic=False)))
        rows.append(("heading", "Menu language · Jazyk ponúk"))  # (in both: whoever can't read one finds it)
        for code, name in i18n.LANGUAGES.items():
            rows.append(("button", f"uilang:{code}", name, f"radio:{on(ui.ui_language == code)}", True,
                         lambda c=code: self.set(ui_language=c)))
        rows.append(("heading", t("Typing")))
        rows.append(("button", "live", t("Type while speaking"), f"check:{on(ui.live)}", True,
                     lambda: self.set(live=not ui.live)))
        rows.append(("button", "instant", t("Type instantly, correcting as it goes"), f"check:{on(ui.instant)}",
                     ui.live, lambda: self.set(instant=not ui.instant)))
        rows.append(("button", "tap", t("Tap to start and stop"), f"check:{on(ui.tap)}", True,
                     lambda: self.set(tap=not ui.tap)))
        esc = WINDOWS or MACOS or os.environ.get("XDG_SESSION_TYPE") != "wayland"
        rows.append(("button", "esc", t("Esc cancels a dictation") if esc else t("Esc cancels a dictation (not on Wayland)"),
                     f"check:{on(ui.esc and esc)}", esc, lambda: self.set(esc=not ui.esc)))
        rows.append(("button", "sounds", t("Sounds"), f"check:{on(ui.sounds)}", True,
                     lambda: self.set(sounds=not ui.sounds)))
        rows.append(("heading", t("Microphone")))
        found = self.d.MICROPHONES.get()  # (read in the background: the window looks again every second)
        rows.append(("button", "mic:default", t("System default"), f"radio:{on(not ui.microphone)}", True,
                     lambda: self.set(microphone="")))
        for i, (key, name) in enumerate(found[:19]):
            rows.append(("button", f"mic:{i}", name, f"radio:{on(ui.microphone == key)}", True,
                         lambda k=key: self.set(microphone=k)))
        if ui.microphone and found and not any(key == ui.microphone for key, _ in found):
            rows.append(("text", t("{name} (not connected: the default is used)", name=ui.microphone)))
        rows.append(("heading", t("Speech model (runs on the graphics card)") if on_gpu
                     else t("Speech model (runs on the processor)")))
        downloading = status.get("download") or ""
        for name, (_repo, _mb, info) in models.MODELS.items():
            if downloading.startswith(name + " "):
                note = t(", downloading {progress}", progress=downloading.split(" ", 1)[1])
            elif not models.installed(self.d.MODELS_DIR, name):
                note = t(", download {size}", size=models.size_label(name))
            else:
                note = ""
            rows.append(("button", f"model:{name}", f"{name}: {t(info)}{note}", f"radio:{on(current == name)}", True,
                         lambda n=name: self.set(**{model_key: n})))
        rows.append(("heading", t("Run on")))
        rows.append(("button", "device:gpu", t("Graphics card (GPU)") if gpu_ok else t("Graphics card (GPU): none can be used"),
                     f"radio:{on(on_gpu)}", gpu_ok, lambda: self.set(device="gpu")))
        rows.append(("button", "device:cpu", t("Processor (CPU)"), f"radio:{on(not on_gpu)}", True,
                     lambda: self.set(device="cpu")))
        rows.append(("heading", t("Dictation key")))
        if self.key_message:
            rows.append(("text", self.key_message))
        label = self.keys.label(self.keys.parse(ui.trigger), sys.platform)
        rows.append(("button", "key:change", t("Hold: {key}. Change it…", key=label), "", True, self.capture))
        if ui.trigger != "KP_Delete":
            rows.append(("button", "key:default", t("Use numpad Del again"), "", True, lambda: self.set_key("KP_Delete")))
        rows.append(("heading", t("Status pop-up while dictating")))
        for choice, label in (("auto", t("Automatic: small, when the model runs on the processor")), ("on", t("Small")),
                              ("large", t("Large, for low vision")), ("off", t("Off"))):
            chosen = ui.big_panel if choice == "large" else not ui.big_panel and ui.popup == choice
            change = {"big_panel": True} if choice == "large" else {"big_panel": False, "popup": choice}
            rows.append(("button", f"popup:{choice}", label, f"radio:{on(chosen)}", True,
                         lambda c=change: self.set(**c)))
        for where, label in (("bottom", t("Pop-up at the bottom of the screen")), ("top", t("Pop-up at the top of the screen"))):
            rows.append(("button", f"pos:{where}", label, f"radio:{on(ui.panel_position == where)}", True,
                         lambda w=where: self.set(panel_position=w)))
        rows.append(("button", "level", t("Show the microphone level"), f"check:{on(ui.level)}", True,
                     lambda: self.set(level=not ui.level)))
        rows.append(("heading", t("Large text")))
        if not MACOS:  # (the menu bar item always opens its menu there)
            rows.append(("button", "click", t("Clicking the tray icon opens this window"), f"check:{on(ui.big_settings)}",
                         True, lambda: self.set(big_settings=not ui.big_settings)))
        for scale in SCALES:
            rows.append(("button", f"size:{scale:g}", t("Size {size}×", size=f"{scale:g}"),
                         f"radio:{on(abs(ui.ui_scale - scale) < 0.01)}", True, lambda s=scale: self.set(ui_scale=s)))
        for scheme, name in SCHEME_LABELS.items():
            rows.append(("button", f"colours:{scheme}", t(name), f"radio:{on(ui.ui_colors == scheme)}", True,
                         lambda c=scheme: self.set(ui_colors=c), scheme))
        rows.append(("heading", t("Starting")))
        rows.append(("button", "login", t("Start dictation at login"), f"check:{on(self.d.starts_at_login(self.cfg.app_id))}",
                     True, self.toggle_login))
        rows.append(("heading", t("Free memory when not dictating")))
        for minutes, label in self.d.TopBar.UNLOAD_LABELS.items():
            rows.append(("button", f"unload:{minutes}", t(label), f"radio:{on(ui.unload_after == minutes)}", True,
                         lambda m=minutes: self.set(unload_after=m)))
        rows.append(("heading", t("Compare models on your voice")))
        count = len(list(self.d.RECORDINGS_DIR.glob("*.wav"))) if self.d.RECORDINGS_DIR.is_dir() else 0
        rows.append(("button", "keep", t("Keep my dictations as audio for the comparison"), f"check:{on(ui.keep)}", True,
                     lambda: self.set(keep=not ui.keep)))
        rows.append(("button", "compare", t("Compare the models on {count} recordings…", count=count), "", count > 0,
                     self.d.start_comparison))
        rows.append(("button", "forget", t("Delete the kept recordings"), "", count > 0,
                     lambda: (self.d.delete_recordings(), self.refresh())))
        rows.append(("heading", t("Updates")))
        if self.update_note:
            rows.append(("text", self.update_note))
        if self.update_found is not None:
            rows.append(("button", "update:install", t("Install the update from {date}", date=self.update_found.date), "",
                         True, self.install_update))
        rows.append(("button", "update:check", t("Check for updates"), "", not self.checking, self.check_update))
        rows.append(("heading", ""))
        rows.append(("button", "open", t("Open the settings file"), "", True, lambda: self.d.open_text_file(self.d.CONFIG_PATH)))
        if not self.web:  # (the tray menu has it too, where screen readers can read it)
            rows.append(("button", "web", t("Open these settings in the web browser (for screen readers)"), "", True,
                         self.open_web))
        if status:
            rows.append(("button", "stop", t("Stop dictation"), "", True, self.stop))
        rows.append(("button", "close", t("Close this window"), "", True, self.close))
        return rows

@dataclass
class Row:
    """A row of the settings window: its picture on the canvas and where it is."""
    look: tuple  # what row_image() draws
    top: int
    height: int
    item: int  # the canvas item
    row_id: str | None = None  # buttons only
    action: object = None  # what choosing the button does (None: greyed out)


class Settings(SettingsModel):
    """Every choice of the tray menu as large buttons, driven fully by the keyboard: Tab or the
    arrow keys move, Space or Enter choose, Esc closes. The rows are pictures on one canvas, with a
    thick frame around the focused button, so they look the same on every system. A change draws
    only the rows that changed, and scrolling only moves pictures: with a widget and fresh pictures
    for every row, each click took seconds on a 2017 MacBook Air."""

    def __init__(self):
        super().__init__()
        self.last_focus_id = None  # the button that had the focus last
        dpi_aware()
        self.root = root = tk.Tk()
        root.title(t("Dictate settings"))
        root.protocol("WM_DELETE_WINDOW", root.destroy)
        root.bind("<Escape>", self._escape)
        root.bind("<KeyPress>", self._key, add=True)
        root.bind("<KeyRelease>", self._key_up, add=True)
        self.canvas = tk.Canvas(root, highlightthickness=0, bd=0, takefocus=1)
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<Button-1>", self._click)
        self.canvas.bind("<Motion>", self._hover)
        for sequence in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            root.bind_all(sequence, self._wheel)
        try:  # Tk 9 on macOS reports two-finger scrolling on a touchpad as this, not as <MouseWheel>
            root.bind_all("<TouchpadScroll>", self._touchpad)
        except tk.TclError:  # Tk 8.6
            pass
        self.pictures: dict[tuple, object] = {}  # (look, focused): picture, for the rows on screen
        self.rows_on_screen: list[Row] = []
        self.buttons: list[Row] = []
        self.focused: Row | None = None  # the button with the focus frame
        self.shown: list = []  # signature() of the rows on screen
        self.line = BASE_PX  # a line of text's height, in pixels (how far the mouse wheel scrolls)
        self.total = 0  # the rows' height, in pixels (the scroll region's)
        self.cursor = ""
        self.pending_dy, self.scroll_job = 0, None  # scrolling not done yet (see scroll_pixels)
        self.down: dict[int, str | None] = {}  # during a key capture: the keys held down (code: name)
        self.lone: str | None = None  # a modifier pressed on its own: the key, if it is released so
        self.placed_scale = None  # the text size the window was last centred for
        self.build()
        root.after(1000, self._watch)
        root.lift()
        # Take the keyboard focus once the window is up (the keys go to the canvas, which passes them
        # to the focused button).
        root.after(200, self.canvas.focus_force)

    def refresh(self) -> None:
        self.build()

    def later(self, seconds: float, action) -> None:
        self.root.after(int(seconds * 1000), action)

    def close(self) -> None:
        self.root.destroy()

    def capture(self) -> None:
        self.down, self.lone = {}, None
        super().capture()

    def _watch(self):
        """Show what changed elsewhere: a choice made in the tray menu, what dictation is doing, a
        finished download. The view stays where it is (it may have been scrolled away from the focus)."""
        if not self.capturing:
            self.reload()
            if signature(self.rows()) != self.shown:
                self.build(follow=False)
        self.root.after(1000, self._watch)

    # --- layout ---
    def _picture(self, look: tuple, focused: bool = False):
        """A row's picture: drawn once, then reused while the row is on screen."""
        picture = self.pictures.get((look, focused))
        if picture is None:
            picture = self.pictures[(look, focused)] = photo(row_image(look, focused))
        return picture

    def build(self, follow: bool = True) -> None:
        """Lay out the rows, drawing only those not on screen before. follow: keep the focused button
        in view (after a choice: rows above it may have come or gone); otherwise the first button in
        view stays where it is on the screen."""
        self.root.title(t("Dictate settings"))  # (the interface language may have changed)
        focus_id = self.focus_id or self.last_focus_id
        self.focus_id = None
        anchor = None
        view_top = self.canvas.canvasy(0)
        if not follow and view_top > 0:
            first = next((b for b in self.buttons if b.top >= view_top), None)
            if first is not None:
                anchor = (first.row_id, first.top - view_top)
        fg, bg, accent = SCHEMES.get(self.ui.ui_colors, SCHEMES["yellow-on-black"])
        px = int(BASE_PX * self.ui.ui_scale * self.root.winfo_fpixels("1i") / 96)
        self.line = int(px * 1.3)
        _x0, _y0, sw, sh = primary_monitor(self.root)
        width = int(min(sw * 0.9, px * 30))
        pad, ring = px // 3, max(3, px // 6)
        gap = max(1, ring // 2)  # above and below every row
        self.root.configure(bg=bg)
        self.canvas.configure(bg=bg)
        rows = self.rows()
        self.shown = signature(rows)
        self.canvas.delete("all")
        laid: list[Row] = []
        y = 0
        for row in rows:
            row_id = action = None
            if row[0] in ("heading", "text"):
                kind, text = row
                size = int(px * 1.2) if kind == "heading" else px
                look = ("text", text, fg, bg, width, size, width - 2 * pad, pad // 2 if kind == "text" else pad)
            else:
                _, row_id, label, mark, enabled, action, *scheme = row
                own_fg, own_bg = SCHEMES[scheme[0]][:2] if scheme else (fg, bg)
                colour = own_fg if enabled else mix(own_fg, own_bg)  # greyed out
                look = ("button", label, mark, colour, own_bg, width, px, pad, ring, bg, accent)
                action = action if enabled else None
            picture = self._picture(look)
            y += gap
            laid.append(Row(look, y, picture.height(), self.canvas.create_image(0, y, image=picture, anchor="nw"),
                            row_id, action))
            y += picture.height() + gap
        self.rows_on_screen, self.total = laid, y
        self.buttons = [r for r in laid if r.row_id is not None]
        self.canvas.configure(width=width, height=min(y, int(sh * 0.9)), scrollregion=(0, 0, width, y))
        self.focused = None
        target = None if self.capturing else next((b for b in self.buttons if b.row_id == focus_id),
                                                   self.buttons[0] if self.buttons else None)
        self._set_focus(target, scroll=False)  # (keys go to the capture then, not to a button)
        used = {(r.look, False) for r in laid} | ({(target.look, True)} if target else set())
        self.pictures = {k: v for k, v in self.pictures.items() if k in used}
        self.root.update_idletasks()  # (the view's new size, before it is scrolled)
        if self.placed_scale != self.ui.ui_scale:  # opened, or the text size changed
            self.placed_scale = self.ui.ui_scale
            self._place()
        if anchor is not None:
            row = next((b for b in self.buttons if b.row_id == anchor[0]), None)
            if row is not None and y > 0:
                self.canvas.yview_moveto(max(0, row.top - anchor[1]) / y)
        if self.capturing:
            self._scroll_to(next((b for b in self.buttons if b.row_id == "key:change"), None))
        elif follow:
            self._scroll_to(target)

    def _place(self) -> None:
        """Centre the window on the primary monitor's usable area (Windows opens it where it opens
        every window, partly off a small screen)."""
        x0, y0, sw, sh = primary_monitor(self.root)
        w, h = self.root.winfo_reqwidth(), self.root.winfo_reqheight()
        self.root.geometry(f"+{x0 + max(0, (sw - w) // 2)}+{y0 + max(0, (sh - h) // 2)}")

    def _set_focus(self, row: Row | None, scroll: bool = True) -> None:
        """Move the focus frame to this button (None: to none of them)."""
        if self.focused is not None and self.focused is not row:
            self.canvas.itemconfigure(self.focused.item, image=self._picture(self.focused.look))
        self.focused = row
        if row is not None:
            self.last_focus_id = row.row_id
            self.canvas.itemconfigure(row.item, image=self._picture(row.look, True))
            if scroll:
                self._scroll_to(row)

    def _row_at(self, event) -> Row | None:
        y = self.canvas.canvasy(event.y)
        return next((b for b in self.buttons if b.top <= y < b.top + b.height), None)

    def _click(self, event) -> None:
        self.canvas.focus_set()
        if self.capturing:  # (a click is no key: the capture ends, as with Esc)
            self.cancel_capture()
            return
        row = self._row_at(event)
        if row is not None:
            self._set_focus(row, scroll=False)  # (it is under the pointer: no scrolling under it)
            self._press(row)

    def _hover(self, event) -> None:
        row = self._row_at(event)
        cursor = "hand2" if row is not None and row.action is not None else ""
        if cursor != self.cursor:
            self.cursor = cursor
            self.canvas.configure(cursor=cursor)

    @staticmethod
    def _press(row: Row | None) -> None:
        if row is not None and row.action is not None:
            row.action()

    def _navigate(self, event) -> str | None:
        """The keys that move the focus frame (Tab and Shift+Tab, the arrows, Home and End, Page Up and
        Page Down) and choose (Space, Enter)."""
        name = event.keysym
        if name in ("Return", "KP_Enter", "space"):
            self._press(self.focused)
            return "break"
        if not self.buttons:
            return None
        last = len(self.buttons) - 1
        i = self.buttons.index(self.focused) if self.focused in self.buttons else 0
        if name == "Tab" and event.state & 0x1:  # Shift (X11 names Shift+Tab ISO_Left_Tab)
            name = "ISO_Left_Tab"
        if name in ("Tab", "ISO_Left_Tab"):  # round from the last to the first, as Tab goes elsewhere
            i = (i + (1 if name == "Tab" else -1)) % len(self.buttons)
        elif name in ("Down", "Up", "KP_Down", "KP_Up"):  # (not round)
            i = max(0, min(last, i + (1 if name.endswith("Down") else -1)))
        elif name in ("Home", "End"):
            i = 0 if name == "Home" else last
        elif name in ("Prior", "Next"):  # about a window's height up or down
            y = self.buttons[i].top + (1 if name == "Next" else -1) * self.canvas.winfo_height() * 0.8
            i = min(range(len(self.buttons)), key=lambda k: abs(self.buttons[k].top - y))
        else:
            return None
        self._set_focus(self.buttons[i])
        return "break"

    def _scroll_to(self, row: Row | None) -> None:
        """Keep a button (and the message just above it) in view."""
        if row is None or not self.canvas.winfo_viewable():  # macOS Tk focuses before the window
            return  # shows, when the view isn't its real size yet (it starts at the top anyway)
        total = max(1, self.total)
        top, bottom = row.top, row.top + row.height
        view_top, view_bottom = (f * total for f in self.canvas.yview())
        if top < view_top:  # scrolling up: leave a third of the view above it (its heading, a message)
            self.canvas.yview_moveto(max(0.0, top - (view_bottom - view_top) / 3) / total)
        elif bottom > view_bottom:
            self.canvas.yview_moveto((bottom - (view_bottom - view_top)) / total)

    def _wheel(self, event) -> None:
        self.scroll_pixels(wheel_pixels(getattr(event, "num", 0), getattr(event, "delta", 0), self.line))

    def _touchpad(self, event) -> None:
        self.scroll_pixels(touchpad_dy(event.delta))

    def scroll_pixels(self, dy: int) -> None:
        """Move the content by dy pixels, as the fingers moved (positive: down, towards the top). The
        movements that come in faster than the window draws are added up and made at once, so the
        view never lags behind the fingers."""
        self.pending_dy += dy
        if self.scroll_job is None:
            self.scroll_job = self.root.after_idle(self._scroll_now)

    def _scroll_now(self) -> None:
        self.scroll_job = None
        dy, self.pending_dy = self.pending_dy, 0
        if dy and self.total > 0:
            self.canvas.yview_moveto(max(0.0, self.canvas.yview()[0] - dy / self.total))

    # --- actions ---
    def key_name(self, event) -> str | None:
        """The key of a Tk key event as a key name of keys.py. The key's code is used where a held
        modifier changes the character (AltGr on Windows, Option on macOS) or Tk names the key
        differently (the numpad on Windows, fn and Command on macOS)."""
        if MACOS:
            return self.keys.from_mac_keycode(event.keycode >> 24)  # (Tk keeps the Mac keycode in the top byte)
        if WINDOWS:
            name = self.keys.from_windows_vk(event.keycode, bool(event.state & WINDOWS_EXTENDED))
            if name:
                return name
        return self.keys.from_tk(event.keysym)

    def _key(self, event) -> str | None:
        if not self.capturing:
            return self._navigate(event)
        code = event.keycode >> 24 if MACOS else event.keycode
        if code in self.down:  # still held: a repeat (Windows repeats held modifiers too)
            return "break"
        name = self.down[code] = self.key_name(event)
        if name in MODIFIER_OF or name in SOLO_KEYS:  # it is the key itself if it is released on its own
            self.lone = name if len(self.down) == 1 else None
            return "break"
        self.lone = None
        held = list(self.down.values())
        try:
            if "ISO_Level3_Shift" in held:  # (it changes the key's character: đ, not d)
                raise ValueError(t("AltGr can be the dictation key only on its own"))
            if name is None:
                raise ValueError(t("{key} can't be the dictation key", key=event.keysym))
            trigger = self.keys.parse(str(self.keys.Trigger(frozenset(MODIFIER_OF[n] for n in held if n in MODIFIER_OF),
                                                            name)))
        except ValueError as e:
            self.key_problem(str(e))
            return "break"
        self.set_key(str(trigger))
        return "break"

    def _key_up(self, event) -> str | None:
        if not self.capturing:
            return None
        self.down.pop(event.keycode >> 24 if MACOS else event.keycode, None)
        if self.lone is not None and not self.down:  # a modifier pressed and released on its own
            name, self.lone = self.lone, None
            try:
                self.set_key(str(self.keys.parse(name)))
            except ValueError as e:
                self.key_problem(str(e))
        return "break"

    def _escape(self, _event) -> None:
        if self.capturing:
            self.cancel_capture()
        else:
            self.root.destroy()


def mix(a: str, b: str) -> str:
    """Halfway between two #rrggbb colours (greyed-out text)."""
    ca, cb = (tuple(int(c[i:i + 2], 16) for i in (1, 3, 5)) for c in (a, b))
    return "#" + "".join(f"{(x + y) // 2:02x}" for x, y in zip(ca, cb))


def main() -> int:
    what = sys.argv[1] if len(sys.argv) > 1 else "settings"
    if what == "panel":
        if MACOS:
            MacPanel().run()
        else:
            Panel().root.mainloop()
    elif what == "settings":
        sys.path.insert(0, str(HERE))
        import dictate
        if dictate.screen_reader_on():  # this window's pictures can't be read aloud: the browser page instead
            import websettings
            return websettings.main()
        settings = Settings()
        if MACOS:
            settings.root.after(100, settings.root.focus_force)
        settings.root.mainloop()
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
