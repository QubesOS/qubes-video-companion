# Copyright (C) 2025 Marek Marczykowski-Górecki
#                               <marmarek@invisiblethingslab.com>
# Licensed under the MIT License. See LICENSE file for details.
import asyncio
import contextlib
import os
import re
import string
import subprocess
from typing import Optional, List

import qubes.device_protocol
import qubes.ext
from qubes.device_protocol import DeviceInterface, Port
from qubes.exc import QubesException
from qubes.ext import utils
from qubes.utils import sanitize_stderr_for_log

name_re = re.compile(r"\A[a-z0-9-]{1,12}\Z")
device_re = re.compile(r"\A[a-z0-9/-]{1,64}\Z")
connected_to_re = re.compile(rb"^[a-zA-Z][a-zA-Z0-9_.-]*$")
format_re = re.compile(r"\A^[1-9][0-9]{0,3}x[1-9][0-9]{0,3}x[1-9][0-9]{0,2}\Z")

class WebcamDevice(qubes.device_protocol.DeviceInfo):
    def __init__(self, port: qubes.device_protocol.Port):
        if port.devclass != "webcam":
            raise qubes.exc.QubesValueError(
                f"Incompatible device class for input port: {port.devclass}"
            )

        # init parent class
        super().__init__(port)

        self._qdb_path = f"/webcam-devices/{port.port_id}"

        self._formats = None

    @property
    def interfaces(self) -> List[DeviceInterface]:
        return [DeviceInterface("u0e0200")]

    @property
    def vendor(self) -> str:
        if self.parent_device:
            return self.parent_device.vendor
        return "unknown"

    @property
    def manufacturer(self) -> str:
        if self.parent_device:
            return self.parent_device.manufacturer
        return "unknown"

    @property
    def product(self) -> str:
        if self.parent_device:
            return self.parent_device.product
        return "unknown"

    @property
    def name(self) -> str:
        if self.parent_device:
            return f"Camera ({self.parent_device.name})"
        if self.port_id.startswith("lc"):
            return f"Libcamera ({self.port_id})"
        return "Camera"

    @property
    def description(self) -> str:
        if self.parent_device:
            return f"Camera ({self.parent_device.description})"
        return self.name

    @property
    def serial(self) -> str:
        if self.parent_device:
            return self.parent_device.serial
        return "unknown"

    @property
    def device_id(self) -> str:
        if self.parent_device:
            return self.parent_device.device_id
        if self.port_id.startswith("lc"):
            return f"0000:0000:{self.port_id}:u0e0200"
        return super().device_id

    @staticmethod
    def _sanitize(
        untrusted_parent: bytes,
        safe_chars: str = string.ascii_letters
        + string.digits
        + string.punctuation,
    ) -> str:
        untrusted_device_desc = untrusted_parent.decode(
            "ascii", errors="ignore"
        )
        return "".join(
            c if c in set(safe_chars) else "_" for c in untrusted_device_desc
        )

    def _get_parent_device(self, port: Port):
        if not port.backend_domain or not port.backend_domain.is_running():
            return None
        untrusted_parent_info = port.backend_domain.untrusted_qdb.read(
            f"/webcam-devices/{port.port_id}/parent"
        )
        if not untrusted_parent_info:
            return None
        parent_devclass, parent_ident = self._sanitize(
            untrusted_parent_info
        ).split(":", maxsplit=1)
        if not parent_ident:
            return None
        try:
            return port.backend_domain.devices[parent_devclass][
                parent_ident
            ]
        except KeyError:
            return qubes.device_protocol.UnknownDevice(
                qubes.device_protocol.Port(
                    port.backend_domain, parent_ident,
                    devclass=parent_devclass
                )
            )
    @property
    def parent_device(self) -> Optional[qubes.device_protocol.DeviceInfo]:
        """
        The parent device, if any.
        """
        if self._parent is None:
            self._parent = self._get_parent_device(self.port)
        return self._parent

    @property
    def attachments(self):
        """Return all frontends, including the single one from older senders."""
        if not self.backend_domain.is_running():
            return frozenset()
        qdb = self.backend_domain.untrusted_qdb
        names = set(qdb.multiread(self._qdb_path + "/to/").values())
        legacy = qdb.read(self._qdb_path + "/connected-to")
        if legacy:
            names.add(legacy)
        frontends = set()
        for name in names:
            if not connected_to_re.fullmatch(name):
                self.backend_domain.log.warning("Invalid webcam frontend name")
                continue
            try:
                frontends.add(self.backend_domain.app.domains[name.decode("ascii")])
            except KeyError:
                self.backend_domain.log.warning("Unknown webcam frontend %r", name)
        return frozenset(frontends)

    @property
    def attachment(self):
        # DeviceInfo exposes only one frontend. Keep it stable for callers.
        return min(self.attachments, key=lambda vm: vm.name, default=None)

    @property
    def formats(self):
        if self._formats is None:
            untrusted_formats = self.backend_domain.untrusted_qdb.multiread(
                self._qdb_path + "/formats/"
            )
            formats = []
            for _, untrusted_format in untrusted_formats.items():
                untrusted_format = untrusted_format.decode("ascii", errors="strict")
                if not format_re.match(untrusted_format):
                    self.backend_domain.log.warning("Invalid format")
                    continue
                formats.append(untrusted_format)
            self._formats = " ".join(formats)
        return self._formats

    @property
    def data(self):
        """Return extra attributes for serialization"""
        return {
            "formats": self.formats,
        }

    @data.setter
    def data(self, data):
        """Setter for 'data' attribute, to make DeviceInfo class happy"""
        # not really used, but DeviceInfo constructor tries to set it,
        # so accept (and ignore) empty value
        if data == {}:
            return
        raise AttributeError("read-only attribute data")


class QVCNotInstalled(QubesException):
    pass


@contextlib.contextmanager
def allow_qrexec_call(service, arg, source, dest):
    fname = f"/run/qubes/policy.d/10-qvc-{hash((service, arg, source, dest))}.policy"
    with open(fname, "x") as policy:
        policy.write(f"{service} {arg} {source} {dest} allow\n")
    try:
        yield
    finally:
        os.unlink(fname)


class WebcamDeviceExtension(qubes.ext.Extension):
    # The common device cache represents a single frontend per port. Use it
    # for port presence and track the webcam connections separately.
    connections = {}
    # Streams still shutting down after their camera disappeared.
    draining = {}

    @qubes.ext.handler("domain-init", "domain-load")
    def on_domain_init_load(self, vm, event):
        """Initialize watching for changes"""
        # pylint: disable=unused-argument
        vm.watch_qdb_path("/webcam-devices")
        self.connections[vm.name] = set()
        self.draining[vm.name] = set()
        if vm.app.vmm.offline_mode:
            self.devices_cache[vm.name] = {}
            return
        if event == "domain-load":
            # avoid building a cache on domain-init, as it isn't fully set yet,
            # and definitely isn't running yet
            devices = list(self.on_device_list_webcam(vm, None))
            self.devices_cache[vm.name] = {d.port_id: None for d in devices}
            self.connections[vm.name] = {
                (d.port_id, front) for d in devices for front in d.attachments
            }
        else:
            self.devices_cache[vm.name] = {}

    async def attach_and_notify(self, vm, assignment):
        # bypass DeviceCollection logic preventing double attach
        device = assignment.device
        if assignment.mode.value == "ask-to-attach":
            allowed = await utils.confirm_device_attachment(
                device, {vm: assignment}
            )
            allowed = allowed.strip()
            if vm.name != allowed:
                return
        # The device may have disappeared while waiting for confirmation.
        if not vm.is_running() or not assignment.matches(device):
            return
        current = device.backend_domain.devices["webcam"][device.port_id]
        if not isinstance(current, WebcamDevice) or current.device_id != device.device_id:
            return
        if vm in current.attachments:
            return
        await self.on_device_pre_attach_webcam(
            vm, "device-pre-attach:webcam", device, assignment.options
        )
        await vm.fire_event_async(
            "device-attach:webcam", device=device, options=assignment.options
        )

    def ensure_detach(self, vm, port):
        """
        Run this method if device is no longer detected.

        No additional action required in case of webcam devices.
        """
        pass

    @qubes.ext.handler("domain-qdb-change:/webcam-devices")
    def on_qdb_change(self, vm, event, path):
        """A change in QubesDB means a change in a device list."""
        # pylint: disable=unused-argument
        self.update_devices(vm, path, list(self.on_device_list_webcam(vm, None)))

    def update_devices(self, vm, path, devices):
        previous = self.connections[vm.name]
        current = {(d.port_id, front) for d in devices for front in d.attachments}
        ports = {d.port_id: d for d in devices}
        old = self.devices_cache[vm.name]
        # An old /to record can outlive the discovery marker. Only retry
        # assignments for these streams, never for a normal user detach.
        waiting = self.draining.setdefault(vm.name, set())
        waiting.update(
            (port, front) for port, front in previous
            if port.startswith("lc") and port not in ports
        )
        retry = set()
        for port, front in waiting.copy():
            if (port, front) in current:
                continue
            if port not in ports and path is not None and vm.untrusted_qdb.read(
                f"/webcam-devices/{port}/to/{front.name}"
            ):
                continue
            waiting.remove((port, front))
            if port in ports and port in old:
                retry.add((port, front))
        current -= waiting
        self.connections[vm.name] = current
        for port_id, front in previous - current:
            asyncio.ensure_future(front.fire_event_async(
                "device-detach:webcam", port=Port(vm, port_id, "webcam")
            ))
        self.devices_cache[vm.name] = dict.fromkeys(ports)
        if path is not None:
            vm.fire_event("device-list-change:webcam")
        for port_id in old.keys() - ports.keys():
            vm.fire_event("device-removed:webcam", port=Port(vm, port_id, "webcam"))
        for port_id in ports.keys() - old.keys():
            device = ports[port_id]
            vm.fire_event("device-added:webcam", device=device)
            self.attach_on_hotplug(device)
        for port_id, front in retry:
            self.attach_on_hotplug(ports[port_id], only=front)
        for port_id, front in current - previous:
            asyncio.ensure_future(front.fire_event_async(
                "device-attach:webcam",
                device=WebcamDevice(Port(vm, port_id, "webcam")), options={}
            ))

    def attach_on_hotplug(self, device, only=None):
        """Apply the most specific matching assignment for each running VM."""
        backend = device.backend_domain
        shared = backend.untrusted_qdb.read(
            f"/webcam-devices/{device.port_id}/shared"
        ) == b"1"
        attached = device.attachments
        if attached and not shared:
            return
        targets = {}
        for front in (backend.app.domains if only is None else (only,)):
            if front.klass == "RemoteVM" or not front.is_running() or front in attached:
                continue
            assignments = front.devices["webcam"].get_assigned_devices()
            for assignment in reversed(sorted(assignments)):
                if assignment.matches(device):
                    targets[front] = assignment.clone(device=device)
                    break
        if not targets:
            return
        if not shared:
            # Keep conflict resolution for exclusive, pre-PipeWire senders.
            asyncio.ensure_future(utils.resolve_conflicts_and_attach(
                self, {device.port_id: targets}
            ))
            return
        for front, assignment in targets.items():
            asyncio.ensure_future(self.attach_and_notify(front, assignment))

    @staticmethod
    def device_get(vm, port_id):
        prefix = f"/webcam-devices/{port_id}/"
        if port_id.startswith("lc"):
            if vm.untrusted_qdb.read(prefix + "shared") != b"1":
                return None
        elif not vm.untrusted_qdb.list(prefix):
            return None
        return WebcamDevice(
            qubes.device_protocol.Port(
                backend_domain=vm, port_id=port_id, devclass="webcam"
            )
        )

    @qubes.ext.handler("device-list:webcam")
    def on_device_list_webcam(self, vm, event):
        if not vm.is_running() or getattr(vm, "untrusted_qdb", None) is None:
            return
        untrusted_devices = vm.untrusted_qdb.list("/webcam-devices/")

        untrusted_idents = set(untrusted_path.split("/", 3)[2]
                               for untrusted_path in untrusted_devices)
        for untrusted_ident in untrusted_idents:
            if not name_re.match(untrusted_ident):
                msg = (
                    "%s vm's device path name contains unsafe characters. "
                    "Skipping it."
                )
                vm.log.warning(msg)
                continue

            port_id = untrusted_ident

            device_info = self.device_get(vm, port_id)
            if device_info:
                yield device_info

    @qubes.ext.handler("device-get:webcam")
    def on_device_get_webcam(self, vm, event, port_id):
        # pylint: disable=unused-argument
        if not vm.is_running() or vm.untrusted_qdb is None:
            return

        device = self.device_get(vm, port_id)
        if device:
            yield device

    @staticmethod
    def get_all_devices(app):
        for vm in app.domains:
            if not vm.is_running() or not hasattr(vm, "devices"):
                continue

            for dev in vm.devices["webcam"]:
                if isinstance(dev, WebcamDevice):
                    yield dev

    @qubes.ext.handler("device-list-attached:webcam")
    def on_device_list_attached(self, vm, event, **kwargs):
        # pylint: disable=unused-argument
        if not vm.is_running():
            return

        for dev in self.get_all_devices(vm.app):
            if vm in dev.attachments:
                yield (dev, {})

    @qubes.ext.handler("device-pre-attach:webcam")
    async def on_device_pre_attach_webcam(self, vm, event, device, options):
        # pylint: disable=unused-argument

        arg = device.port_id

        if options:
            for option, value in options.items():
                if option == "format":
                    if not format_re.match(value):
                        raise QubesException("Invalid format value")
                    arg += "+" + value.replace("x", "+")
                else:
                    raise QubesException("Unsupported option: '{}'".format(option))

        if not vm.is_running() or vm.qid == 0:
            # print(f"Qube is not running, skipping attachment of {device}",
            #       file=sys.stderr)
            return

        assert isinstance(device, WebcamDevice)

        # Legacy senders have just one PID file and cannot share a port.
        legacy = device.backend_domain.untrusted_qdb.read(
            f"/webcam-devices/{device.port_id}/connected-to"
        )
        if legacy or vm in device.attachments:
            raise qubes.exc.DeviceAlreadyAttached(
                f"Device {device} already attached to {device.attachment if legacy else vm}"
            )

        if not vm.features.check_with_template("supported-rpc.qvc.WebcamAttach", False):
            raise QVCNotInstalled("qubes-video-companion not installed in the VM")

        # update the cache before the call, to avoid sending duplicated events
        # (one on qubesdb watch and the other by the caller of this method)
        self.connections[device.backend_domain.name].add((device.port_id, vm))

        # set qrexec policy to allow this device
        with allow_qrexec_call("qvc.Webcam", "+" + arg, f"uuid:{vm.uuid}", f"uuid:{device.backend_domain.uuid}"):
            # and actual attach
            try:
                await vm.run_service_for_stdio(
                    "qvc.WebcamAttach",
                    user="root",
                    input=f"{device.backend_domain.name} "
                    f"{arg}\n".encode(),
                )
            except subprocess.CalledProcessError as e:
                # pylint: disable=raise-missing-from
                self.connections[device.backend_domain.name].discard((device.port_id, vm))
                if e.returncode == 127:
                    raise QVCNotInstalled("qubes-video-companion not installed in the VM")
                raise QubesException(
                    f"Device attach failed: {sanitize_stderr_for_log(e.output)}"
                    f" {sanitize_stderr_for_log(e.stderr)}"
                )

    @qubes.ext.handler("device-pre-detach:webcam")
    async def on_device_detach_webcam(self, vm, event, port):
        # pylint: disable=unused-argument
        if not vm.is_running() or vm.qid == 0:
            return

        for attached, _options in self.on_device_list_attached(vm, event):
            if attached.port == port:
                break
        else:
            raise QubesException(
                f"Device {port} not connected to VM {vm.name}"
            )

        # update the cache before the call, to avoid sending duplicated events
        # (one on qubesdb watch and the other by the caller of this method)
        backend = attached.backend_domain
        self.connections[backend.name].discard((attached.port_id, vm))
        arg = attached.port_id
        if backend.untrusted_qdb.read(f"/webcam-devices/{arg}/to/{vm.name}"):
            arg += "+" + vm.name

        try:
            await backend.run_service_for_stdio(
                f"qvc.WebcamDetach+{arg}",
                user="root",
            )
        except subprocess.CalledProcessError as e:
            self.connections[backend.name].add((attached.port_id, vm))
            # pylint: disable=raise-missing-from
            raise QubesException(
                f"Device detach failed: {sanitize_stderr_for_log(e.output)}"
                f" {sanitize_stderr_for_log(e.stderr)}"
            )

    @qubes.ext.handler("device-pre-assign:webcam")
    async def on_device_assign_webcam(self, vm, event, device, options):
        # pylint: disable=unused-argument
        # validate options
        if options:
            for option, value in options.items():
                if option == "format":
                    if not format_re.match(value):
                        raise QubesException("Invalid format value")
                else:
                    raise QubesException("Unsupported option: '{}'".format(option))

    @qubes.ext.handler("domain-start")
    async def on_domain_start(self, vm, _event, **_kwargs):
        # pylint: disable=unused-argument
        to_attach = {}
        assignments = vm.devices["webcam"].get_assigned_devices()
        # the most specific assignments first
        for assignment in reversed(sorted(assignments)):
            for device in assignment.devices:
                if isinstance(device, qubes.device_protocol.UnknownDevice):
                    continue
                if vm in device.attachments:
                    continue
                if not assignment.matches(device):
                    vm.log.warning(
                        "Unrecognized identity, skipping attachment of device "
                        f"from the port {assignment}",
                    )
                    continue
                # chose first assignment (the most specific) and ignore rest
                if device not in to_attach:
                    # make it unique
                    to_attach[device] = assignment.clone(device=device)
        in_progress = set()
        for assignment in to_attach.values():
            in_progress.add(
                asyncio.ensure_future(self.attach_and_notify(vm, assignment))
            )
        if in_progress:
            await asyncio.wait(in_progress)

    @qubes.ext.handler("domain-shutdown")
    async def on_domain_shutdown(self, vm, _event, **_kwargs):
        # pylint: disable=unused-argument
        vm.fire_event("device-list-change:webcam")
        self.update_devices(vm, None, [])

    @qubes.ext.handler("qubes-close", system=True)
    def on_qubes_close(self, app, event):
        # pylint: disable=unused-argument
        self.devices_cache.clear()
        self.connections.clear()
        self.draining.clear()
