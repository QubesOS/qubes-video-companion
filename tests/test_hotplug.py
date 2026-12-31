"""Exercise the dom0 webcam extension without importing the Qubes runtime."""

import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch


class DeviceInfo:
    def __init__(self, port):
        self.port = port
        self.port_id = port.port_id
        self.backend_domain = port.backend_domain


def port(backend_domain, port_id, devclass):
    return SimpleNamespace(backend_domain=backend_domain, port_id=port_id,
                           devclass=devclass)


protocol = SimpleNamespace(Port=port, DeviceInfo=DeviceInfo, DeviceInterface=Mock())
ext = SimpleNamespace(Extension=object, handler=lambda *a, **kw: lambda f: f,
                      utils=Mock())
modules = {
    "qubes": SimpleNamespace(device_protocol=protocol, ext=ext),
    "qubes.device_protocol": protocol,
    "qubes.ext": ext,
    "qubes.exc": SimpleNamespace(QubesException=Exception),
    "qubes.utils": SimpleNamespace(sanitize_stderr_for_log=str),
}
with patch.dict(sys.modules, modules), patch.object(
    sys, "path", [str(Path(__file__).resolve().parents[1] / "core3ext"), *sys.path]
):
    import qvc


class Domains(dict):
    def __iter__(self):
        return iter(self.values())


class HotplugTests(unittest.IsolatedAsyncioTestCase):
    async def test_reconnect_before_cleanup(self):
        backend = Mock()
        backend.name = "usb"
        front = Mock(klass="AppVM", fire_event_async=AsyncMock())
        front.name = "work"
        backend.app.domains = Domains(work=front)
        assignment = Mock()
        front.devices = {"webcam": Mock()}
        front.devices["webcam"].get_assigned_devices.return_value = [assignment]
        db = backend.untrusted_qdb
        entries = {}
        db.read.side_effect = entries.get
        db.list.side_effect = lambda prefix: [k for k in entries if k.startswith(prefix)]
        db.multiread.side_effect = lambda prefix: {
            k: entries[k] for k in db.list(prefix)
        }
        extension = qvc.WebcamDeviceExtension()
        extension.devices_cache = {}
        extension.connections = {}
        extension.draining = {}
        extension.on_domain_init_load(backend, "domain-init")
        extension.attach_and_notify = AsyncMock()
        ident = "lcabcdefghij"
        prefix = "/webcam-devices/" + ident
        marker, stream = prefix + "/shared", prefix + "/to/work"

        async def change():
            extension.on_qdb_change(backend, None, "/webcam-devices")
            await asyncio.sleep(0)

        entries[marker] = b"1"
        await change()
        extension.attach_and_notify.assert_awaited_once()
        extension.attach_and_notify.reset_mock()
        entries[stream] = b"work"
        await change()
        del entries[marker]
        await change()
        self.assertNotIn(ident, extension.devices_cache["usb"])
        self.assertFalse(list(extension.on_device_get_webcam(backend, None, ident)))
        other = Mock(klass="AppVM")
        other.name = "personal"
        other.devices = {"webcam": Mock()}
        other.devices["webcam"].get_assigned_devices.return_value = [Mock()]
        backend.app.domains[other.name] = other
        entries[marker] = b"1"
        await change()
        # A second frontend can attach immediately and must not be retried.
        extension.attach_and_notify.assert_awaited_once()
        self.assertIs(extension.attach_and_notify.await_args.args[0], other)
        extension.attach_and_notify.reset_mock()
        del entries[stream]
        await change()
        await change()
        extension.attach_and_notify.assert_awaited_once_with(front, assignment.clone.return_value)
        # A normal detach must not trigger another automatic attachment.
        entries[stream] = b"work"
        await change()
        del entries[stream]
        await change()
        extension.attach_and_notify.assert_awaited_once()
