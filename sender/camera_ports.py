"""Map PipeWire cameras to Qubes ports and publish libcamera hotplug events."""

import base64
import hashlib
import re

import qubesdb


# Leave room for /webcam-devices/<port>/to/<31-character VM> in QubesDB.
LIBCAMERA_PORT = re.compile(r"lc[a-z2-7]{10}")
VIDEO0 = "dev-video0"


def camera_port(device):
    """Use a stable camera identifier, never the transient PipeWire serial."""
    props = device.get_properties()
    if not props or props.get_string("media.class") != "Video/Source":
        return None
    if props.get_string("api.v4l2.path") == "/dev/video0":
        return VIDEO0
    path = props.get_string("api.libcamera.path")
    if not path and props.get_string("device.api") == "libcamera":
        path = props.get_string("node.name")
    if not path:
        return None
    digest = hashlib.sha256(path.encode()).digest()
    return "lc" + base64.b32encode(digest)[:10].decode("ascii").lower()


def cameras(devices):
    """Reject ambiguous identifiers instead of granting the first match."""
    ports = {}
    for device in devices:
        port = camera_port(device)
        if port:
            ports[port] = None if port in ports else device
    return {
        port: device for port, device in ports.items() if device is not None
    }


def publish(qdb, devices):
    """Reconcile discovery markers without deleting live connection records."""
    current = set(cameras(devices)) - {VIDEO0}
    previous = set()
    for key in qdb.list("/webcam-devices/"):
        match = re.fullmatch(r"/webcam-devices/(lc[a-z2-7]{10})/shared", key)
        if match:
            previous.add(match[1])
    for port in previous - current:
        qdb.rm(f"/webcam-devices/{port}/shared")
    for port in current - previous:
        qdb.write(f"/webcam-devices/{port}/shared", "1")
    if current != previous:
        qdb.write("/webcam-devices", "")


def monitor():
    """Watch the session's PipeWire registry without opening capture streams."""
    # pylint: disable=import-outside-toplevel
    import gi
    gi.require_version("Gst", "1.0")
    from gi.repository import Gst  # pylint: disable=no-name-in-module

    Gst.init(None)
    qdb = qubesdb.QubesDB()
    provider = Gst.DeviceProviderFactory.get_by_name("pipewiredeviceprovider")
    if not provider or not provider.start():
        raise RuntimeError("Cannot start the PipeWire device provider")
    try:
        bus = provider.get_bus()
        while True:
            publish(qdb, provider.get_devices())
            message = bus.timed_pop_filtered(
                Gst.CLOCK_TIME_NONE,
                Gst.MessageType.DEVICE_ADDED | Gst.MessageType.DEVICE_REMOVED
                | Gst.MessageType.DEVICE_CHANGED | Gst.MessageType.ERROR,
            )
            if message.type == Gst.MessageType.ERROR:
                raise RuntimeError(message.parse_error())
    finally:
        provider.stop()
        publish(qdb, [])


if __name__ == "__main__":
    monitor()
