#!/usr/bin/python3 --

# Copyright (C) 2021 Elliot Killick <elliotkillick@zohomail.eu>
# Copyright (C) 2021 Demi Marie Obenour <demi@invisiblethingslab.com>
# Licensed under the MIT License. See LICENSE file for details.

"""Webcam video source module"""

import atexit
import fcntl
import os
import sys
from camera_ports import VIDEO0, LIBCAMERA_PORT, cameras
from service import Gst, Service
import qubesdb


class Webcam(Service):
    """Webcam video source class"""

    untrusted_requested_width: int
    untrusted_requested_height: int
    untrusted_requested_fps: int

    def __init__(self, *, untrusted_arg: str):
        self.port_id = None
        if untrusted_arg.startswith(("dev-", "lc")):
            port, _, untrusted_arg = untrusted_arg.partition("+")
            if port != VIDEO0 and not LIBCAMERA_PORT.fullmatch(port):
                print("Unsupported webcam port", file=sys.stderr)
                sys.exit(1)
            self.port_id = port

        if untrusted_arg:
            def parse_int(untrusted_decimal: str) -> int:
                if not ((1 <= len(untrusted_decimal) <= 4) and
                        untrusted_decimal.isdigit() and
                        untrusted_decimal[0] != "0"):
                    print("Invalid argument " + untrusted_arg + ": bad number",
                          file=sys.stderr)
                    sys.exit(1)
                return int(untrusted_decimal, 10)
            if len(untrusted_arg) > 14:
                # qrexec has already sanitized the argument to some degree,
                # so this is safe
                print("Invalid argument " + untrusted_arg +
                      ": too long (limit 14 bytes)", file=sys.stderr)
                sys.exit(1)
            arg_list = untrusted_arg.split("+", 4)
            if len(arg_list) != 3:
                print("Invalid argument " + untrusted_arg +
                      ": wrong number of integers (expected 3)",
                      file=sys.stderr)
                sys.exit(1)
            ( self.untrusted_requested_width
            , self.untrusted_requested_height
            , self.untrusted_requested_fps
            ) = map(parse_int, arg_list)
        else:
            self.untrusted_requested_width = 0
            self.untrusted_requested_height = 0
            self.untrusted_requested_fps = 0

        self.pidfile = None

        Service.main(self)

    def video_source(self) -> str:
        return "webcam"

    def icon(self) -> str:
        return "camera-web"

    def camera(self):
        """Resolve the authorized port without probing camera device files."""
        provider = Gst.DeviceProviderFactory.get_by_name(
            "pipewiredeviceprovider"
        )
        if not provider or not provider.start():
            raise RuntimeError("Cannot start the PipeWire device provider")
        try:
            available = cameras(provider.get_devices())
            if self.port_id is None and available:
                self.port_id = next(
                    (port for port, device in available.items()
                     if device.get_properties().get_boolean("is-default")[1]),
                    next(iter(available)),
                )
                if VIDEO0 in available:
                    self.port_id = VIDEO0
            if self.port_id in available:
                return available[self.port_id]
            raise RuntimeError("No matching PipeWire camera found")
        finally:
            provider.stop()

    @staticmethod
    def modes(caps, requested):
        """Fixate each advertised mode separately to keep valid combinations."""
        # Some cameras offer ranges extending to INT_MAX. Use a practical
        # default within each range and enforce the receiver's wire limits.
        target_width = min(requested[0] or 1920, 7680)
        target_height = min(requested[1] or 1080, 4320)
        target_fps = min(requested[2] or 30, 120)
        for index in range(caps.get_size()):
            mode = caps.get_structure(index).copy()
            if mode.get_name() not in ("video/x-raw", "image/jpeg"):
                continue
            if not (mode.has_field("width") and mode.has_field("height")):
                continue
            mode.fixate_field_nearest_int("width", target_width)
            mode.fixate_field_nearest_int("height", target_height)
            _, width = mode.get_int("width")
            _, height = mode.get_int("height")
            if not (0 < width <= 7680 and 0 < height <= 4320):
                continue
            # A missing or zero framerate denotes variable-rate capture.
            fps = target_fps
            if mode.has_field("framerate"):
                mode.fixate_field_nearest_fraction("framerate", target_fps, 1)
                valid, num, den = mode.get_fraction("framerate")
                if not valid or den <= 0:
                    continue
                if num:
                    fps = round(num / den)
            if 0 < fps <= 4096:
                yield width, height, fps

    def parameters(self):
        camera = self.camera()
        serial = int(camera.get_properties().get_string("object.serial"))
        requested = (self.untrusted_requested_width,
                     self.untrusted_requested_height,
                     self.untrusted_requested_fps)
        formats = list(self.modes(camera.get_caps(), requested))
        if not formats:
            raise RuntimeError(
                "PipeWire camera has no usable raw or JPEG modes"
            )
        formats.sort(key=lambda x: x[0] * x[1] * x[2], reverse=True)
        if requested[2]:
            formats.sort(key=lambda x: sum(
                (a - b) ** 2 for a, b in zip(x, requested)
            ))
        return (*formats[0], {"serial": serial})

    def pipeline(self, width: int, height: int, fps: int, **kwargs):
        # The camera may already be streaming a different mode for another
        # client. Convert locally to the fixed format announced over qrexec.
        return [
            "pipewiresrc",
            "name=camera",
            "always-copy=true",
            "stream-properties=props,node.dont-reconnect=(boolean)true,"
            "node.dont-fallback=(boolean)true",
            f"target-object={kwargs['serial']}",
            "!",
            "capsfilter",
            f"caps=video/x-raw,width={width},height={height},framerate={fps}/1;"
            f"image/jpeg,width={width},height={height},framerate={fps}/1;"
            "video/x-raw;image/jpeg",
            "!",
            "queue",
            "!",
            "decodebin",
            "!",
            "videoconvert",
            "!",
            "videoscale",
            "!",
            "videorate",
            "!",
            "capsfilter",
            f"caps=video/x-raw,format=I420,width={width},height={height},"
            f"framerate={fps}/1,pixel-aspect-ratio=1/1,"
            "interlace-mode=progressive",
            "!",
            # Copy frames to discard source-specific stride and padding.
            "videoflip",
            "!",
            "fdsink",
        ]

    def _cleanup_connect_state(self, key):
        try:
            qdb = qubesdb.QubesDB()
            qdb.rm(key)
        finally:
            os.unlink(self.pidfile.name)
            self.pidfile.close()
        # A waiting frontend can reconnect as soon as dom0 sees this update.
        qdb.write("/webcam-devices", "")

    def record_connect_state(self, remote_domain) -> None:
        assert self.port_id is not None
        # Service.validate_qube_names has checked the filename component.
        path = f"/run/qubes/qvc-webcam-{self.port_id}-{remote_domain}"
        # Keep the lock until the stream ends.
        # pylint: disable-next=consider-using-with
        self.pidfile = open(path, "a", encoding="ascii")
        fcntl.flock(self.pidfile, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.pidfile.truncate(0)
        self.pidfile.write(f"{os.getpid()}\n")
        self.pidfile.flush()

        key = f"/webcam-devices/{self.port_id}/to/{remote_domain}"
        atexit.register(self._cleanup_connect_state, key)
        qdb = qubesdb.QubesDB()
        qdb.write(key, remote_domain)
        qdb.write("/webcam-devices", "")


if __name__ == "__main__":
    _untrusted_arg = ""
    if len(sys.argv) == 2:
        _untrusted_arg = sys.argv[1]
    elif len(sys.argv) != 1:
        print("Must have 0 or 1 argument, not " + str(len(sys.argv)),
              file=sys.stderr)
        sys.exit(1)
    webcam = Webcam(untrusted_arg=_untrusted_arg)
