import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import numpy as np  # noqa: E402
from PIL import Image  # noqa: E402

from turzx_nvtop import smartcool  # noqa: E402


class FakePanel:
    size = (480, 320)
    orientation = 2

    def __init__(self):
        self.frames = []

    def draw_frame(self, data):
        assert len(data) == 480 * 320 * 2
        self.frames.append(data)


class FakeUsb:
    """Minimal stand-in for usb.core/usb.util so SmartCool can be exercised without hardware."""

    class USBError(Exception):
        pass

    def __init__(self):
        self.writes = []  # (endpoint, bytes)
        self._csw = b"USBS" + bytes(8) + bytes([0])  # 13 bytes, status 0

    def find(self, **kw):
        return self

    def write(self, ep, data, timeout=None):
        self.writes.append((ep, bytes(data)))

    def read(self, ep, size, timeout=None):
        return self._csw[:size]

    def is_kernel_driver_active(self, iface):
        return False

    def detach_kernel_driver(self, iface):
        pass

    def set_configuration(self):
        pass

    def clear_halt(self, ep):
        pass


class FakeUtil:
    @staticmethod
    def claim_interface(dev, iface):
        pass

    @staticmethod
    def dispose_resources(dev):
        pass


class Brightness(unittest.TestCase):
    def _panel(self):
        usb = FakeUsb()
        p = smartcool.SmartCool.__new__(smartcool.SmartCool)
        p._usb, p._util = usb, FakeUtil
        p.timeout = 1000
        p.orientation = 2
        p.dev = usb
        p.path = "usb:2a55:9990"
        return p, usb

    def test_setproperty_cbw_shape(self):
        p, usb = self._panel()
        p._setproperty(smartcool.PROP_BRIGHTNESS, 5)
        ep, data = usb.writes[-1]
        self.assertEqual(ep, smartcool.EP_OUT)
        self.assertEqual(len(data), 31)
        self.assertEqual(data[:4], b"USBC")
        self.assertEqual(data[8:12], (0).to_bytes(4, "little"))  # no data phase
        # CDB: cd 00 00 00 00 06 01 | prop LE16 value LE16
        self.assertEqual(
            data[15:22], bytes([0xCD, 0, 0, 0, 0, 6, smartcool.OP_SETPROP])
        )
        self.assertEqual(data[22:24], (smartcool.PROP_BRIGHTNESS).to_bytes(2, "little"))
        self.assertEqual(data[24:26], (5).to_bytes(2, "little"))

    def test_set_brightness_maps_percent_to_level(self):
        p, usb = self._panel()
        p.set_brightness(100)
        self.assertEqual(
            usb.writes[-1][1][24:26], (smartcool.BRIGHTNESS_MAX).to_bytes(2, "little")
        )
        p.set_brightness(0)
        self.assertEqual(usb.writes[-1][1][24:26], (0).to_bytes(2, "little"))
        p.set_brightness(50)
        self.assertEqual(
            usb.writes[-1][1][24:26], (4).to_bytes(2, "little")
        )  # round(50*7/100)=4 (banker's)

    def test_screen_off_uses_min_nonzero_not_zero(self):
        # The whole point: idle blanking must NOT send level 0 (that trips the firmware demo).
        p, usb = self._panel()
        p.screen_off()
        # a black frame was drawn ...
        self.assertTrue(any(d == bytes(480 * 320 * 2) for _, d in usb.writes))
        # ... and the last SETPROPERTY is level BRIGHTNESS_OFF (1), never 0
        level = int.from_bytes(usb.writes[-1][1][24:26], "little")
        self.assertEqual(level, smartcool.BRIGHTNESS_OFF)
        self.assertGreater(level, 0)


class Protocol(unittest.TestCase):
    def test_cbw(self):
        cbw = smartcool.pack_cbw(480 * 320 * 2)
        self.assertEqual(len(cbw), 31)
        self.assertEqual(cbw[:4], b"USBC")
        self.assertEqual(cbw[8:12], (307200).to_bytes(4, "little"))
        self.assertEqual(cbw[12:15], bytes([0x00, 0x00, 0x10]))
        # CDB: cd 00 00 00 00 06 12 | x0 y0 x1-1 y1-1 (LE16)
        self.assertEqual(cbw[15:22], bytes([0xCD, 0, 0, 0, 0, 6, 0x12]))
        self.assertEqual(cbw[22:30], bytes([0, 0, 0, 0, 0xDF, 0x01, 0x3F, 0x01]))

    def test_rgb565_is_big_endian(self):
        px = Image.new("RGB", (2, 1))
        px.putdata([(255, 0, 0), (0, 0, 255)])
        from turzx_nvtop.lcd import to_rgb565

        self.assertEqual(
            smartcool.rgb565_be_bytes(to_rgb565(px)), bytes([0xF8, 0x00, 0x00, 0x1F])
        )


class Presenter(unittest.TestCase):
    def test_skips_unchanged_frames_and_sends_whole_frames(self):
        d = smartcool.FullFrameDisplay(FakePanel())
        img = Image.new("RGB", (480, 320), (10, 20, 30))
        self.assertEqual(d.present(img), 480 * 320)
        self.assertEqual(d.present(img), 0)
        img.putpixel((5, 5), (255, 255, 255))
        self.assertEqual(d.present(img), 480 * 320)
        self.assertEqual(len(d.lcd.frames), 2)
        d.invalidate()
        self.assertEqual(d.present(img), 480 * 320)

    def test_rotation_180(self):
        panel = FakePanel()
        panel.orientation = 3
        d = smartcool.FullFrameDisplay(panel)
        img = Image.new("RGB", (480, 320))
        img.putpixel((0, 0), (255, 0, 0))
        d.present(img)
        a = np.frombuffer(panel.frames[0], dtype=">u2").reshape(320, 480)
        self.assertEqual(int(a[319, 479]), 0xF800)
        self.assertEqual(int(a[0, 0]), 0)
        panel.orientation = 2
        panel.frames.clear()
        d = smartcool.FullFrameDisplay(panel)
        d.present(img)
        a = np.frombuffer(panel.frames[0], dtype=">u2").reshape(320, 480)
        self.assertEqual(int(a[0, 0]), 0xF800)


if __name__ == "__main__":
    unittest.main()
