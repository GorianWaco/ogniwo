"""Odczyt baterii Naga V3 Pro bez sterownika OpenRazer.

OpenRazer 3.12 nie zna PID 00E7/00E8. Mysz mówi tym samym raportem HID
co Naga V2 Pro: 90 bajtów, transaction id 0x1F. Odbiornik HyperSpeed
przyjmuje raporty na interfejsie 3, kabel na interfejsie 0.

hidraw tej myszy jest zwykle tylko dla roota. Węzeł USB da się otworzyć
bez dodatkowej reguły udev, więc gdy hidraw jest zamknięty, Ogniwo
czyta baterię przez raporty sterujące USB na interfejsie sterującym.
"""

from __future__ import annotations

import array
import ctypes
import errno
import fcntl
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path

REPORT_LEN = 90
TRANSACTION_ID = 0x1F
HID_ROOT = Path("/sys/bus/hid/devices")
HIDRAW_ROOT = Path("/sys/class/hidraw")
USB_ROOT = Path("/dev/bus/usb")

# pid -> (nazwa, numer interfejsu sterującego, czas oczekiwania w sekundach)
NAGA_V3_PRO = {
    0x00E7: ("Razer Naga V3 Pro", 0, 0.04),
    0x00E8: ("Razer Naga V3 Pro", 3, 0.12),
}

CMD_BATTERY = (0x07, 0x80, 0x02)
CMD_CHARGING = (0x07, 0x84, 0x02)
CMD_IDLE_GET = (0x07, 0x83, 0x02)
CMD_IDLE_SET = (0x07, 0x03, 0x02)

STATUS_NEW = 0x00
STATUS_BUSY = 0x01
STATUS_OK = 0x02
STATUS_TIMEOUT = 0x04

USBDEVFS_DISCONNECT_CLAIM_IF_DRIVER = 0x01
USB_CTRL_RETRIES = 5

_USB_LOCK = threading.Lock()


def _ioc(direction: int, typ: str, nr: int, size: int) -> int:
    return (direction << 30) | (size << 16) | (ord(typ) << 8) | nr


def hidiocsfeature(length: int) -> int:
    return _ioc(3, "H", 0x06, length)


def hidiocgfeature(length: int) -> int:
    return _ioc(3, "H", 0x07, length)


class _CtrlTransfer(ctypes.Structure):
    _fields_ = [
        ("bRequestType", ctypes.c_uint8),
        ("bRequest", ctypes.c_uint8),
        ("wValue", ctypes.c_uint16),
        ("wIndex", ctypes.c_uint16),
        ("wLength", ctypes.c_uint16),
        ("timeout", ctypes.c_uint32),
        ("data", ctypes.c_void_p),
    ]


class _DisconnectClaim(ctypes.Structure):
    _fields_ = [
        ("interface", ctypes.c_uint),
        ("flags", ctypes.c_uint),
        ("driver", ctypes.c_char * 256),
    ]


class _UsbIoctl(ctypes.Structure):
    _fields_ = [
        ("ifno", ctypes.c_int),
        ("ioctl_code", ctypes.c_int),
        ("data", ctypes.c_void_p),
    ]


USBDEVFS_CONTROL = _ioc(3, "U", 0, ctypes.sizeof(_CtrlTransfer))
USBDEVFS_CLAIMINTERFACE = _ioc(2, "U", 15, 4)
USBDEVFS_RELEASEINTERFACE = _ioc(2, "U", 16, 4)
USBDEVFS_IOCTL = _ioc(3, "U", 18, ctypes.sizeof(_UsbIoctl))
USBDEVFS_DISCONNECT = _ioc(0, "U", 22, 0)
USBDEVFS_CONNECT = _ioc(0, "U", 23, 0)
USBDEVFS_DISCONNECT_CLAIM = _ioc(2, "U", 27, ctypes.sizeof(_DisconnectClaim))


def crc(report: bytes | bytearray) -> int:
    value = 0
    for byte in report[2:88]:
        value ^= byte
    return value


def build_report(
    command_class: int,
    command_id: int,
    data_size: int,
    arguments: bytes = b"",
    transaction_id: int = TRANSACTION_ID,
) -> bytes:
    buf = bytearray(REPORT_LEN)
    buf[1] = transaction_id & 0xFF
    buf[5] = data_size & 0xFF
    buf[6] = command_class & 0xFF
    buf[7] = command_id & 0xFF
    if arguments:
        buf[8 : 8 + len(arguments)] = arguments
    buf[88] = crc(buf)
    return bytes(buf)


def parse_pid(hid_id: str) -> int | None:
    # HID_ID=0003:00001532:000000E8
    parts = hid_id.strip().split(":")
    if len(parts) < 3:
        return None
    try:
        return int(parts[2], 16)
    except ValueError:
        return None


@dataclass(frozen=True)
class HidMouse:
    name: str
    pid: int
    serial: str
    hidraw: Path | None
    interface: int
    wait_s: float
    sysfs: Path
    usb: Path | None = None


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace").strip()


def _interface_number(hid_dev: Path) -> int | None:
    usb_iface = hid_dev.resolve().parent
    try:
        return int(_read_text(usb_iface / "bInterfaceNumber"), 16)
    except (OSError, ValueError):
        return None


def _hidraw_node(hid_dev: Path) -> Path | None:
    hidraw_dir = hid_dev / "hidraw"
    if hidraw_dir.is_dir():
        nodes = sorted(hidraw_dir.iterdir())
        if nodes:
            return Path("/dev") / nodes[0].name
    if HIDRAW_ROOT.is_dir():
        target = hid_dev.resolve()
        for entry in HIDRAW_ROOT.iterdir():
            try:
                if (entry / "device").resolve() == target:
                    return Path("/dev") / entry.name
            except OSError:
                continue
    return None


def usb_devnode(hid_dev: Path) -> Path | None:
    try:
        usb_dev = hid_dev.resolve().parent.parent
        bus = int(_read_text(usb_dev / "busnum"))
        dev = int(_read_text(usb_dev / "devnum"))
    except (OSError, ValueError):
        return None
    node = USB_ROOT / f"{bus:03d}" / f"{dev:03d}"
    return node if node.exists() else None


def discover_hid(root: Path = HID_ROOT) -> list[HidMouse]:
    if not root.is_dir():
        return []
    found: list[HidMouse] = []
    seen: set[str] = set()
    for dev in sorted(path for path in root.iterdir() if path.is_dir()):
        uevent = dev / "uevent"
        try:
            text = uevent.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        fields = dict(
            line.split("=", 1) for line in text.splitlines() if "=" in line
        )
        pid = parse_pid(fields.get("HID_ID", ""))
        if pid not in NAGA_V3_PRO:
            continue
        name, want_iface, wait_s = NAGA_V3_PRO[pid]
        iface = _interface_number(dev)
        if iface != want_iface:
            continue
        node = _hidraw_node(dev)
        usb = usb_devnode(dev)
        if node is None and usb is None:
            continue
        serial = fields.get("HID_UNIQ", "").strip()
        key = serial or f"{pid:04x}:{dev.name}"
        if key in seen:
            continue
        seen.add(key)
        found.append(
            HidMouse(
                name=name,
                pid=pid,
                serial=serial,
                hidraw=node,
                interface=want_iface,
                wait_s=wait_s,
                sysfs=dev,
                usb=usb,
            )
        )
    return found


class HidError(OSError):
    pass


def _hidraw_accessible(node: Path | None) -> bool:
    return node is not None and os.access(node, os.R_OK | os.W_OK)


def _parse_response(response: bytes, command: tuple[int, int, int]) -> bytes:
    if len(response) != REPORT_LEN:
        raise HidError("Za krótka odpowiedź myszy")
    if response[6] != command[0] or response[7] != command[1]:
        raise HidError("Odpowiedź myszy nie pasuje do zapytania")
    if response[0] not in (STATUS_OK, STATUS_BUSY, STATUS_NEW, STATUS_TIMEOUT):
        raise HidError(f"Mysz odrzuciła polecenie (status {response[0]:02x})")
    return response


def _transact_hidraw_fd(
    fd: int, mouse: HidMouse, command: tuple[int, int, int], arguments: bytes
) -> bytes:
    request = build_report(command[0], command[1], command[2], arguments)
    try:
        out = array.array("B", bytes([0]) + request)
        fcntl.ioctl(fd, hidiocsfeature(len(out)), out, True)
        time.sleep(mouse.wait_s)
        inp = array.array("B", bytes([0]) + bytes(REPORT_LEN))
        fcntl.ioctl(fd, hidiocgfeature(len(inp)), inp, True)
    except OSError as exc:
        raise HidError(f"Mysz nie odpowiedziała ({mouse.hidraw}): {exc}") from exc
    return _parse_response(bytes(inp[1:]), command)


def _usb_control(fd: int, reqtype: int, request: int, index: int, data: bytearray) -> int:
    buf = (ctypes.c_ubyte * len(data)).from_buffer(data)
    transfer = _CtrlTransfer(
        reqtype,
        request,
        0x0300,
        index,
        len(data),
        1000,
        ctypes.addressof(buf),
    )
    return fcntl.ioctl(fd, USBDEVFS_CONTROL, transfer)


def _usb_claim(fd: int, interface: int) -> None:
    claim = _DisconnectClaim(
        interface, USBDEVFS_DISCONNECT_CLAIM_IF_DRIVER, b"usbhid"
    )
    try:
        fcntl.ioctl(fd, USBDEVFS_DISCONNECT_CLAIM, claim)
        return
    except OSError:
        pass
    disconnect = _UsbIoctl(interface, USBDEVFS_DISCONNECT, None)
    try:
        fcntl.ioctl(fd, USBDEVFS_IOCTL, disconnect)
    except OSError as exc:
        if exc.errno not in (errno.ENODATA, errno.EINVAL, errno.ENODEV):
            raise
    fcntl.ioctl(fd, USBDEVFS_CLAIMINTERFACE, ctypes.c_uint(interface))


def _usb_release(fd: int, interface: int) -> None:
    try:
        fcntl.ioctl(fd, USBDEVFS_RELEASEINTERFACE, ctypes.c_uint(interface))
    except OSError:
        pass
    connect = _UsbIoctl(interface, USBDEVFS_CONNECT, None)
    try:
        fcntl.ioctl(fd, USBDEVFS_IOCTL, connect)
    except OSError:
        pass


def _transact_usb_fd(
    fd: int, mouse: HidMouse, command: tuple[int, int, int], arguments: bytes
) -> bytes:
    usb = mouse.usb or usb_devnode(mouse.sysfs)
    request = build_report(command[0], command[1], command[2], arguments)
    try:
        out = bytearray(request)
        _usb_control(fd, 0x21, 0x09, mouse.interface, out)
        time.sleep(mouse.wait_s)
        inp = bytearray(REPORT_LEN)
        _usb_control(fd, 0xA1, 0x01, mouse.interface, inp)
    except OSError as exc:
        raise HidError(f"Mysz nie odpowiedziała ({usb}): {exc}") from exc
    return _parse_response(bytes(inp), command)


class HidLink:
    """Jedno otwarcie myszy na kilka poleceń. USB claim tylko raz, żeby nie szarpać kursora."""

    def __init__(self, mouse: HidMouse) -> None:
        self.mouse = mouse
        self._fd: int | None = None
        self._usb = False
        self._claimed = False
        self._locked = False

    def __enter__(self) -> HidLink:
        if self._open_hidraw():
            return self
        self._open_usb()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        if self._claimed and self._fd is not None:
            _usb_release(self._fd, self.mouse.interface)
            self._claimed = False
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None
        if self._locked:
            _USB_LOCK.release()
            self._locked = False
        self._usb = False

    def _open_hidraw(self) -> bool:
        node = self.mouse.hidraw
        if not _hidraw_accessible(node) or node is None:
            return False
        try:
            self._fd = os.open(node, os.O_RDWR)
        except OSError:
            return False
        self._usb = False
        return True

    def _open_usb(self) -> None:
        usb = self.mouse.usb or usb_devnode(self.mouse.sysfs)
        if usb is None:
            raise HidError("Nie widzę węzła USB myszy Naga V3 Pro")
        _USB_LOCK.acquire()
        self._locked = True
        try:
            self._fd = os.open(usb, os.O_RDWR)
            _usb_claim(self._fd, self.mouse.interface)
            self._claimed = True
            self._usb = True
        except OSError as exc:
            self.close()
            raise HidError(f"Brak dostępu do {usb}: {exc}") from exc

    def _switch_to_usb(self) -> None:
        self.close()
        self._open_usb()

    def _once(self, command: tuple[int, int, int], arguments: bytes) -> bytes:
        if self._fd is None:
            raise HidError("Mysz nie jest otwarta")
        if self._usb:
            return _transact_usb_fd(self._fd, self.mouse, command, arguments)
        return _transact_hidraw_fd(self._fd, self.mouse, command, arguments)

    def transact(self, command: tuple[int, int, int], arguments: bytes = b"") -> bytes:
        last_error: Exception | None = None
        for attempt in range(USB_CTRL_RETRIES):
            try:
                response = self._once(command, arguments)
            except HidError as exc:
                last_error = exc
                if not self._usb and (self.mouse.usb is not None or usb_devnode(self.mouse.sysfs)):
                    self._switch_to_usb()
                    continue
                if attempt + 1 >= USB_CTRL_RETRIES:
                    raise
                time.sleep(self.mouse.wait_s)
                continue
            if response[0] == STATUS_OK:
                return response
            last_error = HidError(f"Mysz zajęta (status {response[0]:02x})")
            time.sleep(self.mouse.wait_s)
        if last_error is not None:
            raise last_error
        raise HidError("Mysz nie odpowiedziała")


def transact(mouse: HidMouse, command: tuple[int, int, int], arguments: bytes = b"") -> bytes:
    with HidLink(mouse) as link:
        return link.transact(command, arguments)


def read_battery_raw(mouse: HidMouse) -> int:
    response = transact(mouse, CMD_BATTERY)
    return int(response[9])


def read_hid_sample(mouse: HidMouse) -> tuple[int, bool | None]:
    """Bateria i ładowanie w jednym claimie USB."""
    with HidLink(mouse) as link:
        raw = int(link.transact(CMD_BATTERY)[9])
        try:
            charging = link.transact(CMD_CHARGING)[9] != 0
        except HidError:
            charging = None
        return raw, charging


def read_charging(mouse: HidMouse) -> bool | None:
    try:
        response = transact(mouse, CMD_CHARGING)
    except HidError:
        return None
    return response[9] != 0


def read_idle_seconds(mouse: HidMouse) -> int | None:
    response = transact(mouse, CMD_IDLE_GET)
    seconds = (response[8] << 8) | response[9]
    return seconds if seconds > 0 else None


def write_idle_seconds(mouse: HidMouse, seconds: int) -> None:
    value = max(60, min(3600, int(seconds)))
    arguments = bytes([(value >> 8) & 0xFF, value & 0xFF])
    transact(mouse, CMD_IDLE_SET, arguments)
