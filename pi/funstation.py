#!/usr/bin/env python3
"""Funstation: launcher backend, app switching (with backgrounding), Xbox pad -> mouse/keyboard, volume OSD."""
import json, logging, os, queue, select, signal, subprocess, threading, time, urllib.parse, urllib.request
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import tkinter as tk

import evdev
import websocket
from evdev import UInput, ecodes as e

ROMS = os.path.expanduser(os.environ.get("ROMS_DIR", "~/roms"))
JELLYFIN = os.environ.get("JELLYFIN_URL", "")
# web apps, each in its own Chromium tab: id -> URL (unset ones are hidden)
WEBAPPS = {k: v for k, v in (("jellyfin", JELLYFIN), ("navidrome", os.environ.get("NAVIDROME_URL", "")),
                           ("gemflix", os.environ.get("GEMFLIX_URL", "https://gemflix.site/"))) if v}
LAUNCHER = "http://localhost:8080/"
CDP = "http://127.0.0.1:9222"  # Chromium remote debugging, localhost only
COVERS = os.path.expanduser("~/.cache/funstation/covers")
# N64 ROMs can be launched by name but aren't listed on the launcher yet (not in SYSTEMS)
N64 = (".z64", ".n64", ".v64")
SYSTEMS = {".gba": "Nintendo - Game Boy Advance", ".gbc": "Nintendo - Game Boy Color", ".gb": "Nintendo - Game Boy"}

fg = "launcher"      # what's on screen: launcher | <web app id> | <rom file>
bg = []              # backgrounded apps, most recent last
games_running = {}   # rom file -> emulator Popen
lock = threading.RLock()
log = logging.getLogger("funstation")
osd = queue.Queue()  # volume levels for the on-screen overlay
osk_at = None        # on-screen keyboard: selected (row, col) while it's up, None when hidden
osk_q = queue.Queue()  # osk_at changes for the Tk thread to draw

kbd = UInput({e.EV_KEY: list(range(1, 249))}, name="funstation-kbd")
mouse = UInput({e.EV_KEY: [e.BTN_LEFT, e.BTN_RIGHT, e.BTN_MIDDLE],
                e.EV_REL: [e.REL_X, e.REL_Y, e.REL_WHEEL, e.REL_HWHEEL]}, name="funstation-mouse")


def games():
    roms = [f for f in os.listdir(ROMS) if os.path.splitext(f)[1].lower() in SYSTEMS] if os.path.isdir(ROMS) else []
    return [{"file": f, "name": os.path.splitext(f)[0].split(" (")[0]} for f in sorted(roms)]


def cover(rom):
    """Local <rom>.png/.jpg next to the ROM, else libretro box art (cached)."""
    base, ext = os.path.splitext(rom)
    for c in (os.path.join(ROMS, base + x) for x in (".png", ".jpg")):
        if os.path.exists(c):
            return c
    cached = os.path.join(COVERS, base + ".png")
    if not os.path.exists(cached):
        name = "".join("_" if ch in '&*/:`<>?\\|"' else ch for ch in base)
        url = "https://thumbnails.libretro.com/%s/Named_Boxarts/%s.png" % (
            urllib.parse.quote(SYSTEMS[ext.lower()]), urllib.parse.quote(name))
        try:
            data = urllib.request.urlopen(url, timeout=10).read()
        except OSError:
            return None
        os.makedirs(COVERS, exist_ok=True)
        with open(cached, "wb") as f:
            f.write(data)
    return cached


# --- Chromium tabs (the launcher and each web app live in separate tabs) ----------
def cdp(path, method="GET"):
    with urllib.request.urlopen(urllib.request.Request(CDP + path, method=method), timeout=5) as r:
        return r.read()  # JSON for /json/list, plain text for /json/activate


def tab(prefix):
    return next((t for t in json.loads(cdp("/json/list")) if t["type"] == "page" and t["url"].startswith(prefix)), None)


def js(t, expr):
    ws = websocket.create_connection(t["webSocketDebuggerUrl"], timeout=5, suppress_origin=True)
    ws.send(json.dumps({"id": 1, "method": "Runtime.evaluate", "params": {"expression": expr, "returnByValue": True}}))
    reply = json.loads(ws.recv())
    ws.close()
    return reply.get("result", {}).get("result", {}).get("value")


def frames(t):
    """The tab plus its out-of-process iframes, e.g. the video player Gemflix embeds from another site.
    Not workers: Jellyfin's never answers Runtime.evaluate, so every pause used to wait out the 5 s timeout."""
    targets, ids = [x for x in json.loads(cdp("/json/list")) if x["type"] in ("page", "iframe")], {t["id"]}
    while True:
        more = {x["id"] for x in targets if x.get("parentId") in ids} - ids
        if not more:
            return [x for x in targets if x["id"] in ids]
        ids |= more


def raise_window(*search):
    # look the id up first: chained "xdotool search ... windowactivate" silently does nothing under matchbox
    ids = subprocess.run(["xdotool", "search", *search], capture_output=True, text=True).stdout.split()
    if ids:
        subprocess.run(["xdotool", "windowactivate", ids[-1]], stderr=subprocess.DEVNULL)


def show_tab(url):
    raise_window("--name", " - Chromium$")  # the browser window (Chromium also has unnamed helper windows)
    t = tab(url)
    if t:
        return cdp("/json/activate/" + t["id"])
    cdp("/json/new?" + url, "PUT")
    if url == JELLYFIN:
        threading.Thread(target=jellyfin_tv_layout, daemon=True).start()


def jellyfin_tv_layout():
    """Jellyfin's TV layout gives D-pad (arrow key) navigation; it's a per-origin localStorage setting."""
    for _ in range(30):
        time.sleep(1)
        try:
            js(tab(JELLYFIN), "localStorage.getItem('layout')!=='tv'&&(localStorage.setItem('layout','tv'),location.reload())")
            return
        except Exception:
            pass


def close_popups():
    """Sites (Gemflix) open gambling ad tabs on clicks and key presses: close every page that isn't ours."""
    ours = (LAUNCHER, *WEBAPPS.values())
    ads = [t for t in json.loads(cdp("/json/list"))
           if t["type"] == "page" and t["url"].startswith("http") and not t["url"].startswith(ours)]
    for t in ads:
        log.info("closing popup %s", t["url"])
        cdp("/json/close/" + t["id"])
    with lock:
        if ads and fg not in games_running:
            show_tab(WEBAPPS.get(fg, LAUNCHER))  # back to the app (reopened if the ad replaced its own tab)


def popup_loop():
    while True:
        time.sleep(1)
        try:
            close_popups()
        except OSError:
            pass


# --- apps: "launcher", a web app id, or a ROM file name --------------------------------
def running():
    try:
        urls = [t["url"] for t in json.loads(cdp("/json/list")) if t["type"] == "page"]
    except OSError:
        urls = []
    return [a for a, u in WEBAPPS.items() if any(x.startswith(u) for x in urls)] + list(games_running)


def suspend(app):
    """Backgrounded apps go quiet: games are frozen, web app media is paused."""
    if app in games_running:
        games_running[app].send_signal(signal.SIGSTOP)
    elif app in WEBAPPS:
        threading.Thread(target=pause_media, args=(app,), daemon=True).start()


def pause_media(app):
    """Off the lock: a busy page can take seconds to answer (CDP times out after 5 s) and must not hold up switching."""
    try:
        for t in frames(tab(WEBAPPS[app])):
            if fg == app:  # brought back meanwhile
                return
            js(t, "document.querySelectorAll('video,audio').forEach(m=>m.pause())")
    except Exception as ex:
        log.info("pausing %s failed: %r", app, ex)


def emulator(rom):
    return ["/opt/funstation/n64/play"] if rom.lower().endswith(N64) else ["mgba", "-f"]


def open_app(app, why=""):
    global fg
    log.info("open %s (fg=%s bg=%s) %s", app, fg, bg, why)
    if osk_at:
        osk_show(None)
    with lock:
        if app in games_running:
            games_running[app].send_signal(signal.SIGCONT)
            raise_window("--pid", str(games_running[app].pid))
        elif app in WEBAPPS:
            show_tab(WEBAPPS[app])
        elif app == "launcher":
            show_tab(LAUNCHER)
        elif app in os.listdir(ROMS):
            p = games_running[app] = subprocess.Popen([*emulator(app), os.path.join(ROMS, app)])
            threading.Thread(target=watch_game, args=(app, p), daemon=True).start()
        else:
            return
        prev, fg = fg, app  # the new app is already on screen: quieting the old one can't delay it
        if prev not in ("launcher", app):  # re-opening the current app just re-shows it (e.g. after a Chromium restart)
            suspend(prev)
            bg.append(prev)
        if app in bg:
            bg.remove(app)


def close_app(app):
    with lock:
        if app in games_running:
            p = games_running.pop(app)
            p.send_signal(signal.SIGCONT)  # a frozen process can't handle SIGTERM
            p.terminate()  # SDL quits cleanly on SIGTERM; mGBA flushes the battery save
            if app.lower().endswith(N64):
                threading.Thread(target=reap, args=(app, p), daemon=True).start()
        elif app in WEBAPPS:
            t = tab(WEBAPPS[app])
            if t:
                cdp("/json/close/" + t["id"])
        if app in bg:
            bg.remove(app)
        if fg == app:
            open_app("launcher")


def reap(app, p):
    """Wait for a game told to quit. A hung N64 core never handles SIGTERM, so it's killed after 10 s (RetroArch saves
    every 10 s); mGBA only saves as it quits, so it never is."""
    try:
        p.wait(timeout=10)
    except subprocess.TimeoutExpired:
        if not app.lower().endswith(N64):
            raise
        log.warning("killing hung %s", app)
        p.kill()


def watch_game(app, p):
    global fg
    p.wait()
    with lock:
        if games_running.get(app) is p:
            del games_running[app]
        if app in bg:
            bg.remove(app)
        if fg == app:
            fg = "launcher"  # it's gone; nothing to suspend
            show_tab(LAUNCHER)


home_busy = threading.Lock()
home_done = 0.0


def home():
    """Xbox button: background the current app and show the launcher; from the launcher, resume the last app."""
    global home_done
    # Drop presses that land while a switch is still running or right after one: queued up, each would flip
    # launcher <-> app again, and Bluetooth sometimes delivers one press twice a few ms apart.
    if time.monotonic() - home_done < 0.5 or not home_busy.acquire(blocking=False):
        return log.info("xbox press dropped")
    try:
        with lock:
            if fg != "launcher":
                open_app("launcher", "xbox")
            elif bg:
                open_app(bg[-1], "xbox resume")
    finally:
        home_done = time.monotonic()
        home_busy.release()


def restore():
    """After a restart (deploy, crash) the web apps are still open in Chromium: go home and keep them resumable,
    or the screen shows an app while fg says launcher and the Xbox button does nothing."""
    bg[:] = running()
    try:
        show_tab(LAUNCHER)
    except OSError:
        return  # Chromium isn't up yet (boot): it opens on the launcher anyway
    for a in bg:
        suspend(a)


def reboot():
    """Let even paused games flush their saves before asking systemd to reboot."""
    with lock:
        games = list(games_running.items())
        for _, p in games:
            p.send_signal(signal.SIGCONT)
            p.terminate()
        for app, p in games:
            reap(app, p)
        subprocess.run(["sudo", "-n", "systemctl", "reboot"], check=True, capture_output=True, timeout=10)


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui"), **kw)

    def send_json(self, obj, status=200):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/api/state":
            return self.send_json({"games": games(), "apps": list(WEBAPPS), "running": running()})
        if self.path.startswith("/cover/"):
            c = cover(os.path.basename(urllib.parse.unquote(self.path[7:])))
            if not c:
                return self.send_error(404)
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg" if c.endswith(".jpg") else "image/png")
            self.send_header("Cache-Control", "max-age=86400")
            self.end_headers()
            with open(c, "rb") as f:
                return self.wfile.write(f.read())
        super().do_GET()

    def do_POST(self):
        if self.path == "/api/reboot":
            # A site opened in another tab must not be able to reboot the Pi.
            if self.headers.get("Origin") not in (None, "http://localhost:8080", "http://127.0.0.1:8080"):
                return self.send_error(403)
            try:
                reboot()
            except (OSError, subprocess.SubprocessError):
                log.exception("Reboot failed")
                return self.send_json({"error": "Could not reboot. Check that games have closed and reboot permission is available."}, 500)
            return self.send_json({"ok": True})
        if self.path == "/api/launch":
            app = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["app"]
            threading.Thread(target=open_app, args=(app, "from launcher page"), daemon=True).start()
            return self.send_json({"ok": True})
        if self.path == "/api/close":
            close_app(json.loads(self.rfile.read(int(self.headers["Content-Length"])))["app"])
            return self.send_json({"ok": True})
        if self.path == "/api/home":  # same as the Xbox button
            threading.Thread(target=home, daemon=True).start()
            return self.send_json({"ok": True})
        self.send_error(404)

    def log_message(self, *a):
        pass


# --- controller -> mouse/keyboard -------------------------------------------------
BUTTONS = {  # pad button -> (device, key)
    e.BTN_NORTH: (kbd, e.KEY_SPACE),                # X: play/pause
    e.BTN_WEST: (mouse, e.BTN_RIGHT),               # Y: right click
    e.BTN_START: (kbd, e.KEY_ENTER),                # Menu: enter
    e.BTN_SELECT: (kbd, e.KEY_ESC),                 # View: escape
}
HATS = {(e.ABS_HAT0X, -1): e.KEY_LEFT, (e.ABS_HAT0X, 1): e.KEY_RIGHT,
        (e.ABS_HAT0Y, -1): e.KEY_UP, (e.ABS_HAT0Y, 1): e.KEY_DOWN}
GUIDE = (e.BTN_MODE, e.KEY_HOMEPAGE)
VOLUME = {e.BTN_TL: "5%-", e.BTN_TR: "5%+"}  # LB/RB outside games; Xbox + D-pad up/down everywhere
SPEED, SCROLL, DEAD = 1400.0, 12.0, 0.15  # px/s, notches/s at full tilt, stick deadzone


# --- on-screen keyboard: D-pad picks a key, A types it into whatever has focus -----------
OSK = [list(r) for r in ("1234567890", "qwertyuiop", "asdfghjkl'", "zxcvbnm,.-")] + [["space", "⌫", "enter"]]
OSK_CODES = {"space": e.KEY_SPACE, "⌫": e.KEY_BACKSPACE, "enter": e.KEY_ENTER,
             "'": e.KEY_APOSTROPHE, ",": e.KEY_COMMA, ".": e.KEY_DOT, "-": e.KEY_MINUS}
OSK_PAD = {e.BTN_EAST: "⌫", e.BTN_NORTH: "space", e.BTN_START: "enter",  # B, X, Menu
           e.BTN_SELECT: None, e.BTN_WEST: None, e.BTN_THUMBL: None, e.BTN_THUMBR: None}  # View, Y, stick press: hide
EDITABLE = ("(a => a.isContentEditable || a.matches('textarea, input:not([type=button],[type=checkbox],"
            "[type=radio],[type=submit],[type=range],[type=file])'))(document.activeElement)")


def osk_show(at):
    global osk_at
    osk_at = at
    osk_q.put(at)


def osk_event(ev):
    """While the keyboard is up it takes D-pad and button presses; returns False for the ones it leaves alone."""
    r, c = osk_at
    if ev.type == e.EV_ABS and ev.code in (e.ABS_HAT0X, e.ABS_HAT0Y) and ev.value:
        if ev.code == e.ABS_HAT0X:
            c = (c + ev.value) % len(OSK[r])
        else:  # rows differ in length: keep the same relative position
            n = (r + ev.value) % len(OSK)
            r, c = n, round(c * (len(OSK[n]) - 1) / (len(OSK[r]) - 1))
        osk_show((r, c))
    elif ev.type == e.EV_KEY and ev.value == 1 and (ev.code == e.BTN_SOUTH or ev.code in OSK_PAD):
        key = OSK[r][c] if ev.code == e.BTN_SOUTH else OSK_PAD[ev.code]
        if key:
            tap(OSK_CODES.get(key) or getattr(e, "KEY_" + key.upper()))
        if not key or key == "enter":
            osk_show(None)
    else:
        return False
    return True


def osk_auto():
    """A put focus on a text field (e.g. a search box): bring the keyboard up."""
    time.sleep(0.5)  # let the click land, or the page navigate and autofocus
    try:
        if osk_at is None and fg in WEBAPPS and js(tab(WEBAPPS[fg]), EDITABLE):
            osk_show((1, 0))
    except Exception:
        pass


def tap(*keys):
    for k in keys:
        kbd.write(e.EV_KEY, k, 1)
    for k in reversed(keys):
        kbd.write(e.EV_KEY, k, 0)
    kbd.syn()


def volume(step):
    subprocess.run(["wpctl", "set-volume", "-l", "1.0", "@DEFAULT_AUDIO_SINK@", step], stderr=subprocess.DEVNULL)
    out = subprocess.run(["wpctl", "get-volume", "@DEFAULT_AUDIO_SINK@"], capture_output=True, text=True).stdout
    try:
        osd.put(float(out.split()[1]))
    except (IndexError, ValueError):
        pass


def find_pads():
    pads = []
    for p in evdev.list_devices():
        d = evdev.InputDevice(p)
        if "funstation" not in d.name and ("Xbox" in d.name or "Controller" in d.name):
            pads.append(d)
    return pads


def pad_loop():
    pads, grabbed, axes, hat, acc = [], None, {}, {}, [0.0] * 4
    guide_held = guide_combo = False
    a_key = None  # what A is currently holding down: Enter after D-pad navigation, click after stick movement
    nav = "dpad"  # activate the highlighted item until the user moves the mouse stick
    last = time.monotonic()
    while True:
        if not pads:
            pads, grabbed = find_pads(), None
            if not pads:
                time.sleep(2)
                continue
        want = fg not in games_running  # grab outside games so Chromium/Jellyfin don't see the raw gamepad; release for mGBA
        if grabbed != want:
            if not want:  # handing the pad to a game: release anything we're holding, or it sticks (and auto-repeats)
                for dev in (kbd, mouse):
                    for key in dev.capabilities()[e.EV_KEY]:
                        dev.write(e.EV_KEY, key, 0)
                    dev.syn()
                hat, a_key = {}, None
            for d in pads:
                try:
                    d.grab() if want else d.ungrab()
                except OSError:
                    pass
            grabbed = want
        r, _, _ = select.select(pads, [], [], 1 / 60)
        try:
            for d in r:
                for ev in d.read():
                    if ev.type == e.EV_KEY and ev.code in GUIDE and ev.value in (0, 1):
                        log.info("xbox %s from %s", "down" if ev.value else "up", d.path)
                        if ev.value:
                            guide_held, guide_combo = True, False
                        else:
                            guide_held = False
                            if not guide_combo:
                                threading.Thread(target=home, daemon=True).start()  # tap = home; hold + D-pad = volume
                    elif guide_held and ev.type == e.EV_ABS and ev.code == e.ABS_HAT0Y and ev.value:
                        volume("5%+" if ev.value < 0 else "5%-")
                        guide_combo = True
                    elif not want:
                        continue
                    elif osk_at is not None and osk_event(ev):
                        continue
                    elif ev.type == e.EV_KEY and ev.code in (e.BTN_THUMBL, e.BTN_THUMBR) and ev.value == 1:
                        osk_show((1, 0))
                    elif ev.type == e.EV_KEY and ev.code == e.BTN_SOUTH and ev.value in (0, 1):
                        if ev.value:
                            a_key = (kbd, e.KEY_ENTER) if nav == "dpad" else (mouse, e.BTN_LEFT)
                        if a_key:
                            a_key[0].write(e.EV_KEY, a_key[1], ev.value)
                            a_key[0].syn()
                        if not ev.value:
                            threading.Thread(target=osk_auto, daemon=True).start()
                    elif ev.type == e.EV_KEY and ev.code == e.BTN_WEST and ev.value == 1 and fg == "launcher":
                        tap(e.KEY_DELETE)  # Y in the launcher: close the selected app
                    elif ev.type == e.EV_KEY and ev.code in VOLUME and ev.value == 1:
                        volume(VOLUME[ev.code])
                    elif ev.type == e.EV_KEY and ev.code == e.BTN_EAST and ev.value == 1:
                        tap(e.KEY_LEFTALT, e.KEY_LEFT)  # B: back
                    elif ev.type == e.EV_KEY and ev.code in BUTTONS and ev.value in (0, 1):
                        dev, key = BUTTONS[ev.code]
                        dev.write(e.EV_KEY, key, ev.value)
                        dev.syn()
                    elif ev.type == e.EV_ABS and ev.code in (e.ABS_HAT0X, e.ABS_HAT0Y):
                        if hat.get(ev.code):
                            kbd.write(e.EV_KEY, HATS[ev.code, hat[ev.code]], 0)
                        if ev.value:
                            kbd.write(e.EV_KEY, HATS[ev.code, ev.value], 1)
                            nav = "dpad"
                        kbd.syn()
                        hat[ev.code] = ev.value
                    elif ev.type == e.EV_ABS:
                        info = d.absinfo(ev.code)
                        mid, half = (info.max + info.min) / 2, (info.max - info.min) / 2
                        v = (ev.value - mid) / half if half else 0
                        axes[ev.code] = 0 if abs(v) < DEAD else v
        except OSError:  # controller went away
            pads, axes, hat = [], {}, {}
            continue
        now = time.monotonic()
        dt, last = min(now - last, 0.1), now
        if not want:
            continue
        # BLE Xbox pads report the right stick as Z/RZ, USB (xpad) as RX/RY
        rx, ry = (e.ABS_RX, e.ABS_RY) if e.ABS_RX in axes else (e.ABS_Z, e.ABS_RZ)
        vel = [axes.get(e.ABS_X, 0), axes.get(e.ABS_Y, 0), axes.get(rx, 0), axes.get(ry, 0)]
        for i, v in enumerate(vel):
            acc[i] += v * abs(v) * (SPEED if i < 2 else SCROLL) * dt  # quadratic curve: fine control near center
        sent = False
        for code, i in [(e.REL_X, 0), (e.REL_Y, 1), (e.REL_HWHEEL, 2), (e.REL_WHEEL, 3)]:
            n = int(acc[i])
            if n:
                mouse.write(e.EV_REL, code, -n if code == e.REL_WHEEL else n)
                acc[i] -= n
                sent = True
                if i < 2:
                    nav = "mouse"
        if sent:
            mouse.syn()


# --- volume overlay (Tk owns the main thread) ------------------------------------
def overlay():
    root = tk.Tk()
    root.withdraw()
    root.overrideredirect(True)
    root.attributes("-topmost", True)
    sw = root.winfo_screenwidth()
    w, h = sw // 4, sw // 22
    root.geometry("%dx%d+%d+%d" % (w, h, (sw - w) // 2, h // 2))
    c = tk.Canvas(root, width=w, height=h, bg="#0d0f1a", highlightthickness=0)
    c.pack()
    font = ("DejaVu Sans", -(h // 3), "bold")
    hide_at = [0.0]

    def poll():
        try:
            level = osd.get_nowait()
        except queue.Empty:
            if hide_at[0] and time.monotonic() > hide_at[0]:
                root.withdraw()
                hide_at[0] = 0
        else:
            pad, bar = h // 4, h // 6
            c.delete("all")
            c.create_text(pad, h // 2, text="%d%%" % round(level * 100), fill="#eef0ff", font=font, anchor="w")
            x0 = w // 3
            c.create_rectangle(x0, (h - bar) // 2, w - pad, (h + bar) // 2, fill="#1a1e33", outline="")
            c.create_rectangle(x0, (h - bar) // 2, x0 + (w - pad - x0) * min(level, 1), (h + bar) // 2, fill="#ffcc33", outline="")
            root.deiconify()
            root.lift()
            hide_at[0] = time.monotonic() + 1.5
        root.after(50, poll)

    # on-screen keyboard, along the bottom of the screen
    kb = tk.Toplevel(root)
    kb.withdraw()
    kb.overrideredirect(True)
    kb.attributes("-topmost", True)
    u = sw // 22  # key height; the 10-key rows are 10 of these wide
    kw, kh = u * 10, u * len(OSK)
    kb.geometry("%dx%d+%d+%d" % (kw, kh, (sw - kw) // 2, root.winfo_screenheight() - kh - u // 3))
    kc = tk.Canvas(kb, width=kw, height=kh, bg="#0d0f1a", highlightthickness=0)
    kc.pack()
    kfont = ("DejaVu Sans", -(u // 3), "bold")

    def draw_osk():
        at = None
        while not osk_q.empty():
            at = osk_q.get_nowait()  # only the latest state matters
        if at is None:
            return kb.withdraw()
        kc.delete("all")
        for r, row in enumerate(OSK):
            w = kw / len(row)
            for c, k in enumerate(row):
                on = (r, c) == at
                kc.create_rectangle(c * w + 4, r * u + 4, (c + 1) * w - 4, (r + 1) * u - 4,
                                    fill="#ffcc33" if on else "#1a1e33", outline="")
                kc.create_text((c + .5) * w, (r + .5) * u, text=k, font=kfont, fill="#0d0f1a" if on else "#eef0ff")
        kb.deiconify()
        kb.lift()

    def poll_osk():
        if not osk_q.empty():
            draw_osk()
        root.after(30, poll_osk)

    poll()
    poll_osk()
    root.mainloop()


if __name__ == "__main__":
    logging.basicConfig(filename=os.path.expanduser("~/.cache/funstation/log"), level=logging.INFO,
                        format="%(asctime)s %(threadName)s %(message)s")
    threading.Thread(target=pad_loop, daemon=True).start()
    threading.Thread(target=popup_loop, daemon=True).start()
    threading.Thread(target=ThreadingHTTPServer(("127.0.0.1", 8080), Handler).serve_forever, daemon=True).start()
    restore()
    overlay()
