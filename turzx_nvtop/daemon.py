"""Main loop: follow nvstats, rotate screens, push only the changed pixels to the LCD."""

import argparse
import math
import os
import signal
import threading
import time

from . import __version__, smartcool
from .config import Config
from .idle import IdlePolicy
from .lcd import Display, LcdError, Turzx, find_port
from .render import RENDERERS, View
from .source import State, follow


def log(msg):
    print(f"turzx-nvtop: {msg}", flush=True)


def make_state(cfg):
    pw = 471 - 8 + 1
    # enough samples to fill the graph at the fastest rate nvstats allows (0.25 s)
    hist_len = int(pw / max(0.1, cfg.f("graph", "px_per_second")) / 0.25) + 2
    limits = {
        "power_max_w": cfg.f("limits", "power_max_w"),
        "temp_max_c": cfg.f("limits", "temp_max_c"),
    }
    return State(limits, hist_len)


def demo_state(cfg):
    """Synthetic data so screens can be previewed without nvstats or hardware."""
    st = make_state(cfg)
    for i in range(240):
        st.push(
            t=time.monotonic() - (239 - i),
            s={
                "host": "DEMO-HOST",
                "seq": i,
                "version": "0.3.0",
                "gpu": {
                    "name": "AMD Radeon 8060S Graphics",
                    "driver": "7.1.9",
                    "util": 50 + 45 * math.sin(i / 17),
                    "mem_used": 30000 + 20000 * math.sin(i / 53),
                    "mem_total": 79872,
                    "temp": 52 + 14 * math.sin(i / 29),
                    "power_w": 60 + 40 * math.sin(i / 11),
                    "power_cap_w": None,
                    "clock_gfx": 2100,
                    "clock_gfx_max": 2900,
                },
                "npu": {
                    "present": True,
                    "readable": True,
                    "name": "RyzenAI-npu5",
                    "util": max(0.0, 100 * math.sin(i / 23)),
                    "clock_mhz": 1800,
                },
                "sys": {
                    "cpu": 20 + 15 * math.sin(i / 7),
                    "ram_used": 40 * 2**30,
                    "ram_total": 92 * 2**30,
                    "load1": 1.2,
                },
                "schema": 2,
                "tasks": [
                    {
                        "pid": 3111,
                        "process": {
                            "name": "llama-server",
                            "user": "aistack",
                            "unit": "llama-router.service",
                            "cmdline": "llama-server -m llama-3-8b-instruct --port 8082 --ctx-size 262144 --parallel 2",
                            "rss_kb": 3400000,
                            "threads": 16,
                            "cpu_pct": 12.0,
                        },
                        "gpu": {"pct": 34.0, "vram_kb": 6200000, "types": ["compute"]},
                        "task": {
                            "category": "llm",
                            "engine": "llama",
                            "title": "llama.cpp [llama-3-8b-instruct]",
                            "model": "llama-3-8b-instruct",
                            "backend": None,
                            "port": "8082",
                            "alias": None,
                            "flags": {"ctx-size": "262144", "parallel": "2"},
                        },
                        "style": {"color": "#4d9fff"},
                    },
                    {
                        "pid": 4242,
                        "process": {
                            "name": "flm",
                            "user": "dae51d",
                            "unit": None,
                            "cmdline": "flm run qwen3.5:9b",
                            "rss_kb": 2350000,
                            "threads": 4,
                            "cpu_pct": 5.0,
                        },
                        "gpu": {"pct": 84.0, "vram_kb": None, "types": ["npu"]},
                        "task": {
                            "category": "llm",
                            "engine": "flm",
                            "title": "FastFlowLM [qwen3.5:9b]",
                            "model": "qwen3.5:9b",
                            "backend": None,
                            "port": "8001",
                            "alias": None,
                            "flags": {},
                        },
                        "style": {"color": "#ec60a0"},
                    },
                    {
                        "pid": 5150,
                        "process": {
                            "name": "comfyui",
                            "user": "dae51d",
                            "unit": None,
                            "cmdline": "python main.py --listen",
                            "rss_kb": 524288,
                            "threads": 12,
                            "cpu_pct": 8.0,
                        },
                        "gpu": {"pct": 88.0, "vram_kb": 8388608, "types": ["compute"]},
                        "task": {
                            "category": "gpu",
                            "engine": None,
                            "title": "comfyui",
                            "model": None,
                            "backend": None,
                            "port": None,
                            "alias": None,
                            "flags": {},
                        },
                        "style": {"color": None},
                    },
                ],
                "ollama_models": [],
            },
        )
    return st


class Scheduler:
    """Which screen is up now, and when to redraw it."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.names = cfg.screens()
        self.idx = 0
        self.since = time.monotonic()

    def current(self, now):
        name = self.names[self.idx]
        dur = self.cfg.f("screens", f"{name}_seconds")
        if len(self.names) > 1 and now - self.since >= dur:
            self.idx = (self.idx + 1) % len(self.names)
            self.since = now
            return self.names[self.idx], True
        return name, False

    def countdown(self, now):
        """Fraction of the current screen's time left, or None (single screen / bar disabled)."""
        if len(self.names) < 2 or not self.cfg.b("screens", "countdown_bar"):
            return None
        dur = self.cfg.f("screens", f"{self.names[self.idx]}_seconds")
        return 1.0 - (now - self.since) / dur if dur > 0 else None

    def refresh(self, name):
        return self.cfg.f(name, "refresh_seconds")


def open_lcd(cfg):
    """Open whichever supported panel is present: the Turzx (serial) or the SmartCool (USB bulk).
    ``[display] backend`` pins one; ``auto`` prefers the Turzx if both are plugged in."""
    backend = cfg.s("display", "backend")
    port_cfg = cfg.s("display", "port")
    path = None if port_cfg == "auto" else port_cfg
    if backend == "auto":
        if path is not None or find_port() is not None:
            backend = "turzx"
        elif smartcool.find_device() is not None:
            backend = "smartcool"
        else:
            raise LcdError(
                "display not found (Turzx 1a86:5722 or SmartCool 2a55:9990); waiting for it to be plugged in"
            )
    if backend == "smartcool":
        return smartcool.SmartCool()
    if path is None and find_port() is None:
        raise LcdError(
            "display not found (USB 1a86:5722); waiting for it to be plugged in"
        )
    return Turzx(path)


def make_display(lcd):
    return (
        smartcool.FullFrameDisplay(lcd)
        if isinstance(lcd, smartcool.SmartCool)
        else Display(lcd)
    )


def connect(cfg, stop):
    """Open the panel, retrying until it appears. Logs only when the situation changes
    (unplugged, permission denied, ...), not on every retry, so an unplugged screen is quiet."""
    last_msg = None
    while not stop.is_set():
        try:
            lcd = open_lcd(cfg)
            if cfg.b("display", "sync_on_start"):
                lcd.sync()
            lcd.set_orientation(
                cfg.orientation(
                    "smartcool" if isinstance(lcd, smartcool.SmartCool) else "turzx"
                )
            )
            lcd.set_brightness(cfg.i("display", "brightness"))
            lcd.screen_on()
            log(f"display ready on {lcd.path}")
            stop.wait(
                cfg.f("display", "settle_seconds")
            )  # a freshly enumerated panel may drop early data
            return lcd
        except Exception as e:
            # deliberately not just LcdError: a pyusb USBError, a bad config value or a port vanishing
            # mid-open must keep the loop retrying rather than killing the service. On 2026-12-06 the panel
            # sat on its built-in demo screen for 36 minutes after an unplug/replug because the reconnect
            # path logged nothing and never retried.
            if str(e) != last_msg:
                log(f"{type(e).__name__}: {e}")
                last_msg = str(e)
            elif cfg is not None and cfg.b("display", "verbose_retry"):
                # opt-in so a quiet unplugged screen stays quiet, but a stuck retry can be diagnosed
                log(f"still waiting for the display ({type(e).__name__}: {e})")
            stop.wait(2)
    return None


class SleepGate:
    """The machine is about to sleep or hibernate (SIGUSR1) / has woken up (SIGUSR2).

    The systemd sleep hook (packaging/turzx-nvtop-sleep) sends these and, before sleeping, waits for the
    ``<pidfile>.blank`` marker, so the panel is dark before the machine stops. A powered-but-idle
    panel keeps its last image on screen for hours, which burns in."""

    def __init__(self, wake, directory=None):
        self.sleeping = threading.Event()
        self.wake = wake  # shared with the main loop: set to interrupt its waits
        d = (
            directory
            if directory is not None
            else os.environ.get("RUNTIME_DIRECTORY")
            or os.environ.get("XDG_RUNTIME_DIR")
        )
        d = d.split(":")[0] if d else None
        self.pidfile = os.path.join(d, "turzx-nvtop.pid") if d else None
        self.blank_marker = self.pidfile + ".blank" if self.pidfile else None

    def enter(self, *_):
        self.sleeping.set()
        self.wake.set()

    def leave(self, *_):
        self.sleeping.clear()
        self.wake.set()

    def _touch(self, path, make):
        if not path:
            return
        try:
            if make:
                open(path, "w").close()
            elif os.path.exists(path):
                os.remove(path)
        except OSError:
            pass  # best effort: a missing marker only delays the hook (3 s cap)

    def register(self):
        if self.pidfile:
            self._touch(self.blank_marker, False)
            try:
                with open(self.pidfile, "w") as f:
                    f.write(str(os.getpid()))
            except OSError:
                self.pidfile = self.blank_marker = None

    def unregister(self):
        self._touch(self.blank_marker, False)
        self._touch(self.pidfile, False)

    def mark_blank(self, blank):
        self._touch(self.blank_marker, blank)


def run(cfg):
    stop = threading.Event()
    wake = (
        threading.Event()
    )  # set by stop and by the sleep signals: ends the loop's waits early
    gate = SleepGate(wake)

    def on_stop(*_):
        stop.set()
        wake.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, on_stop)
    signal.signal(signal.SIGUSR1, gate.enter)
    signal.signal(signal.SIGUSR2, gate.leave)
    gate.register()
    state = make_state(cfg)
    threading.Thread(
        target=follow,
        args=(cfg.s("nvstats", "url"), cfg.s("nvstats", "token"), state, stop),
        daemon=True,
    ).start()
    log(
        f"v{__version__}, nvstats at {cfg.s('nvstats', 'url')}, config {cfg.path or '(defaults)'}"
    )
    sched = Scheduler(cfg)
    full_every = cfg.f("display", "full_refresh_seconds")
    idle_policy = None
    if cfg.b("idle", "enabled"):
        idle_policy = IdlePolicy(
            cfg.f("idle", "below_pct"),
            cfg.f("idle", "above_pct"),
            cfg.f("idle", "after_seconds"),
            cfg.f("idle", "stale_seconds"),
        )
    lcd = None
    blanked = False
    idle_off = False  # we believe the panel is currently blank
    try:
        while not stop.is_set():
            if gate.sleeping.is_set():
                if not blanked:
                    log("going to sleep: blanking the display")
                    if lcd is not None:
                        try:
                            lcd.screen_off()
                        except LcdError:
                            pass  # a panel we cannot reach is not showing our image either
                    blanked = True
                    gate.mark_blank(True)
                wake.wait(1.0)
                wake.clear()
                continue
            if blanked:
                blanked = False
                gate.mark_blank(False)
                if idle_policy is not None and idle_policy.update(
                    time.monotonic(), *state.util_now()
                ):
                    log("woke up: still idle, the display stays blank")
                    idle_off = True
                else:
                    log("woke up: restoring the display")
                    if lcd is not None:
                        try:
                            lcd.set_brightness(cfg.i("display", "brightness"))
                            lcd.screen_on()
                            disp.invalidate()  # the panel may have lost its picture; repaint everything
                        except LcdError as e:
                            log(f"lost the display ({e}); reconnecting")
                            lcd.close()
                            lcd = None
                            idle_off = False
            if lcd is None:
                lcd = connect(cfg, stop)
                if lcd is None:
                    break
                disp = make_display(lcd)
                last_full = time.monotonic()
                repaint_at = (
                    last_full + cfg.f("display", "settle_seconds") + 3.0
                )  # one more full paint, see config
                idle_off = (
                    False  # a freshly connected panel is on: connect() turned it on
                )
            if idle_policy is not None:
                want_idle = idle_policy.update(time.monotonic(), *state.util_now())
                if want_idle != idle_off:
                    try:
                        if want_idle:
                            log("idle: the GPU has been quiet; blanking the display")
                            lcd.screen_off()
                        else:
                            log("activity: the GPU is working; the display is back on")
                            lcd.set_brightness(cfg.i("display", "brightness"))
                            lcd.screen_on()
                            disp.invalidate()  # the pre-blank picture is minutes old
                        idle_off = want_idle
                    except LcdError as e:
                        log(f"lost the display ({e}); reconnecting")
                        lcd.close()
                        lcd = None
                        idle_off = False
                        continue
                if idle_off:
                    wake.wait(1.0)  # blank: re-check once a second, draw nothing
                    wake.clear()
                    continue
            t0 = time.monotonic()
            name, switched = sched.current(t0)
            if repaint_at and t0 >= repaint_at:
                disp.invalidate()  # first frames after a plug-in can be lost; repaint everything once
                repaint_at = 0
            if full_every and t0 - last_full >= full_every:
                disp.invalidate()
                last_full = t0
            sample, hist, age, err = state.snapshot()
            view = View(cfg, sample, hist, age, err)
            view.countdown = sched.countdown(t0)
            img = RENDERERS[name](view)
            # A stuck USB bulk_write cannot be cancelled by a timeout in every libusb path, and while it
            # is blocked it also holds the panel, so nothing else can drive it. Draw in a worker thread
            # and abandon the attempt after ``frame_timeout_seconds``: the panel is then handed back to
            # the reconnect path. Seen on 2026-12-06, where the daemon sat in bulk_write for minutes.
            frame_timeout = cfg.f("display", "frame_timeout_seconds")
            box = {}

            def draw():
                try:
                    disp.present(img)
                except BaseException as e:  # noqa: BLE001 - relayed to the caller below
                    box["err"] = e

            worker = threading.Thread(target=draw, daemon=True)
            worker.start()
            worker.join(frame_timeout)
            if worker.is_alive():
                log(
                    f"frame did not finish in {frame_timeout:g}s; the panel is being reset and re-detected"
                )
                lcd.close()
                lcd = None
                continue
            if "err" in box:
                e = box["err"]
                if isinstance(e, LcdError):
                    log(f"lost the display ({e}); reconnecting")
                    lcd.close()
                    lcd = None
                    continue
                raise e
            took = time.monotonic() - t0
            if cfg.verbose:
                log(
                    f"{name}: {disp.stats_pixels} px in {disp.stats_rects} rects, {took * 1000:.0f} ms"
                )
            wake.wait(max(0.05, sched.refresh(name) - took))
            wake.clear()
    finally:
        gate.unregister()
        if lcd is not None:
            try:
                if cfg.b("display", "screen_off_on_exit"):
                    lcd.screen_off()
            except LcdError:
                pass
            lcd.close()
        log("stopped")


def preview(cfg, screen, out, demo):
    if demo:
        state = demo_state(cfg)
    else:
        state = make_state(cfg)
        stop = threading.Event()
        threading.Thread(
            target=follow,
            args=(cfg.s("nvstats", "url"), cfg.s("nvstats", "token"), state, stop),
            daemon=True,
        ).start()
        for _ in range(100):
            if state.sample:
                break
            time.sleep(0.1)
        if not state.sample:
            raise SystemExit(
                f"no sample from {cfg.s('nvstats', 'url')} ({state.error}); try --demo"
            )
        stop.set()
    sample, hist, age, err = state.snapshot()
    RENDERERS[screen](View(cfg, sample, hist, age, err)).save(out)
    log(f"wrote {out}")


def lcd_cmd(cfg, what):
    lcd = open_lcd(cfg)
    try:
        if what == "sync":
            lcd.sync()
        elif what == "on":
            lcd.screen_on()
        elif what == "off":
            lcd.screen_off()
    finally:
        lcd.close()


def main(argv=None):
    ap = argparse.ArgumentParser(prog="turzx-nvtop", description=__doc__)
    ap.add_argument(
        "-c",
        "--config",
        help="config.ini path (default: ~/.config/turzx-nvtop/config.ini, /etc/turzx-nvtop/config.ini)",
    )
    ap.add_argument("--version", action="version", version=f"turzx-nvtop {__version__}")
    ap.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="log pixels/rects/ms for every frame",
    )
    ap.add_argument(
        "--rotate", choices=("0", "180"), help="override [display] rotation"
    )
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("run", help="run the display loop (default)")
    p = sub.add_parser(
        "preview", help="render a screen to a PNG without touching the hardware"
    )
    p.add_argument("screen", choices=sorted(RENDERERS))
    p.add_argument("out", nargs="?", default="preview.png")
    p.add_argument(
        "--demo",
        action="store_true",
        help="use synthetic data instead of nvstats-service",
    )
    for n, h in (
        ("sync", "flush zeros to un-wedge a desynchronised panel"),
        ("on", "screen on"),
        ("off", "screen off"),
    ):
        sub.add_parser(n, help=h)
    a = ap.parse_args(argv)
    cfg = Config(a.config)
    cfg.verbose = a.verbose
    if a.rotate:
        cfg.cp.set("display", "rotation", a.rotate)
    if a.cmd in (None, "run"):
        run(cfg)
    elif a.cmd == "preview":
        preview(cfg, a.screen, a.out, a.demo)
    else:
        lcd_cmd(cfg, a.cmd)
