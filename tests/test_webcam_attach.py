"""Tests for the webcam sender lock and the qubesd attach window.

Run with: python3 -m unittest discover -s tests

The qubesd extension tests skip themselves without the qubes modules.
"""

import asyncio
import fcntl
import io
import os
import pathlib
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
CONNECTED = "/webcam-devices/dev-video0/connected-to"
HANG = "import time; time.sleep(60)"
BOUND = 5  # seconds, only reached when a test fails

try:
    with mock.patch.object(sys, "path", [str(ROOT / "core3ext")] + sys.path):
        import qvc
except ImportError:  # the qubes modules are only installed in dom0
    qvc = None


def load_sender():
    """Import sender/webcam.py with gi, the tray icon and QubesDB stubbed"""
    stubs = {name: mock.MagicMock() for name in
             ("gi", "gi.repository", "tray_icon", "qubesdb")}
    with mock.patch.dict(sys.modules, stubs), \
            mock.patch.object(sys, "path", [str(ROOT / "sender")] + sys.path):
        import webcam
    return webcam, stubs


class TC_00_SenderState(unittest.TestCase):
    def setUp(self):
        self.webcam, self.stubs = load_sender()
        gi = self.stubs["gi.repository"]
        gi.GLib.Error = OSError
        self.notify_show = gi.Notify.Notification.new.return_value.show
        run_dir = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(
            mock.patch.object(self.webcam, "PIDFILE_DIR", run_dir))
        self.pidfile = pathlib.Path(run_dir, "qvc-webcam-dev-video0")
        self.writes = self.stubs["qubesdb"].QubesDB.return_value.write
        self.stderr = self.enterContext(
            mock.patch("sys.stderr", new_callable=io.StringIO))
        self.atexit = self.enterContext(mock.patch("atexit.register"))

        def killed(*_args):  # what the default action does to the sender
            raise AssertionError("SIGTERM killed the sender")

        self.addCleanup(signal.signal, signal.SIGTERM,
                        signal.signal(signal.SIGTERM, killed))

    @staticmethod
    def open_fds():
        return len(os.listdir("/proc/self/fd"))

    def start(self, remote_domain, pid):
        sender = object.__new__(self.webcam.Webcam)
        sender.port_id = "dev-video0"
        with mock.patch("os.getpid", return_value=pid):
            self.webcam.Service.start_service(sender, "sys-usb", remote_domain)

    def test_000_start_and_exit(self):
        self.pidfile.write_text("123456789\n")  # left by a crashed sender
        fds = self.open_fds()
        self.start("work", 1001)
        self.assertEqual(self.pidfile.read_text(), "1001\n")
        self.assertEqual(self.writes.call_args_list, [
            mock.call(CONNECTED, "work"), mock.call("/webcam-devices", "")])
        self.atexit.call_args.args[0]()
        self.assertEqual(self.writes.call_args_list[2:], [
            mock.call(CONNECTED, ""), mock.call("/webcam-devices", "")])
        self.assertFalse(self.pidfile.exists())
        self.assertEqual(self.open_fds(), fds)
        self.start("again", 1002)
        self.assertEqual(self.pidfile.read_text(), "1002\n")

    def test_010_second_start_fails_and_keeps_state(self):
        self.start("work", 1001)
        fds = self.open_fds()
        with self.assertRaises(SystemExit) as raised:
            self.start("other", 1002)
        self.assertEqual(raised.exception.code, 1)
        self.assertIn("already in use", self.stderr.getvalue())
        self.assertEqual(self.open_fds(), fds)
        self.assertEqual(self.pidfile.read_text(), "1001\n")
        self.assertEqual(self.writes.call_count, 2)
        self.assertEqual(self.atexit.call_count, 1)
        self.stubs["tray_icon"].TrayIcon.assert_called_once()
        self.stubs["gi.repository"].Notify.init.assert_called_once()

    def start_as_pidfile_is_removed(self, replace):
        real_flock, locks = fcntl.flock, []

        def flock(fd, operation):
            locks.append(fd)
            if len(locks) == 1:  # the previous sender exits right now
                self.pidfile.unlink()
                if replace:
                    self.pidfile.touch()
            real_flock(fd, operation)

        with mock.patch.object(fcntl, "flock", flock):
            self.start("work", 1001)
        return locks

    def test_020_lock_on_removed_pidfile_is_not_trusted(self):
        for replace in (False, True):
            with self.subTest(replaced=replace):
                self.assertEqual(
                    len(self.start_as_pidfile_is_removed(replace)), 2)
                self.assertEqual(self.pidfile.read_text(), "1001\n")
                with self.assertRaises(SystemExit):
                    self.start("other", 1002)
                self.atexit.call_args.args[0]()

    def assert_sigterm_runs_the_cleanup(self, step):
        step.side_effect = lambda *_args: signal.raise_signal(signal.SIGTERM)
        with self.assertRaises(SystemExit):
            self.start("work", 1001)
        step.side_effect = None
        self.atexit.call_args.args[0]()
        self.assertFalse(self.pidfile.exists())
        self.assertEqual(self.writes.call_args_list[-2:], [
            mock.call(CONNECTED, ""), mock.call("/webcam-devices", "")])

    def test_030_sigterm_during_the_notification(self):
        self.assert_sigterm_runs_the_cleanup(self.notify_show)

    def test_031_sigterm_while_the_state_is_published(self):
        self.assert_sigterm_runs_the_cleanup(self.writes)


@unittest.skipIf(qvc is None, "needs the qubes modules")
class TC_10_AttachWindow(unittest.IsolatedAsyncioTestCase):
    class Domains(dict):
        def __iter__(self):
            return iter(self.values())

    async def asyncSetUp(self):
        policies = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(
            mock.patch.object(qvc, "RUNTIME_POLICY_DIR", policies))
        self.policies = pathlib.Path(policies)
        self.qdb, self.processes = {}, []
        self.streaming = False
        self.starting, self.proceed = asyncio.Event(), asyncio.Event()
        self.proceed.set()
        self.addAsyncCleanup(self.reap)

        self.backend = mock.MagicMock(uuid="2222", qid=2)
        self.backend.name = "sys-usb"
        self.backend.untrusted_qdb.read = self.qdb.get
        self.backend.run_service_for_stdio = mock.AsyncMock(  # the detach
            side_effect=lambda *_a, **_k: self.qdb.update({CONNECTED: b""}))
        self.front = mock.MagicMock(
            uuid="1111", qid=3, run_service=self.run_service)
        self.front.name = "work"
        self.backend.app = self.front.app = mock.MagicMock(
            domains=self.Domains({"sys-usb": self.backend,
                                  "work": self.front}))
        self.device = qvc.WebcamDevice(
            qvc.Port(self.backend, "dev-video0", "webcam"))
        self.backend.devices = {"webcam": [self.device]}
        self.ext = qvc.WebcamDeviceExtension()
        self.process = await self.spawn(HANG)

    async def spawn(self, code):
        """The process that qvc.WebcamAttach will be, started beforehand so
        that no timeout can strike while it starts"""
        pipe = subprocess.PIPE
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-c", code,
            stdin=pipe, stdout=pipe, stderr=pipe)
        self.processes.append(process)
        return process

    async def run_service(self, service, user, **kwargs):
        self.assertEqual((service, user), ("qvc.WebcamAttach", "root"))
        self.starting.set()
        await self.proceed.wait()
        if self.streaming:  # the sender starts before qvc.WebcamAttach ends
            self.qdb[CONNECTED] = b"work"
        return self.process

    async def reap(self):
        for process in self.processes:
            if process.returncode is None:
                process.kill()
            await process.wait()

    def attach(self, vm=None):
        return self.ext.on_device_pre_attach_webcam(
            vm or self.front, "device-pre-attach:webcam", self.device, {})

    async def pending_attach(self):
        attach = asyncio.ensure_future(self.attach())
        await asyncio.wait_for(self.starting.wait(), BOUND)
        self.assertEqual(len(list(self.policies.iterdir())), 1)
        return attach

    async def assert_aborted(self, attach, reason):
        attach = asyncio.ensure_future(attach)
        await asyncio.wait({attach}, timeout=BOUND)
        self.assertTrue(attach.done(), "the attach is still waiting")
        with self.assertRaisesRegex(qvc.QubesException, reason):
            attach.result()
        self.assertEqual(list(self.policies.iterdir()), [])
        self.assertIsNone(self.ext.devices_cache["sys-usb"].get("dev-video0"))
        self.assertEqual(self.ext.pending_attaches, {})

    def assert_killed(self):
        self.assertEqual(self.process.returncode, -signal.SIGKILL)

    async def test_000_attach(self):
        self.process = await self.spawn(
            "import sys; sys.exit(sys.stdin.read() != 'sys-usb dev-video0\\n')")
        await self.attach()
        self.assertEqual(self.process.returncode, 0)
        self.assertEqual(list(self.policies.iterdir()), [])
        self.assertIs(self.ext.devices_cache["sys-usb"]["dev-video0"],
                      self.front)

    async def test_010_attach_failure(self):
        for code, reason in ((1, "attach failed"), (127, "not installed")):
            with self.subTest(code=code):
                self.process = await self.spawn(f"import sys; sys.exit({code})")
                await self.assert_aborted(self.attach(), reason)

    async def test_020_attach_timeout(self):
        with mock.patch.object(qvc, "ATTACH_TIMEOUT", 0.05):
            await self.assert_aborted(self.attach(), "timed out")
        self.assert_killed()

    async def test_021_attach_timeout_stops_started_stream(self):
        self.streaming = True
        with mock.patch.object(qvc, "ATTACH_TIMEOUT", 0.05):
            await self.assert_aborted(self.attach(), "timed out")
        self.backend.run_service_for_stdio.assert_awaited_once_with(
            "qvc.WebcamDetach+dev-video0", user="root")

    async def test_022_attach_timeout_while_the_call_starts(self):
        self.proceed.clear()
        with mock.patch.object(qvc, "ATTACH_TIMEOUT", 0.05):
            await self.assert_aborted(self.attach(), "timed out")

    async def test_030_detach_aborts_pending_attach(self):
        self.streaming = True
        detached = asyncio.Event()

        async def detach(*_args, **_kwargs):
            self.assertEqual(list(self.policies.iterdir()), [])
            await detached.wait()
            self.qdb[CONNECTED] = b""

        self.backend.run_service_for_stdio.side_effect = detach
        attach = await self.pending_attach()
        detaching = asyncio.ensure_future(self.ext.on_device_detach_webcam(
            self.front, "device-pre-detach:webcam", self.device.port))
        await self.assert_aborted(attach, "attach failed")
        self.assert_killed()
        detached.set()  # only now does the stream stop
        await asyncio.wait_for(detaching, BOUND)
        self.backend.run_service_for_stdio.assert_awaited_once_with(
            "qvc.WebcamDetach+dev-video0", user="root")

    async def shut_down(self, vm, starting=False):
        if starting:
            self.proceed.clear()
        attach = await self.pending_attach()
        vm.is_running.return_value = False
        with mock.patch.object(qvc.utils, "device_list_change"):
            await self.ext.on_domain_shutdown(vm, "domain-shutdown")
        self.assertEqual(list(self.policies.iterdir()), [])
        self.proceed.set()
        await self.assert_aborted(attach, "attach failed")
        self.assert_killed()

    async def test_040_receiver_shutdown_aborts_pending_attach(self):
        self.streaming = True  # the camera is in use when the receiver stops
        await self.shut_down(self.front)

    async def test_041_sender_shutdown_aborts_pending_attach(self):
        await self.shut_down(self.backend)

    async def test_042_shutdown_aborts_attach_while_the_call_starts(self):
        await self.shut_down(self.front, starting=True)

    async def test_050_camera_is_attached_to_one_qube_at_a_time(self):
        attach = await self.pending_attach()
        other = mock.MagicMock(uuid="3333", qid=4)
        other.name = "work2"
        other.run_service.side_effect = AssertionError("second attach started")
        with self.assertRaisesRegex(qvc.QubesException, "being attached to"):
            await self.attach(other)
        self.assertEqual(len(list(self.policies.iterdir())), 1)
        self.assertIs(self.ext.devices_cache["sys-usb"]["dev-video0"],
                      self.front)
        attach.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await attach
        self.assert_killed()
        self.assertEqual(list(self.policies.iterdir()), [])

    async def test_060_detach_leaves_the_attach_to_another_qube(self):
        other = mock.MagicMock(uuid="3333", qid=4, run_service=self.run_service)
        other.name = "work2"
        attach = asyncio.ensure_future(self.attach(other))
        await asyncio.wait_for(self.starting.wait(), BOUND)
        with self.assertRaisesRegex(qvc.QubesException, "not connected"):
            await self.ext.on_device_detach_webcam(
                self.front, "device-pre-detach:webcam", self.device.port)
        self.assertFalse(attach.done())
        self.assertEqual(len(list(self.policies.iterdir())), 1)
        attach.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await attach
