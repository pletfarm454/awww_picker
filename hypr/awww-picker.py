#!/usr/bin/env python3
"""
awww-picker — drum-spin wallpaper carousel, single file.

INSTALL (run once, copies itself + creates launcher):
    python3 awww-picker.py --install

RUN:
    ~/.config/hypr/wallpaper.sh
  or directly:
    python3 awww-picker.py

DEPS:
    sudo pacman -S gtk4 libadwaita python-gobject python-pillow
"""

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gsk", "4.0")
from gi.repository import Gtk, Adw, GLib, GdkPixbuf, Gdk, Gio, Gsk, Graphene

import os, sys, math, re, threading, tempfile, subprocess, shutil, socket
from pathlib import Path
from PIL import Image

# ─── tunables ────────────────────────────────────────────────────────────────
WALL_DIR   = Path.home() / "wallpapers" / "walls"
SUPPORTED  = {".jpg", ".jpeg", ".png"}
THUMB_W    = 310
THUMB_H    = 185
CARD_STEP  = THUMB_W + 36          # centre-to-centre distance
SCALE_SEL  = 1.22
SCALE_ADJ  = 0.88                  # ±1
SCALE_FAR  = 0.68                  # ±2+
ALPHA_SEL  = 1.00
ALPHA_ADJ  = 0.50
ALPHA_FAR  = 0.18
SPRING_K   = 24.0                  # stiffness
SPRING_D   =  7.0                  # damping — lower = more bounce
WIN_W, WIN_H = 1280, 360

# ─── thumbnail ───────────────────────────────────────────────────────────────

THUMB_CACHE = Path.home() / ".cache/awww-picker"
THUMB_CACHE.mkdir(parents=True, exist_ok=True)

def make_thumb(path: Path) -> "GdkPixbuf.Pixbuf | None":
    # use disk cache keyed by path + mtime so we never re-process unchanged files
    try:
        mtime = int(path.stat().st_mtime)
        cache_key = f"{path.name}_{mtime}_{THUMB_W}x{THUMB_H}.png"
        cache_path = THUMB_CACHE / cache_key
        if cache_path.exists():
            return GdkPixbuf.Pixbuf.new_from_file(str(cache_path))
    except Exception:
        cache_path = None

    try:
        img = Image.open(path)
        img.draft("RGB", (THUMB_W * 2, THUMB_H * 2))  # hint to JPEG decoder to decode small
        img = img.convert("RGB")
        r   = max(THUMB_W / img.width, THUMB_H / img.height)
        nw, nh = int(img.width * r), int(img.height * r)
        img = img.resize((nw, nh), Image.BILINEAR)     # BILINEAR >> LANCZOS for speed
        l, t = (nw - THUMB_W) // 2, (nh - THUMB_H) // 2
        img = img.crop((l, t, l + THUMB_W, t + THUMB_H))

        if cache_path:
            img.save(str(cache_path), "PNG", optimize=False, compress_level=1)
            return GdkPixbuf.Pixbuf.new_from_file(str(cache_path))
        else:
            # fallback: use raw bytes directly, skip disk entirely
            data = img.tobytes()
            return GdkPixbuf.Pixbuf.new_from_bytes(
                GLib.Bytes.new(data),
                GdkPixbuf.Colorspace.RGB, False, 8,
                THUMB_W, THUMB_H, THUMB_W * 3
            )
    except Exception as e:
        print(f"thumb {path.name}: {e}", file=sys.stderr)
        return None

# ─── carousel ────────────────────────────────────────────────────────────────

class Carousel(Gtk.Widget):
    """
    Looping drum-spin carousel.
    - Selected card always rendered at window centre.
    - Spring physics: smooth deceleration with slight bounce.
    - Infinite loop in both directions.
    """

    def __init__(self, paths: list, on_pick):
        super().__init__()
        self._paths   = paths
        self._n       = len(paths)
        self._on_pick = on_pick

        self._pos     = 0.0     # current render position (fractional index)
        self._target  = 0.0     # spring target
        self._vel     = 0.0     # spring velocity

        self._thumbs: dict  = {}   # i -> Pixbuf | None
        self._loading: set  = set()
        self._textures: dict = {}  # i -> Gdk.Texture (cached from pixbuf)

        self._tick_active = False
        self._nudge_pending = False
        self._drawn_once = False

        self.set_hexpand(True)
        self.set_vexpand(True)
        self.set_focusable(True)
        self.set_overflow(Gtk.Overflow.HIDDEN)

        self.add_controller(self._make_key())
        self.add_controller(self._make_scroll())
        self.add_controller(self._make_click())

        self.connect("realize", lambda _: self.queue_draw())
        GLib.idle_add(self._preload_initial)
        GLib.idle_add(self.grab_focus)

    # ── controllers ──────────────────────────────────────────────────────────

    def _make_key(self):
        c = Gtk.EventControllerKey()
        c.connect("key-pressed", self._on_key)
        return c

    def _make_scroll(self):
        c = Gtk.EventControllerScroll()
        c.set_flags(
            Gtk.EventControllerScrollFlags.HORIZONTAL |
            Gtk.EventControllerScrollFlags.VERTICAL
        )
        c.connect("scroll", self._on_scroll)
        return c

    def _make_click(self):
        c = Gtk.GestureClick()
        c.connect("pressed", self._on_click)
        return c

    def _on_key(self, _, kv, _kc, _mod):
        if kv in (Gdk.KEY_Right, Gdk.KEY_l, Gdk.KEY_d):
            self._nudge(+1); return True
        if kv in (Gdk.KEY_Left, Gdk.KEY_h, Gdk.KEY_a):
            self._nudge(-1); return True
        if kv in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            self._on_pick(self._paths[self._centre()]); return True
        if kv == Gdk.KEY_Escape:
            self.get_root().close(); return True
        return False

    def _on_scroll(self, _, dx, dy):
        delta = dx if abs(dx) > abs(dy) else dy
        self._target += delta
        self._start_tick()
        return True

    def _on_click(self, gest, n_press, x, y):
        w = self.get_width()
        cx = w / 2
        frac  = self._pos - round(self._pos)
        base  = round(self._pos)
        for slot in range(-5, 6):
            dist  = slot - frac
            scale = self._scale(abs(dist))
            tw    = THUMB_W * scale
            th    = THUMB_H * scale
            sx    = cx + dist * CARD_STEP - tw / 2
            sy    = self.get_height() / 2 - th / 2
            if sx <= x <= sx + tw and sy <= y <= sy + th:
                if slot == 0 and n_press >= 2:
                    self._on_pick(self._paths[self._centre()])
                else:
                    self._nudge(slot)
                return

    # ── navigation ───────────────────────────────────────────────────────────

    def _nudge(self, delta: int):
        self._target = round(self._target) + delta
        self._start_tick()

    def _start_tick(self):
        if not self._tick_active:
            self._tick_active = True
            GLib.timeout_add(16, self._tick)  # ~60fps, but only when moving

    def _centre(self) -> int:
        return int(round(self._pos)) % self._n

    # ── spring tick ───────────────────────────────────────────────────────────

    def _tick(self):
        dt    = 0.016
        diff  = self._target - self._pos
        accel = SPRING_K * diff - SPRING_D * self._vel
        self._vel += accel * dt
        self._pos += self._vel * dt

        if abs(diff) < 0.0005 and abs(self._vel) < 0.0005:
            # settled — snap and stop the loop
            self._pos  = self._target
            self._vel  = 0.0
            self._tick_active = False
            self.queue_draw()
            return False  # stop GLib.timeout_add

        self.queue_draw()

        ci = self._centre()
        for off in range(-3, 4):
            self._load_thumb((ci + off) % self._n)
        if len(self._textures) > 14:
            for i in list(self._textures.keys()):
                dist = min(abs(i - ci), self._n - abs(i - ci))
                if dist > 6:
                    del self._textures[i]
                    self._thumbs.pop(i, None)
        return True  # keep going

    # ── thumb loading ─────────────────────────────────────────────────────────

    def _preload_initial(self):
        # only load the first 5 — rest load on demand as you scroll
        for i in range(min(5, self._n)):
            self._load_thumb(i)
        return False

    def _load_thumb(self, i: int):
        if i in self._thumbs or i in self._loading:
            return
        self._loading.add(i)
        p = self._paths[i]
        def _bg():
            pb = make_thumb(p)
            GLib.idle_add(self._got_thumb, i, pb)
        threading.Thread(target=_bg, daemon=True).start()

    def _got_thumb(self, i, pb):
        self._thumbs[i] = pb
        if pb:
            self._textures[i] = Gdk.Texture.new_for_pixbuf(pb)
        self._loading.discard(i)
        self.queue_draw()  # redraw once to show newly loaded thumb
        return False

    # ── interpolation helpers ─────────────────────────────────────────────────

    def _scale(self, dist: float) -> float:
        if dist <= 1.0:
            t = 1.0 - dist
            return SCALE_ADJ + (SCALE_SEL - SCALE_ADJ) * t
        t = max(0.0, 2.0 - dist)
        return SCALE_FAR + (SCALE_ADJ - SCALE_FAR) * t

    def _alpha(self, dist: float) -> float:
        if dist <= 1.0:
            t = 1.0 - dist
            return ALPHA_ADJ + (ALPHA_SEL - ALPHA_ADJ) * t
        return max(ALPHA_FAR, ALPHA_ADJ - (dist - 1.0) * 0.28)

    # ── snapshot (draw) ───────────────────────────────────────────────────────

    def do_snapshot(self, snap: Gtk.Snapshot):
        w  = self.get_width()
        h  = self.get_height()
        cx = w / 2
        cy = h / 2

        frac = self._pos - round(self._pos)
        base = int(round(self._pos))

        # paint far-to-near so centre card is on top
        slots = sorted(range(-5, 6), key=lambda s: -abs(s - frac))

        for slot in slots:
            real_i = (base + slot) % self._n
            dist   = abs(slot - frac)
            if dist > 4.8:
                continue

            scale  = self._scale(dist)
            alpha  = self._alpha(dist)
            tw     = THUMB_W * scale
            th     = THUMB_H * scale
            sx     = cx + (slot - frac) * CARD_STEP - tw / 2
            sy     = cy - th / 2
            radius = 13.0 * scale

            rect = Graphene.Rect()
            rect.init(sx, sy, tw, th)

            rr = Gsk.RoundedRect()
            rr.init_from_rect(rect, radius)

            snap.save()
            snap.push_opacity(alpha)
            snap.push_rounded_clip(rr)

            tex = self._textures.get(real_i)
            if tex:
                snap.append_texture(tex, rect)
            else:
                c = Gdk.RGBA(); c.red=0.10; c.green=0.10; c.blue=0.13; c.alpha=1.0
                snap.append_color(c, rect)

            snap.pop()  # clip

            # glow ring on selected
            if dist < 0.45:
                ring_col = Gdk.RGBA()
                ring_col.red=0.50; ring_col.green=0.72; ring_col.blue=1.0; ring_col.alpha=0.85
                bw = 2.5
                snap.append_border(rr, [bw,bw,bw,bw], [ring_col,ring_col,ring_col,ring_col])

            snap.pop()  # opacity
            snap.restore()

# ─── window ───────────────────────────────────────────────────────────────────

class PickerWindow(Adw.ApplicationWindow):
    def __init__(self, app, paths):
        super().__init__(application=app)
        self.set_title("wallpaper")
        self.set_default_size(WIN_W, WIN_H)
        self.set_resizable(False)
        self._applying = False
        self._paths = paths
        self._load_css()
        self._build()

    def _load_css(self):
        css = b"""
        window   { background: #09090c; }
        .bar     { padding: 0 18px 10px 18px; }
        .hint    { color: rgba(160,160,185,0.28); font-family: monospace; font-size: 11px; }
        .status  { color: rgba(140,200,255,0.75); font-family: monospace; font-size: 11px; }
        """
        p = Gtk.CssProvider()
        p.load_from_data(css)
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), p,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

    def _build(self):
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.set_content(root)

        self._car = Carousel(self._paths, self._pick)
        self._car.set_vexpand(True)
        root.append(self._car)

        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        bar.add_css_class("bar")
        hint = Gtk.Label(label="← →  navigate    Enter / double-click  apply    Esc  close")
        hint.add_css_class("hint")
        hint.set_hexpand(True); hint.set_xalign(0)
        bar.append(hint)
        self._lbl = Gtk.Label(label="")
        self._lbl.add_css_class("status")
        bar.append(self._lbl)
        root.append(bar)

    # ── apply ─────────────────────────────────────────────────────────────────

    def _pick(self, path: Path):
        if self._applying:
            return
        self._applying = True
        self._lbl.set_label(f"✓ {path.name}")

        p    = str(path)
        home = str(Path.home())

        # set wallpaper immediately so it feels instant
        subprocess.Popen(
            f"awww img {p!r} --transition-type grow --transition-fps 60 --transition-duration 0.4",
            shell=True
        )

        # rest of theming in background — don't block UI
        threading.Thread(target=self._theme, args=(path,), daemon=True).start()

        # reset after short delay so user can pick another if they want
        GLib.timeout_add(800, self._reset)

    def _theme(self, path: Path):
        sh = lambda cmd: subprocess.run(cmd, shell=True, capture_output=True)
        p    = str(path)
        home = Path.home()
        homes = str(home)
        cava = f"{homes}/.config/cava/config"

        sh(f"wal -i {p!r} -n -q")
        sh(f"cp {homes}/.cache/wal/colors-kitty.conf {homes}/.config/kitty/current-theme.conf")
        sh("kill -USR1 $(pgrep kitty) 2>/dev/null || true")

        # parse wal colors
        colors = {}
        try:
            txt = (home / ".cache/wal/colors.sh").read_text()
            for m in re.finditer(r"(color\d+|background|foreground)='(#[0-9a-fA-F]+)'", txt):
                colors[m.group(1)] = m.group(2)
        except Exception:
            pass

        bg  = colors.get("background", "#0d0d0d")
        fg  = colors.get("foreground", "#c0c0c0")
        c1  = colors.get("color1",  "#333333")
        c2  = colors.get("color2",  "#444444")
        c3  = colors.get("color3",  "#555555")
        c4  = colors.get("color4",  "#666666")
        c6  = colors.get("color6",  "#888888")
        c7  = colors.get("color7",  "#cccccc")

        # cava gradient
        try:
            if c2: sh(f"sed -i \"s/^gradient_color_1 = .*/gradient_color_1 = '{c2}'/\" {cava}")
            if c3: sh(f"sed -i \"s/^gradient_color_2 = .*/gradient_color_2 = '{c3}'/\" {cava}")
        except Exception:
            pass
        sh("pkill -USR2 cava 2>/dev/null || true")

        # ── Vesktop theme ─────────────────────────────────────────────────────
        try:
            vesktop_themes = home / ".config/vesktop/themes"
            vesktop_themes.mkdir(parents=True, exist_ok=True)
            vesktop_css = vesktop_themes / "wal.css"
            vesktop_css.write_text(f"""/**
 * @name wal
 * @description Auto-generated pywal theme for Vesktop/Vencord
 * @version 1.0
 */
:root {{
    --background-primary:       {bg};
    --background-secondary:     {self._darken(bg, 0.04)};
    --background-secondary-alt: {self._darken(bg, 0.08)};
    --background-tertiary:      {self._darken(bg, 0.12)};
    --background-accent:        {c2};
    --background-floating:      {self._darken(bg, 0.06)};
    --background-mobile-primary:   {bg};
    --background-mobile-secondary: {self._darken(bg, 0.06)};
    --channeltextarea-background:  {self._darken(bg, 0.08)};
    --background-modifier-hover:   rgba(255,255,255,0.04);
    --background-modifier-active:  rgba(255,255,255,0.08);
    --background-modifier-selected: rgba(255,255,255,0.06);
    --text-normal:          {fg};
    --text-muted:           {c3};
    --text-link:            {c4};
    --header-primary:       {fg};
    --header-secondary:     {c6};
    --interactive-normal:   {c7};
    --interactive-hover:    {fg};
    --interactive-active:   {fg};
    --interactive-muted:    {c3};
    --brand-experiment:     {c2};
    --brand-experiment-560: {c2};
    --scrollbar-thin-thumb: {c2};
    --scrollbar-auto-thumb: {c2};
    --scrollbar-auto-track: {self._darken(bg, 0.08)};
}}
""")
        except Exception as e:
            print(f"vesktop theme error: {e}", file=sys.stderr)

        # ── AyuGram / Telegram .tdesktop-palette ─────────────────────────────
        try:
            tg_colors = f"""// Auto-generated wal theme for AyuGram
windowBg: {bg};
windowFg: {fg};
windowBgOver: {self._lighten(bg, 0.08)};
windowBgRipple: {c2};
windowFgOver: {fg};
windowSubTextFg: {c3};
windowSubTextFgOver: {c6};
windowBoldFg: {fg};
windowBoldFgOver: {fg};
windowShadowFg: #000000;
windowShadowFgFallback: {bg};
shadowFg: #000000;
slideFadeInShadowFg: #000000;
imageBg: #000000;
imageBgTransparent: #ffffff;
activeButtonBg: {c2};
activeButtonBgOver: {self._lighten(c2, 0.1)};
activeButtonBgRipple: {self._lighten(c2, 0.15)};
activeButtonFg: {fg};
activeButtonFgOver: {fg};
activeButtonSecondaryFg: {fg};
activeButtonSecondaryFgOver: {fg};
activeLineFg: {c2};
activeLineFgError: {c1};
lightButtonBg: {bg};
lightButtonBgOver: {self._lighten(bg, 0.06)};
lightButtonBgRipple: {self._lighten(bg, 0.1)};
lightButtonFg: {c2};
lightButtonFgOver: {c2};
attentionButtonFg: {c1};
attentionButtonFgOver: {c1};
attentionButtonBgOver: {self._lighten(bg, 0.06)};
attentionButtonBgRipple: {self._lighten(bg, 0.1)};
outlineButtonBg: {bg};
outlineButtonBgOver: {self._lighten(bg, 0.06)};
outlineButtonBgRipple: {self._lighten(bg, 0.1)};
outlineButtonFg: {c2};
outlineButtonFgOver: {c2};
menuBg: {self._darken(bg, 0.04)};
menuBgOver: {self._lighten(bg, 0.06)};
menuBgRipple: {self._lighten(bg, 0.1)};
menuIconFg: {c3};
menuIconFgOver: {fg};
menuSubmenuArrowFg: {c3};
menuFgDisabled: {c3};
menuSeparatorFg: {self._lighten(bg, 0.1)};
scrollBarBg: {self._lighten(bg, 0.12)};
scrollBarBgOver: {c2};
scrollBg: {self._darken(bg, 0.04)};
scrollBgOver: {self._darken(bg, 0.04)};
smallCloseIconFg: {c3};
smallCloseIconFgOver: {fg};
radialFg: {fg};
radialBg: #00000056;
placeholderFg: {c3};
placeholderFgActive: {c6};
inputBorderFg: {self._lighten(bg, 0.12)};
filterInputBorderFg: {c2};
filterInputInactiveBg: {self._darken(bg, 0.04)};
checkboxFg: {c2};
sliderBgActive: {c2};
sliderBgInactive: {c3};
tooltipBg: {self._darken(bg, 0.06)};
tooltipFg: {fg};
tooltipBorderFg: {self._lighten(bg, 0.1)};
titleShadow: #000000;
titleBg: {bg};
titleBgActive: {bg};
titleButtonFg: {c3};
titleButtonBg: transparent;
titleButtonFgOver: {fg};
titleButtonBgOver: {self._lighten(bg, 0.08)};
titleButtonCloseFg: {c3};
titleButtonCloseBg: transparent;
titleButtonCloseFgOver: {fg};
titleButtonCloseBgOver: {c1};
titleFg: {fg};
titleFgActive: {fg};
historyBg: {bg};
historyScrollBarBg: {self._lighten(bg, 0.08)};
historyScrollBarBgOver: {c2};
historyScrollBg: {bg};
historyScrollBgOver: {bg};
msgInBg: {self._lighten(bg, 0.06)};
msgInBgSelected: {self._lighten(bg, 0.12)};
msgOutBg: {self._darken(c2, 0.2)};
msgOutBgSelected: {self._darken(c2, 0.1)};
msgSelectOverlay: #0000004c;
msgStickerOverlay: #0000004c;
msgInServiceFg: {c2};
msgInServiceFgSelected: {c2};
msgOutServiceFg: {c6};
msgOutServiceFgSelected: {c6};
msgInShadow: #00000000;
msgOutShadow: #00000000;
msgInShadowSelected: #00000000;
msgOutShadowSelected: #00000000;
msgInDateFg: {c3};
msgInDateFgSelected: {c6};
msgOutDateFg: {c6};
msgOutDateFgSelected: {c6};
msgServiceFg: {fg};
msgServiceBg: #00000060;
msgServiceBgSelected: #00000060;
msgImportantBg: {self._lighten(bg, 0.08)};
msgImportantFg: {c2};
textFlatBg: {self._lighten(bg, 0.08)};
textFlatFg: {fg};
msgCallSuccessInner: {c2};
msgCallFailedInner: {c1};
msgCallCanceledInner: {c3};
msgCallDurationInner: {c6};
msgFileThumbLinkInBg: {self._lighten(bg, 0.1)};
msgFileThumbLinkInBgOver: {self._lighten(bg, 0.14)};
msgFileThumbLinkInBgRipple: {self._lighten(bg, 0.18)};
msgFileThumbLinkOutBg: {c2};
msgFileThumbLinkOutBgOver: {self._lighten(c2, 0.1)};
msgFileThumbLinkOutBgRipple: {self._lighten(c2, 0.15)};
msgFileInBg: {c2};
msgFileInBgOver: {self._lighten(c2, 0.1)};
msgFileInBgRipple: {self._lighten(c2, 0.15)};
msgFileOutBg: {c2};
msgFileOutBgOver: {self._lighten(c2, 0.1)};
msgFileOutBgRipple: {self._lighten(c2, 0.15)};
msgFileNameInFg: {fg};
msgFileNameOutFg: {fg};
msgFileSizeInFg: {c3};
msgFileSizeOutFg: {c6};
msgFileIconFg: {bg};
msgFileIconFgOver: {bg};
msgFileRadialFg: {bg};
msgLinkInFg: {c4};
msgLinkOutFg: {c4};
msgInMonoFg: {fg};
msgOutMonoFg: {fg};
msgInMonoBg: {self._lighten(bg, 0.08)};
msgOutMonoBg: {self._darken(c2, 0.15)};
msgDateImgFg: {fg};
msgDateImgBg: #00000054;
msgDateImgBgOver: #00000074;
msgDateImgBgSelected: #00000094;
sideBarBg: {self._darken(bg, 0.04)};
sideBarBgActive: {self._lighten(bg, 0.08)};
sideBarBgRipple: {self._lighten(bg, 0.12)};
sideBarTextFg: {fg};
sideBarTextFgActive: {fg};
sideBarIconFg: {c3};
sideBarIconFgActive: {c2};
sideBarBadgeBg: {c2};
sideBarBadgeFg: {fg};
"""
            palette_path = home / ".local/share/TelegramDesktop/tdata/wal.tdesktop-palette"
            palette_path.write_text(tg_colors)
        except Exception as e:
            print(f"ayugram theme error: {e}", file=sys.stderr)

        # ── Stylus userstyle for Gemini + YouTube Music ───────────────────────
        try:
            import json
            stylus_dir = home / ".config/stylus"
            stylus_dir.mkdir(parents=True, exist_ok=True)

            site_css = f"""/* wal auto-theme — Gemini + YouTube Music */
:root {{
    --wal-bg:   {bg};
    --wal-fg:   {fg};
    --wal-acc:  {c2};
    --wal-sub:  {c3};
    --wal-brd:  {self._lighten(bg, 0.1)};
}}

body, [data-theme], .app-container,
#app-container, .main-container,
ytmusic-app, ytmusic-app-layout,
.immersive-container, .YtmdApp,
.gb_Ib, .gb_jb, .gb_La {{
    background-color: {bg} !important;
    color: {fg} !important;
}}

mat-card, .mat-card, .card,
ytmusic-card-shelf-renderer,
ytmusic-responsive-list-item-renderer,
.ytmusic-player-bar,
tp-yt-paper-dialog,
ytmusic-popup-container {{
    background-color: {self._lighten(bg, 0.05)} !important;
    color: {fg} !important;
}}

nav, .nav, aside, .sidebar,
ytmusic-nav-bar, ytmusic-guide-renderer, .side-panel {{
    background-color: {self._darken(bg, 0.04)} !important;
}}

input, textarea, [contenteditable], .search-box {{
    background-color: {self._lighten(bg, 0.08)} !important;
    color: {fg} !important;
    border-color: {self._lighten(bg, 0.15)} !important;
}}

a, .link, [class*="accent"],
ytmusic-pivot-bar-item-renderer[selected], .selected {{
    color: {c2} !important;
}}

ytmusic-player-bar #progress-bar {{
    --paper-slider-active-color: {c2} !important;
    --paper-slider-knob-color:   {c2} !important;
}}

::-webkit-scrollbar {{ width: 6px; }}
::-webkit-scrollbar-track {{ background: {self._darken(bg, 0.04)}; }}
::-webkit-scrollbar-thumb {{ background: {c2}; border-radius: 3px; }}"""

            (stylus_dir / "wal-theme.css").write_text(site_css)
        except Exception as e:
            print(f"stylus theme error: {e}", file=sys.stderr)

        sh("pkill -USR2 cava 2>/dev/null || true")
        sh("pywalfox update")
        sh("swaync-client --reload-css")
        sh("pkill swayosd-server; swayosd-server &")
        sh(f"cp {p!r} {homes}/wallpapers/pywallpaper.jpg")
        sh(f"notify-send -a System Wallpaper {path.name!r} -i {p!r}")

    @staticmethod
    def _darken(hex_color: str, amount: float) -> str:
        """Darken a hex color by amount (0-1)."""
        try:
            h = hex_color.lstrip("#")
            r, g, b = int(h[0:2],16), int(h[2:4],16), int(h[4:6],16)
            r = max(0, int(r * (1 - amount)))
            g = max(0, int(g * (1 - amount)))
            b = max(0, int(b * (1 - amount)))
            return f"#{r:02x}{g:02x}{b:02x}"
        except Exception:
            return hex_color

    @staticmethod
    def _lighten(hex_color: str, amount: float) -> str:
        """Lighten a hex color by amount (0-1)."""
        try:
            h = hex_color.lstrip("#")
            r, g, b = int(h[0:2],16), int(h[2:4],16), int(h[4:6],16)
            r = min(255, int(r + (255 - r) * amount))
            g = min(255, int(g + (255 - g) * amount))
            b = min(255, int(b + (255 - b) * amount))
            return f"#{r:02x}{g:02x}{b:02x}"
        except Exception:
            return hex_color

    def _reset(self):
        self._applying = False
        self._lbl.set_label("")
        return False

    def _err(self, msg):
        self._lbl.set_label(f"err: {msg}")
        self._applying = False
        return False


# ─── app ──────────────────────────────────────────────────────────────────────

class App(Adw.Application):
    def __init__(self, paths):
        super().__init__(application_id="io.github.awww_picker",
                         flags=Gio.ApplicationFlags.NON_UNIQUE)
        self._paths = paths
        self.connect("activate", self._on_activate)

    def _on_activate(self, app):
        win = PickerWindow(app, self._paths)
        win.connect("close-request", self._on_close)
        win.present()

    def _on_close(self, win):
        # guaranteed kill — don't rely on GTK cleanup
        LOCK.unlink(missing_ok=True)
        os.kill(os.getpid(), 9)
        return False


# ─── CSS server ───────────────────────────────────────────────────────────────
# Serves ~/.config/stylus/wal-theme.css on http://localhost:6464/wal.css
# so Stylus can auto-update when the file changes.
# Runs as a persistent background daemon independent of the picker window.

CSS_PORT   = 6464
CSS_FILE   = Path.home() / ".config/stylus/wal-theme.css"
SERVER_PID = Path(tempfile.gettempdir()) / "awww-css-server.pid"

def _css_server_loop():
    """Minimal HTTP server — only serves GET /wal.css."""
    import http.server, socketserver

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_): pass  # silence access log
        def do_GET(self):
            if self.path == "/wal.css":
                try:
                    data = CSS_FILE.read_bytes() if CSS_FILE.exists() else b"/* no theme yet */"
                except Exception:
                    data = b"/* read error */"
                self.send_response(200)
                self.send_header("Content-Type", "text/css; charset=utf-8")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            else:
                self.send_response(404)
                self.end_headers()

    # allow reuse so restarts don't hit "address already in use"
    socketserver.TCPServer.allow_reuse_address = True
    with socketserver.TCPServer(("127.0.0.1", CSS_PORT), Handler) as httpd:
        httpd.serve_forever()

def start_css_server():
    """Start the CSS server as a background daemon if not already running."""
    # check if already running
    if SERVER_PID.exists():
        try:
            pid = int(SERVER_PID.read_text().strip())
            os.kill(pid, 0)  # just check existence
            return  # already running
        except (ProcessLookupError, ValueError, OSError):
            SERVER_PID.unlink(missing_ok=True)

    # fork a daemon process
    pid = os.fork()
    if pid == 0:
        # child — become daemon
        os.setsid()
        pid2 = os.fork()
        if pid2 != 0:
            os._exit(0)
        # grandchild — write own pid and serve
        SERVER_PID.write_text(str(os.getpid()))
        try:
            _css_server_loop()
        except Exception as e:
            print(f"css server error: {e}", file=sys.stderr)
        finally:
            SERVER_PID.unlink(missing_ok=True)
        os._exit(0)
    else:
        os.waitpid(pid, 0)  # reap intermediate child

def stop_css_server():
    if SERVER_PID.exists():
        try:
            pid = int(SERVER_PID.read_text().strip())
            os.kill(pid, 15)
            SERVER_PID.unlink(missing_ok=True)
        except Exception:
            pass

# ─── install mode ─────────────────────────────────────────────────────────────

LAUNCHER = """\
#!/bin/bash
# start CSS server for Stylus auto-update (idempotent)
python3 "$HOME/.config/hypr/awww-picker.py" --start-css-server 2>/dev/null &
# open/toggle picker
exec python3 "$HOME/.config/hypr/awww-picker.py" "$@"
"""

def install():
    src  = Path(__file__).resolve()
    dest = Path.home() / ".config/hypr/awww-picker.py"
    sh   = Path.home() / ".config/hypr/wallpaper.sh"
    shutil.copy2(src, dest)
    dest.chmod(0o755)
    sh.write_text(LAUNCHER)
    sh.chmod(0o755)
    print(f"installed → {dest}")
    print(f"launcher  → {sh}")
    print(f"run with  → ~/.config/hypr/wallpaper.sh")

# ─── main ─────────────────────────────────────────────────────────────────────

LOCK = Path(tempfile.gettempdir()) / "awww-picker.pid"

def main():
    if "--install" in sys.argv:
        install()
        return

    if "--start-css-server" in sys.argv:
        start_css_server()
        return

    if "--stop-css-server" in sys.argv:
        stop_css_server()
        return

    # toggle: if already open, close it and exit
    if LOCK.exists():
        try:
            pid = int(LOCK.read_text().strip())
            os.kill(pid, 15)       # SIGTERM — clean shutdown
            LOCK.unlink(missing_ok=True)
            return
        except (ProcessLookupError, ValueError):
            LOCK.unlink(missing_ok=True)  # stale lock, continue

    LOCK.write_text(str(os.getpid()))
    try:
        walls = sorted(
            f for f in WALL_DIR.rglob("*")
            if f.is_file() and f.suffix.lower() in SUPPORTED
        )
        if not walls:
            sys.exit(f"no wallpapers in {WALL_DIR}")

        print(f"{len(walls)} walls", file=sys.stderr)
        sys.exit(App(walls).run(sys.argv))
    finally:
        LOCK.unlink(missing_ok=True)

if __name__ == "__main__":
    main()
