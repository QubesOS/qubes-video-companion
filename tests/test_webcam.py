"""Headless sender tests. Run with PYTHONPATH=sender python3 -m unittest discover -s tests."""

import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import gi

gi.require_version("Gst", "1.0")
from gi.repository import Gst

Gst.init(None)


class Service:
    """Skip the GTK tray and qrexec entry point."""

    def main(self):
        pass


with patch.dict(sys.modules, service=Mock(Gst=Gst, Service=Service), qubesdb=Mock()):
    import webcam


def camera(properties, caps="video/x-raw,width=640,height=480,framerate=30/1"):
    device = Mock()
    props = Gst.Structure.new_empty("pipewire-proplist")
    props.set_value("media.class", "Video/Source")
    props.set_value("object.serial", "42")
    for key, value in properties.items():
        props.set_value(key, value)
    device.get_properties.return_value = props
    device.get_caps.return_value = Gst.Caps.from_string(caps)
    return device


class WebcamTests(unittest.TestCase):
    def setUp(self):
        self.sender = webcam.Webcam(untrusted_arg="")
        factory = patch.object(Gst.DeviceProviderFactory, "get_by_name")
        self.provider = factory.start().return_value
        self.addCleanup(factory.stop)

    def test_select_camera(self):
        libcamera = camera({"device.api": "libcamera", "node.name": "front"})
        video0 = camera({"api.v4l2.path": "/dev/video0"})
        self.provider.get_devices.return_value = [
            camera({"media.class": "Video/Source/Virtual"}),
            camera({"api.v4l2.path": "/dev/video1"}),
            libcamera,
        ]
        self.assertIs(self.sender.camera(), libcamera)
        explicit = webcam.Webcam(untrusted_arg="dev-video0")
        with self.assertRaises(RuntimeError):
            explicit.camera()
        self.provider.get_devices.return_value.append(video0)
        self.assertIs(explicit.camera(), video0)
        self.assertEqual(self.provider.stop.call_count, 3)

    def test_libcamera_port(self):
        front = camera({"api.libcamera.path": "front"})
        back = camera({"api.libcamera.path": "back", "is-default": True})
        self.provider.get_devices.return_value = [front, back]
        self.assertIs(self.sender.camera(), back)
        port = self.sender.port_id
        self.assertRegex(port, r"^lc[a-z2-7]{10}$")
        explicit = webcam.Webcam(untrusted_arg=port + "+640+480+30")
        self.assertIs(explicit.camera(), back)
        self.provider.get_devices.return_value = [front]
        with self.assertRaises(RuntimeError):
            explicit.camera()

    def test_modes(self):
        self.provider.get_devices.return_value = [camera(
            {"device.api": "libcamera", "node.name": "front"},
            "video/x-raw,width=640,height=480,framerate=30000/1001;"
            "image/jpeg,width=1920,height=1080,framerate=30/1;"
            "video/x-raw,width=9999,height=9999,framerate=30/1"
        )]
        self.assertEqual(self.sender.parameters(), (1920, 1080, 30, {"serial": 42}))
        sender = webcam.Webcam(untrusted_arg="650+480+30")
        self.assertEqual(sender.parameters()[:3], (640, 480, 30))

    def test_range(self):
        caps = Gst.Caps.from_string(
            "video/x-raw,width=(int)[320,1920],height=(int)[240,1080],"
            "framerate=(fraction)[0/1,60/1]"
        )
        self.assertEqual(list(self.sender.modes(caps, (800, 600, 25))),
                         [(800, 600, 25)])

    def test_no_modes(self):
        self.provider.get_devices.return_value = [camera(
            {"device.api": "libcamera", "node.name": "front"}, "video/x-h264"
        )]
        with self.assertRaises(RuntimeError):
            self.sender.parameters()

    def test_pipewire_pipeline(self):
        pipeline = Gst.parse_launchv(self.sender.pipeline(640, 480, 30, serial=42))
        source = pipeline.get_by_name("camera")
        self.assertEqual(source.get_property("target-object"), "42")
        props = source.get_property("stream-properties")
        self.assertTrue(props.get_boolean("node.dont-fallback")[1])
        self.assertTrue(props.get_boolean("node.dont-reconnect")[1])

    def test_frame_conversion(self):
        args = self.sender.pipeline(320, 240, 15, serial=42)
        # Exercise the actual downstream elements with both kinds of input.
        for encoder in ([], ["jpegenc", "!"]):
            pipeline = Gst.parse_launchv([
                "videotestsrc", "num-buffers=5", "!",
                "video/x-raw,width=640,height=480,framerate=30/1", "!",
                *encoder, *args[args.index("!") + 1:-1],
                "appsink", "name=output", "sync=false",
            ])
            try:
                pipeline.set_state(Gst.State.PLAYING)
                sample = pipeline.get_by_name("output").emit(
                    "try-pull-sample", 3 * Gst.SECOND
                )
                self.assertIsNotNone(sample)
                self.assertEqual(sample.get_buffer().get_size(), 320 * 240 * 3 // 2)
                self.assertEqual(sample.get_caps().get_structure(0).get_string("format"),
                                 "I420")
            finally:
                pipeline.set_state(Gst.State.NULL)

    def test_independent_cleanup(self):
        self.provider.get_devices.return_value = [camera({"api.libcamera.path": "front"})]
        self.sender.camera()
        port = self.sender.port_id
        other = webcam.Webcam(untrusted_arg=port)
        qdb = webcam.qubesdb.QubesDB.return_value
        with tempfile.TemporaryDirectory() as directory, \
                patch("atexit.register") as register, \
                patch.object(webcam, "open", create=True,
                             side_effect=lambda path, *a, **kw: open(
                                 directory + "/" + path.split("/")[-1], *a, **kw)):
            self.sender.record_connect_state("work")
            other.record_connect_state("personal")
            self.assertNotEqual(self.sender.pidfile.name, other.pidfile.name)
            for call, name in zip(register.call_args_list, ("work", "personal")):
                cleanup, key = call.args
                self.assertEqual(key, f"/webcam-devices/{port}/to/{name}")
                cleanup(key)
                qdb.rm.assert_called_with(key)
