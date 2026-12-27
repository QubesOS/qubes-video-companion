"""PipeWire discovery tests requiring neither a camera nor a running qube."""

import sys
import unittest
from unittest.mock import Mock, patch

with patch.dict(sys.modules, qubesdb=Mock()):
    import camera_ports


def camera(path, serial):
    device = Mock()
    device.get_properties.return_value.get_string.side_effect = {
        "media.class": "Video/Source",
        "api.libcamera.path": path,
        "object.serial": serial,
    }.get
    return device


class PortTests(unittest.TestCase):
    def test_identity(self):
        front = camera("front", "1")
        back = camera("back", "2")
        port = camera_ports.camera_port(front)
        self.assertRegex(port, r"^lc[a-z2-7]{10}$")
        self.assertEqual(port, camera_ports.camera_port(camera("front", "3")))
        self.assertNotEqual(port, camera_ports.camera_port(back))
        self.assertNotIn(port, camera_ports.cameras([front, camera("front", "4")]))
        self.assertLess(len(f"/webcam-devices/{port}/to/" + "a" * 31), 64)

    def test_reconcile(self):
        qdb = Mock()
        front = camera("front", "1")
        path = "/webcam-devices/" + camera_ports.camera_port(front)
        entries = {path + "/to/work": "work", "/webcam-devices/dev-video0/shared": "1"}
        qdb.list.side_effect = lambda prefix: list(entries)
        qdb.write.side_effect = entries.__setitem__
        qdb.rm.side_effect = entries.__delitem__
        camera_ports.publish(qdb, [front])
        self.assertEqual(entries[path + "/shared"], "1")
        qdb.write.reset_mock()
        camera_ports.publish(qdb, [front])
        qdb.write.assert_not_called()
        camera_ports.publish(qdb, [])
        self.assertNotIn(path + "/shared", entries)
        self.assertEqual(entries[path + "/to/work"], "work")
        self.assertIn("/webcam-devices/dev-video0/shared", entries)
        qdb.write.assert_called_once_with("/webcam-devices", "")
