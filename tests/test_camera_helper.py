"""Runs the real spice2tux-camera against pretend webcams. `make test-camera` sets both paths."""
import os
import resource
import socket
import struct
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

HELPER = os.getenv("SPICE_TEST_CAMERA")
FAKE_V4L2 = os.getenv("SPICE_TEST_FAKE_V4L2")

# From camera/protocol.h.
LIST, OPEN, SET_FORMAT, NEXT_FRAME, GET_CTRL, SET_CTRL = range(1, 7)
MODE = struct.Struct("<5I")
CTRL = struct.Struct("<4iIiI")
DEVICE = struct.Struct(f"<64s128s256sI{CTRL.size * 7}s")
COMMAND = struct.Struct("<7I")
FRAME = struct.Struct("<5I4xq")
HEADER_BYTES = 65536
SLOT_BYTES = 4096 * 2160 * 4
EXPOSURE = 4
AUTO, MANUAL = 1, 2


@unittest.skipUnless(HELPER and FAKE_V4L2, "run with `make test-camera`")
class CameraHelperTests(unittest.TestCase):
    def start(self, cameras=1, pixel_format="yuyv", serials=()):
        sysfs = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for node in range(cameras):
            device = sysfs / f"usb{node}"
            device.mkdir()
            (device / "idVendor").write_text("046d\n")
            (device / "idProduct").write_text("0825\n")
            if node < len(serials):
                (device / "serial").write_text(serials[node] + "\n")
            folder = sysfs / f"video{node}"
            folder.mkdir()
            (folder / "device").symlink_to(device)
            # Within one webcam, nodes 0 and 1 share an interface, and nodes 0 and 2 an index.
            (device / "bInterfaceNumber").write_text("02\n" if node == 2 else "00\n")
            (folder / "index").write_text("1\n" if node == 1 else "0\n")
        self.shared = os.memfd_create("camera-test")
        self.addCleanup(os.close, self.shared)
        env = os.environ | {"LD_PRELOAD": FAKE_V4L2, "FAKE_CAMERAS": str(cameras),
                            "FAKE_FORMAT": pixel_format, "FAKE_SYSFS": str(sysfs)}
        helper = subprocess.Popen([HELPER, "--fd", str(self.shared)], pass_fds=[self.shared],
                                  stdout=subprocess.PIPE, env=env)
        self.addCleanup(self.stop, helper)
        self.helper = helper
        self.assertEqual(helper.stdout.readline(), b"ready\n")

    def stop(self, helper):
        helper.terminate()
        self.assertEqual(helper.wait(10), 0)
        helper.stdout.close()

    def connect(self, command):
        magic, version, port = struct.unpack("<3I", os.pread(self.shared, 12, 0))
        link = self.enterContext(socket.create_connection(("127.0.0.1", port), timeout=10))
        link.sendall(struct.pack("<3I", magic, version, command) + os.pread(self.shared, 16, 12))
        return link

    def read(self, link, size):
        data = b""
        while len(data) < size:
            chunk = link.recv(size - len(data))
            self.assertTrue(chunk, "the helper closed the connection")
            data += chunk
        return data

    def list_ids(self):
        link = self.connect(LIST)
        ok, count = struct.unpack("<2I", self.read(link, 8))
        self.assertEqual(ok, 1)
        ids = []
        for _ in range(count):
            _, _, symlink, modes, _ = DEVICE.unpack(self.read(link, DEVICE.size))
            self.read(link, modes * MODE.size)
            ids.append(symlink.rstrip(b"\0").decode())
        return ids

    def control(self, command, value=0, flags=0):
        link = self.connect(command)
        link.sendall(struct.pack("<64sIiI", b"/dev/video0", EXPOSURE, value, flags))
        return struct.unpack("<IiI", self.read(link, 12))

    def test_camera_id_uses_serial(self):
        self.start(serials=["ABC/1"])
        (only,) = self.list_ids()
        self.assertIn("#vid_046d&pid_0825#abc_1#", only)

    def test_same_serial_still_gives_unique_ids(self):
        self.start(cameras=5, serials=["SAME", "SAME", "SAME", "SAME", "OTHER"])
        ids = self.list_ids()
        self.assertEqual(len(set(ids)), 5)
        self.assertIn("#other#", ids[4])

    def test_silent_client_is_dropped(self):
        self.start()
        _, _, port = struct.unpack("<3I", os.pread(self.shared, 12, 0))
        with socket.create_connection(("127.0.0.1", port), timeout=10) as link:
            self.assertEqual(link.recv(1), b"")
        self.assertEqual(len(self.list_ids()), 1)

    def test_running_out_of_files_does_not_stop_the_helper(self):
        self.start()
        resource.prlimit(self.helper.pid, resource.RLIMIT_NOFILE, (12, 12))
        _, _, port = struct.unpack("<3I", os.pread(self.shared, 12, 0))
        crowd = [socket.create_connection(("127.0.0.1", port), timeout=10) for _ in range(20)]
        time.sleep(0.3)
        for link in crowd:
            link.close()
        self.assertEqual(len(self.list_ids()), 1)

    def test_padded_rows_decode_cleanly(self):
        for pixel_format in ("yuyv", "nv12"):
            with self.subTest(pixel_format):
                self.start(pixel_format=pixel_format)
                link = self.connect(OPEN)
                link.sendall(struct.pack("<64s", b"/dev/video0"))
                ok, session, modes = struct.unpack("<3I", self.read(link, 12))
                self.assertEqual(ok, 1)
                self.read(link, CTRL.size * 7)
                width, height, fps, per, tag = MODE.unpack(self.read(link, modes * MODE.size)[:MODE.size])
                link.sendall(COMMAND.pack(SET_FORMAT, width, height, fps, per, tag, 0))
                ok, width, height, stride = struct.unpack("<4I", self.read(link, 16))
                self.assertEqual((ok, width, height, stride), (1, 160, 96, 640))
                for _ in range(8):
                    link.sendall(COMMAND.pack(NEXT_FRAME, 0, 0, 0, 0, 0, 2000))
                    status, slot, *_ = FRAME.unpack(self.read(link, FRAME.size))
                    self.assertEqual(status, 1)
                    offset = HEADER_BYTES + (session * 3 + slot) * SLOT_BYTES
                    frame = os.pread(self.shared, stride * height, offset)
                    colours = {channel for i in range(3) for channel in frame[i::4]}
                    self.assertGreater(min(colours), 205)
                    self.assertLess(max(colours), 222)

    def test_auto_exposure_without_aperture_priority(self):
        self.start()
        self.assertEqual(self.control(SET_CTRL, 100, MANUAL)[::2], (1, MANUAL))
        self.assertEqual(self.control(SET_CTRL, 0, AUTO)[::2], (1, AUTO))
        self.assertEqual(self.control(GET_CTRL)[::2], (1, AUTO))
