"""Driver for the "SmartCool" / QTKeJi 3.5" USB LCD (USB 2a55:9990, sold as an AIDA64 secondary screen).

Unlike the Turzx (a CDC-ACM serial port) this is a vendor-class device with two bulk endpoints that speaks an
AX206-style USB mass-storage "bulk-only" protocol: one 31-byte CBW carrying a vendor CDB, the pixel payload,
then a 13-byte CSW.  See docs/protocol/05-smartcool.md.

Properties of this firmware that shape the code:

* The only command that works is BLIT (CDB op 0x12).  SETPROPERTY (brightness) and GETLCD *time out and
  wedge the endpoint*, so brightness is a no-op and screen-off is a black frame.
* No partial updates (they crash it), so every update is a whole 480x320 frame (~0.4 s on USB 1.1).  Hence
  ``FullFrameDisplay`` rather than the band-diffing ``Display``: it only decides *whether* to send a frame.
* Pixels are RGB565 **big-endian** (the Turzx is little-endian).
* If a transaction is abandoned before its CSW is read, the endpoint stalls until a mass-storage reset
  plus a port reset.  ``recover()`` does that; a failed frame is retried once after it.
"""

import glob
import os
import struct
import time

import numpy as np

from .lcd import Display, LcdError, to_rgb565

USB_ID = ("2a55", "9990")
VID, PID = 0x2A55, 0x9990


def log(msg):
    """Mirror daemon.log so the driver can report what libusb actually did."""
    print(f"turzx-nvtop: {msg}", flush=True)


EP_OUT, EP_IN = 0x01, 0x81
NATIVE_W, NATIVE_H = 480, 320
CSW_RETRIES = 5
OP_BLIT = 0x12


def find_device():
    """Is the display present? Returns a description of it, or None.

    Uses libusb when it is importable, because that is what actually opens the panel: inside an LXC the
    host-side sysfs can still list a port the kernel has dropped, and a sysfs-only check then reports
    "not found" while the device is already openable (2026-12-06: the panel sat on its demo screen for
    half an hour because of exactly this). The sysfs walk is only the fallback for when pyusb is absent.
    """
    try:
        import usb.core
    except ImportError:
        pass
    else:
        try:
            dev = usb.core.find(idVendor=VID, idProduct=PID)
        except usb.core.USBError:
            return None
        if dev is not None:
            return f"usb:{VID:04x}:{PID:04x}"
        return None
    for d in glob.glob("/sys/bus/usb/devices/*"):
        try:
            with open(os.path.join(d, "idVendor")) as f:
                vid = f.read().strip()
            with open(os.path.join(d, "idProduct")) as f:
                pid = f.read().strip()
        except OSError:
            continue
        if (vid, pid) == USB_ID:
            return d
    return None


def pack_cbw(
    data_len, op=OP_BLIT, x0=0, y0=0, x1=NATIVE_W, y1=NATIVE_H, tag=b"\xde\xad\xbe\xef"
):
    """31-byte CBW for a BLIT of the rectangle [x0,x1) x [y0,y1)."""
    cdb = bytearray(16)
    cdb[0] = 0xCD
    cdb[5] = 0x06
    cdb[6] = op
    struct.pack_into("<HHHH", cdb, 7, x0, y0, x1 - 1, y1 - 1)
    return (
        b"USBC"
        + tag
        + struct.pack("<I", data_len)
        + bytes([0x00, 0x00, 0x10])
        + bytes(cdb)
    )


def rgb565_be_bytes(arr):
    """(H, W) uint16 array -> big-endian row-major bytes (what this panel wants)."""
    return np.ascontiguousarray(arr).astype(">u2", copy=False).tobytes()


class SmartCool:
    """Wire-protocol driver exposing the same surface the daemon uses on ``lcd.Turzx``."""

    def __init__(self, timeout_ms=8000):
        try:
            import usb.core
            import usb.util
        except ImportError as e:
            raise LcdError(
                "pyusb is required for the SmartCool display (apt install python3-usb)"
            ) from e
        self._usb, self._util = usb.core, usb.util
        self.timeout = timeout_ms
        self.orientation = 2
        self.dev = None
        self.path = "usb:2a55:9990"
        self._open()

    # ---- lifecycle ---------------------------------------------------------------------------
    def _find(self):
        """Locate the panel with a libusb context that is never stale.

        ``usb.core.find()`` uses pyusb's default backend, whose libusb context is created once per
        process and never refreshed. After an unplug/replug the panel comes back on a *new* USB address,
        and that cached context keeps reporting the old device list forever - so the reconnect loop saw
        "not found" indefinitely while a freshly started process found the panel in the same second
        (measured 2026-12-06: the daemon listed the same 13 devices for minutes while the panel was
        present at address 16). ``_backend()`` builds a fresh context, which enumerates the bus afresh.
        """
        try:
            dev = self._usb.find(idVendor=VID, idProduct=PID, backend=self._backend())
        except Exception as e:  # noqa: BLE001 - a broken context must not end the retry loop
            log(f"libusb find() raised {type(e).__name__}: {e}")
            return None
        if dev is not None:
            return dev
        return None

    def _backend(self):
        """A libusb backend with its *own* context, so enumeration is never served from a stale cache.

        Not ``get_backend()``: it memoises into a module-level global and hands back the same instance
        (same ``ctx`` pointer) every call, so it is exactly as stale as the default. Constructing
        ``_LibUSB`` directly runs ``libusb_init`` again and yields a distinct context that enumerates the
        bus afresh - verified 2026-12-06, where the cached context listed the same 13 devices for minutes
        while a new one saw the panel at its post-replug address.
        """
        try:
            import usb.backend.libusb1 as libusb1

            return libusb1._LibUSB(libusb1._load_library())
        except Exception:  # noqa: BLE001 - fall back to pyusb's default context
            return None

    def _open(self):
        dev = self._find()
        if dev is None:
            try:
                seen = [
                    (d.idVendor, d.idProduct, d.address)
                    for d in self._usb.find(find_all=True)
                ]
                # Naming the panel's absence plus what libusb *does* see is what finally distinguished
                # "not plugged in" from "our context is stale" - keep it, but summarised, not a dump.
                log(f"no panel on the bus; libusb sees {len(seen)} other device(s)")
            except Exception as e:  # noqa: BLE001
                log(
                    f"_find() saw no panel and could not enumerate: {type(e).__name__}: {e}"
                )
            raise LcdError(
                "display not found (USB 2a55:9990) - plugged in? see `lsusb`"
            )
        try:
            if dev.is_kernel_driver_active(0):
                dev.detach_kernel_driver(0)
        except (NotImplementedError, self._usb.USBError):
            pass
        try:
            dev.set_configuration()
        except self._usb.USBError:
            pass
        try:
            self._util.claim_interface(dev, 0)
        except self._usb.USBError as e:
            raise LcdError(
                f"cannot open the display: {e} (udev rule installed? another program using it?)"
            ) from e
        self.dev = dev
        self._clear_halts()

    def close(self):
        """Release the interface and drop the handle.

        Every libusb call here is guarded individually, and a dead device is *never* touched: after an
        unplug, ``release_interface``/``dispose_resources`` on a vanished handle can fail in a way that
        poisons the process's libusb context, after which ``find()`` returns nothing forever. That is
        exactly how the reconnect loop ended up reporting "display not found" for minutes while a fresh
        process found the panel in the same second (2026-12-06). When the device is gone, just forget it.
        """
        dev, self.dev = self.dev, None
        if dev is None:
            return
        try:
            self._util.dispose_resources(dev)
        except Exception:  # noqa: BLE001 - a dead device may raise anything; nothing to recover here
            pass

    def _clear_halts(self):
        for ep in (EP_OUT, EP_IN):
            try:
                self.dev.clear_halt(ep)
            except self._usb.USBError:
                pass

    @property
    def size(self):
        return NATIVE_W, NATIVE_H  # rotation is done in software (see FullFrameDisplay)

    # ---- the Turzx-compatible surface ----------------------------------------------------------
    def set_orientation(self, orientation):
        self.orientation = orientation

    def set_brightness(self, percent):
        pass  # SETPROPERTY wedges this firmware; the backlight is fixed

    def screen_on(self):
        pass

    def screen_off(self):
        """No off command exists; show black so an idle panel does not burn in."""
        self.draw_frame(bytes(NATIVE_W * NATIVE_H * 2))

    def sync(self, *_):
        self.recover()

    # ---- transport ------------------------------------------------------------------------------
    def _reopen(self):
        """Drop the current handle and open a fresh one. After a port reset the old handle is dead:
        libusb keeps the device object but the endpoint is gone, and a bulk_write on it blocks forever
        (the timeout is not honoured), which wedged the whole daemon for minutes on 2026-12-06. So a
        recovery must never reuse a handle that has been reset - it re-enumerates instead."""
        self.close()
        time.sleep(0.5)
        self._open()

    def recover(self):
        """Mass-storage reset, clear stalls, then re-enumerate the device.

        No ``dev.reset()``: it invalidates the handle in a way libusb does not report, and the next
        write blocks indefinitely holding the panel. MSC reset + clear_halt is enough for a stalled
        endpoint, and anything worse is handled by ``_reopen()``.
        """
        if self.dev is None:
            return
        for step in (
            lambda: self.dev.ctrl_transfer(0x21, 0xFF, 0, 0, None, timeout=500),
            self._clear_halts,
        ):
            try:
                step()
            except self._usb.USBError:
                pass
        time.sleep(0.3)
        self._clear_halts()

    def _frame_once(self, data):
        # Short, bounded timeouts on every call: a frame takes ~0.42 s, so 8 s for the CBW and 20 s for
        # the payload is already very generous. The point is that no single call can outlive the daemon.
        self.dev.write(EP_OUT, pack_cbw(len(data)), timeout=self.timeout)
        self.dev.write(EP_OUT, data, timeout=max(self.timeout, 20000))
        last = None
        for _ in range(CSW_RETRIES):
            try:
                csw = bytes(self.dev.read(EP_IN, 13, timeout=2000))
            except self._usb.USBError as e:
                last = e
                continue
            if len(csw) >= 13 and csw[:4] == b"USBS":
                if csw[12] != 0:
                    raise LcdError(f"display reported status {csw[12]}")
                return
            last = LcdError(f"bad CSW {csw.hex()}")
        raise LcdError(f"no CSW from the display: {last}")

    def draw_frame(self, data):
        """Send one whole 480x320 big-endian RGB565 frame; recover and retry once if the endpoint wedged."""
        assert len(data) == NATIVE_W * NATIVE_H * 2, "frame buffer size mismatch"
        if self.dev is None:
            raise LcdError("display is closed")
        try:
            self._frame_once(data)
        except (self._usb.USBError, LcdError) as first:
            # The endpoint may have stalled, or the panel was unplugged. Either way the handle can no
            # longer be trusted: re-enumerate rather than write to a device that may be gone.
            try:
                self._reopen()
                self._frame_once(data)
            except (self._usb.USBError, LcdError) as e:
                self.close()
                raise LcdError(f"write failed: {first}; after recovery: {e}") from e


class FullFrameDisplay(Display):
    """Like ``lcd.Display`` but for a panel without partial updates: send a whole frame, and only when the
    image changed. The panel has no orientation command, so rotation 180 is done here in software.
    Which way up a panel looks also depends on its cradle / plug position, so it has its own
    ``[display] rotation_smartcool`` setting."""

    def __init__(self, lcd):
        super().__init__(lcd)
        self.rotate = lcd.orientation == 3

    def present(self, img):
        w, h = self.lcd.size
        if img.size != (w, h):
            raise ValueError(f"image is {img.size}, display is {(w, h)}")
        new = to_rgb565(img)
        if self.rotate:
            new = new[::-1, ::-1]
        if self.shadow is not None and np.array_equal(new, self.shadow):
            self.stats_pixels = self.stats_rects = 0
            return 0
        self.lcd.draw_frame(rgb565_be_bytes(new))
        self.shadow = new
        self.stats_pixels, self.stats_rects = w * h, 1
        return w * h
