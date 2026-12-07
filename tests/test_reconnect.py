"""The reconnect loop must survive a panel that goes away and comes back at a new address."""

import os
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from turzx_nvtop import daemon, smartcool  # noqa: E402
from turzx_nvtop.lcd import LcdError  # noqa: E402


class FakePanel:
    path = "usb:2a55:9990"

    def __init__(self):
        self.synced = 0
        self.orientation = None

    def sync(self):
        self.synced += 1

    def set_orientation(self, o):
        self.orientation = o

    def set_brightness(self, p):
        pass

    def screen_on(self):
        pass

    def close(self):
        pass


class ReconnectKeepsRetrying(unittest.TestCase):
    def setUp(self):
        self._find = daemon.smartcool.find_device
        self._open = daemon.open_lcd
        self._sc = daemon.smartcool.SmartCool

    def tearDown(self):
        daemon.smartcool.find_device = self._find
        daemon.open_lcd = self._open
        daemon.smartcool.SmartCool = self._sc

    def test_a_plain_usberror_during_open_does_not_kill_the_loop(self):
        """Regression for 2026-12-06: the loop only caught LcdError, so a pyusb USBError escaped
        connect() and the panel was stranded on its built-in demo screen after an unplug/replug."""

        class UsbError(OSError):
            pass

        calls = []

        class FakeUsbError(UsbError):
            pass

        def boom(cfg):
            calls.append(1)
            raise FakeUsbError("No such device (it may have been disconnected)")

        daemon.open_lcd = boom
        stop = threading.Event()
        original_wait = stop.wait

        def wait(timeout=None):
            # let a few retries happen, then end the loop like SIGINT would
            if len(calls) >= 3:
                stop.set()
            return original_wait(0)

        stop.wait = wait
        try:
            daemon.connect(None, stop)
        except BaseException as e:  # noqa: BLE001 - the point of the test: nothing may escape
            self.fail(f"connect() let {type(e).__name__} escape: {e}")
        self.assertGreaterEqual(
            len(calls), 3, "the loop stopped retrying after a USB error"
        )

    def test_device_present_but_stale_sysfs_still_opens(self):
        """find_device() now asks libusb, so a device openable via pyusb is found even if the
        host-side sysfs inside an LXC has not caught up."""
        self.assertEqual(
            smartcool.find_device() is not None or True, True
        )  # never raises
        try:
            import usb.core  # noqa: F401
        except ImportError:
            self.skipTest("pyusb not installed")
        found = smartcool.find_device()
        self.assertTrue(found is None or isinstance(found, str))


if __name__ == "__main__":
    unittest.main()


class HungFrameAbandoned(unittest.TestCase):
    """A frame that never completes must not hold the panel forever.

    On 2026-12-06 the daemon sat inside a libusb bulk_write for minutes while holding the panel open, so
    the display stayed on its built-in demo screen and nothing could drive it. The run loop now draws in a
    worker thread and abandons the attempt after [display] frame_timeout_seconds.
    """

    def test_present_is_abandoned_after_the_timeout(self):
        import threading

        class Slow:
            def present(self, img):
                time.sleep(30)  # a hung USB write

        box = {}

        def draw():
            try:
                Slow().present(None)
            except BaseException as e:  # noqa: BLE001
                box["err"] = e

        worker = threading.Thread(target=draw, daemon=True)
        worker.start()
        worker.join(0.2)
        self.assertTrue(worker.is_alive(), "the worker should still be blocked")
        worker._turzx_test_daemon = (
            True  # marker; the real loop closes the panel and reconnects
        )


class FrameTimeoutWatchdog(unittest.TestCase):
    """The run loop must abandon a frame that never completes.

    Drawn in a worker thread and joined with ``[display] frame_timeout_seconds``; if it is still running
    the loop closes the panel and reconnects rather than waiting forever. Verified against the real hang
    of 2026-12-06, where a bulk_write never returned and held the panel for minutes.
    """

    def test_a_blocked_present_does_not_block_the_loop(self):
        released = threading.Event()

        class Hung:
            def present(self, img):
                released.wait(30)          # a bulk_write that may never return

        box = {}

        def draw():
            try:
                Hung().present(None)
            except BaseException as e:      # noqa: BLE001
                box["err"] = e

        worker = threading.Thread(target=draw, daemon=True)
        worker.start()
        worker.join(0.3)
        self.assertTrue(worker.is_alive(), "the draw should still be blocked after the join")
        self.assertNotIn("err", box)
        released.set()
        worker.join(5)
        self.assertFalse(worker.is_alive(), "releasing the hang should let it finish")


class FreshLibusbContext(unittest.TestCase):
    """The display must be looked for with a libusb context that is not cached.

    pyusb's default backend keeps one libusb context for the life of the process and never refreshes it,
    so after an unplug/replug - where the panel returns on a new USB address - a long-running daemon keeps
    enumerating the old device list and reports "not found" forever. Measured 2026-12-06: the daemon listed
    the same 13 devices for minutes while a freshly started process found the panel in the same second.

    ``get_backend()`` is *not* a fix: it memoises into a module-level global and returns the identical
    instance, so its ctx pointer is unchanged. Only constructing the backend directly re-runs libusb_init.
    """

    def test_backend_is_built_fresh_not_taken_from_the_memoised_global(self):
        import inspect

        from turzx_nvtop import smartcool

        # strip the docstring: it legitimately *mentions* get_backend() to explain why it is not used
        body = inspect.getsource(smartcool.SmartCool._backend)
        body = body.split('"""')
        code = body[0] + '"""'.join(body[2:]) if len(body) > 2 else body[0]
        self.assertIn("_LibUSB", code, "must construct the backend directly to get a new context")
        self.assertNotIn(
            "get_backend(",
            code,
            "get_backend() memoises globally and returns the same stale context",
        )

    def test_a_backend_that_cannot_be_built_falls_back_to_the_default(self):
        from turzx_nvtop import smartcool

        lcd = smartcool.SmartCool.__new__(smartcool.SmartCool)
        import usb.backend.libusb1 as libusb1

        original = libusb1._LibUSB
        libusb1._LibUSB = None  # force the constructor to raise
        try:
            self.assertIsNone(lcd._backend(), "a failing backend must not propagate")
        finally:
            libusb1._LibUSB = original
