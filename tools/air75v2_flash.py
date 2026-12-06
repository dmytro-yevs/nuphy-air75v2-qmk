"""Flash a NuPhy Air75 V2 (STM32F072) through its ROM DFU bootloader on Windows.

Why not dfu-util: on some Windows PCs with Intel xHCI controllers (seen on a 700-series
chipset, Windows 11 build 26300) the F072 ROM bootloader stays in dfuDNBUSY after an
erase or write. Each DFU_GETSTATUS poll only sometimes makes it carry the operation out
(observed: 3 to 1744 polls per page). dfu-util sleeps bwPollTimeout between polls and
can wait minutes on one page; interrupting it leaves the bootloader stuck until the
keyboard is replugged. This tool keeps polling at random intervals, retries stalled
requests, reads back what is already in flash so an interrupted run resumes where it
stopped, verifies everything, and only then starts the firmware.

Requirements: Windows, Python 3.8+, the WinUSB driver bound to 0483:DF11 (QMK Toolbox
installs it: Tools > Install Drivers). No other packages.

Usage:
    python air75v2_flash.py firmware.bin            flash, verify, start the firmware
    python air75v2_flash.py firmware.bin --wait     wait for the bootloader to appear first
    python air75v2_flash.py firmware.bin --verify   only compare flash with the file
    python air75v2_flash.py --status                print the bootloader state

Enter the bootloader: Fn+P (VIA keymap, QK_BOOT) or, if the keyboard has no working
firmware, unplug it, hold the small button under the Caps Lock keycap and plug it in.
Exit codes: 0 ok, 1 bootloader not found, 2 verify failed, 3 bootloader did not finish
an operation (replug with the Caps button and run again: the run resumes), 4 bad file.
"""
import argparse
import ctypes as C
import ctypes.wintypes as W
import hashlib
import random
import sys
import time

if sys.platform != "win32":
    sys.exit("This tool is for Windows. On macOS/Linux use: dfu-util -a 0 -d 0483:df11 -s 0x08000000:leave -D firmware.bin")

VID_PID = "vid_0483&pid_df11"
BASE = 0x08000000
FLASH_SIZE = 128 * 1024       # STM32F072CB
PAGE = 2048                   # erase page size, also the DFU transfer size used here
GUID_DEVINTERFACE_USB_DEVICE = "A5DCBF10-6530-11D2-901F-00C04FB951ED"

# DFU 1.1 requests and states
DNLOAD, UPLOAD, GETSTATUS, CLRSTATUS, ABORT = 1, 2, 3, 4, 6
S_IDLE, S_DNLOAD_IDLE, S_DNBUSY, S_UPLOAD_IDLE, S_ERROR = 2, 5, 4, 9, 10
# DfuSe commands (ST AN3156)
CMD_SET_ADDRESS, CMD_ERASE = 0x21, 0x41

T0 = time.time()


def log(msg):
    print("[%6.1fs] %s" % (time.time() - T0, msg), flush=True)


class BootloaderBusy(Exception):
    pass


# ---------- WinUSB plumbing ----------
k32 = C.WinDLL("kernel32", use_last_error=True)
wu = C.WinDLL("winusb", use_last_error=True)
cm = C.WinDLL("cfgmgr32")


class GUID(C.Structure):
    _fields_ = [("d1", W.DWORD), ("d2", W.WORD), ("d3", W.WORD), ("d4", C.c_ubyte * 8)]


class SETUP(C.Structure):
    _pack_ = 1
    _fields_ = [("RequestType", C.c_ubyte), ("Request", C.c_ubyte), ("Value", W.USHORT),
                ("Index", W.USHORT), ("Length", W.USHORT)]


wu.WinUsb_Initialize.argtypes = [W.HANDLE, C.POINTER(C.c_void_p)]
wu.WinUsb_ControlTransfer.argtypes = [C.c_void_p, SETUP, C.c_void_p, W.ULONG, C.POINTER(W.ULONG), C.c_void_p]
wu.WinUsb_SetPipePolicy.argtypes = [C.c_void_p, C.c_ubyte, W.ULONG, W.ULONG, C.c_void_p]
wu.WinUsb_Free.argtypes = [C.c_void_p]
k32.CreateFileW.restype = W.HANDLE
k32.CreateFileW.argtypes = [W.LPCWSTR, W.DWORD, W.DWORD, C.c_void_p, W.DWORD, W.DWORD, W.HANDLE]
k32.CloseHandle.argtypes = [W.HANDLE]
INVALID_HANDLE = W.HANDLE(-1).value


def guid(s):
    p = s.split("-")
    g = GUID(int(p[0], 16), int(p[1], 16), int(p[2], 16))
    for i, b in enumerate(bytes.fromhex(p[3] + p[4])):
        g.d4[i] = b
    return g


def find_bootloader():
    g = guid(GUID_DEVINTERFACE_USB_DEVICE)
    n = W.ULONG()
    if cm.CM_Get_Device_Interface_List_SizeW(C.byref(n), C.byref(g), None, 0) != 0:
        return None
    buf = C.create_unicode_buffer(n.value)
    if cm.CM_Get_Device_Interface_ListW(C.byref(g), None, buf, n, 0) != 0:
        return None
    paths = C.wstring_at(C.addressof(buf), n.value).split("\0")
    return next((p for p in paths if VID_PID in p.lower()), None)


class Dfu:
    def __init__(self, path):
        self.h = k32.CreateFileW(path, 0xC0000000, 3, None, 3, 0x40000080, None)
        if self.h in (None, INVALID_HANDLE):
            err = C.get_last_error()
            hint = " (another program, e.g. dfu-util or QMK Toolbox, has it open)" if err == 5 else ""
            raise SystemExit("cannot open the bootloader: Win32 error %d%s" % (err, hint))
        self.wh = C.c_void_p()
        if not wu.WinUsb_Initialize(self.h, C.byref(self.wh)):
            err = C.get_last_error()
            k32.CloseHandle(self.h)
            raise SystemExit("WinUsb_Initialize failed (Win32 error %d): is the WinUSB driver installed "
                             "for 0483:DF11? QMK Toolbox > Tools > Install Drivers" % err)
        timeout = W.ULONG(3000)
        wu.WinUsb_SetPipePolicy(self.wh, 0, 0x03, 4, C.byref(timeout))  # PIPE_TRANSFER_TIMEOUT, EP0
        self.retries = 0

    def close(self):
        wu.WinUsb_Free(self.wh)
        k32.CloseHandle(self.h)

    def _ctrl(self, request_type, request, value, data_or_len):
        if isinstance(data_or_len, int):
            length, buf = data_or_len, (C.c_ubyte * max(data_or_len, 1))()
        else:
            length = len(data_or_len)
            buf = (C.c_ubyte * max(length, 1)).from_buffer_copy(bytes(data_or_len) or b"\0")
        got = W.ULONG()
        if not wu.WinUsb_ControlTransfer(self.wh, SETUP(request_type, request, value, 0, length),
                                         buf, length, C.byref(got), None):
            raise IOError("request %d failed, Win32 error %d" % (request, C.get_last_error()))
        return bytes(buf[:got.value])

    def _retry(self, fn, *args):
        for attempt in range(50):
            try:
                return fn(*args)
            except IOError:
                if attempt == 49:
                    raise
                self.retries += 1
                time.sleep(0.01)

    def status(self):
        s = self._retry(self._ctrl, 0xA1, GETSTATUS, 0, 6)
        return s[0], s[4]  # bStatus, bState

    def clrstatus(self):
        self._retry(self._ctrl, 0x21, CLRSTATUS, 0, b"")

    def abort(self):
        self._retry(self._ctrl, 0x21, ABORT, 0, b"")

    def upload(self, block, n):
        return self._retry(self._ctrl, 0xA1, UPLOAD, block, n)

    def wait_done(self, what, limit):
        """Poll GETSTATUS until the bootloader has carried out the last DNLOAD."""
        start, polls = time.time(), 0
        while True:
            st, state = self.status()
            polls += 1
            if state != S_DNBUSY:
                if st != 0 or state not in (S_IDLE, S_DNLOAD_IDLE):
                    raise IOError("%s: bootloader reports status %d, state %d" % (what, st, state))
                return polls
            if time.time() - start > limit:
                raise BootloaderBusy("%s: bootloader still busy after %d s (%d polls)" % (what, limit, polls))
            time.sleep(random.uniform(0.002, 0.06))  # random phase: a fixed interval can keep missing

    def send_dnload(self, block, data):
        """DNLOAD, retried if the request is refused. A refusal can also mean the request
        arrived and only its handshake was lost: then the bootloader has already left
        dfuIDLE/dfuDNLOAD-IDLE, and sending it again would be wrong."""
        for attempt in range(50):
            try:
                self._ctrl(0x21, DNLOAD, block, data)
                return
            except IOError:
                self.retries += 1
                try:
                    st, state = self.status()
                except IOError:
                    if not data:
                        return  # leaving DFU: the device may already be gone
                    raise
                if state not in (S_IDLE, S_DNLOAD_IDLE):
                    return  # accepted (dfuDNLOAD-SYNC / dfuDNBUSY / manifest)
                time.sleep(0.01)
        raise IOError("DNLOAD refused 50 times")

    def dnload(self, block, data, what, limit):
        self.send_dnload(block, data)
        time.sleep(0.02)
        return self.wait_done(what, limit)

    def command(self, cmd, addr, limit):
        return self.dnload(0, bytes([cmd]) + addr.to_bytes(4, "little"), "command 0x%02x @%08x" % (cmd, addr), limit)

    def to_idle(self, limit):
        for _ in range(6):
            st, state = self.status()
            if state == S_IDLE and st == 0:
                return
            if state == S_ERROR:
                self.clrstatus()
            elif state == S_DNBUSY:
                log("bootloader is still busy with an earlier operation; waiting for it")
                self.wait_done("earlier operation", limit)
            else:
                self.abort()
        raise IOError("cannot bring the bootloader to dfuIDLE (status %d, state %d)" % self.status())

    def read(self, length):
        self.to_idle(30)
        self.command(CMD_SET_ADDRESS, BASE, 30)
        self.abort()
        out = b""
        block = 2
        while len(out) < length:
            out += self.upload(block, PAGE)
            block += 1
        self.abort()
        return out[:length]


# ---------- firmware file ----------
def load_firmware(path):
    data = open(path, "rb").read()
    # QMK's .bin for stm32-dfu boards carries a 16-byte DFU suffix: ... 'UFD' bLength=16 CRC32
    if len(data) > 16 and data[-8:-5] == b"UFD" and data[-5] == 16:
        data = data[:-16]
    if not data or len(data) > FLASH_SIZE:
        log("firmware size %d bytes is not plausible for a 128 KB STM32F072" % len(data))
        sys.exit(4)
    if len(data) % 2:
        data += b"\xff"  # flash is programmed in half-words
    return data


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("firmware", nargs="?")
    ap.add_argument("--wait", action="store_true", help="wait up to 15 minutes for the bootloader")
    ap.add_argument("--verify", action="store_true", help="only compare flash with the file")
    ap.add_argument("--status", action="store_true", help="print the bootloader state and exit")
    ap.add_argument("--sha256", help="refuse to flash unless the file (as given) has this SHA-256")
    ap.add_argument("--op-timeout", type=int, default=300, help="seconds to wait for one erase/write (default 300)")
    a = ap.parse_args()
    if not a.status and not a.firmware:
        ap.error("give a firmware file")

    fw = None
    if a.firmware:
        raw = open(a.firmware, "rb").read()
        digest = hashlib.sha256(raw).hexdigest()
        if a.sha256 and digest != a.sha256.lower():
            log("SHA-256 mismatch: file %s, expected %s" % (digest, a.sha256.lower()))
            return 4
        fw = load_firmware(a.firmware)
        log("firmware %s: %d bytes, sha256 %s" % (a.firmware, len(fw), digest))

    path = find_bootloader()
    if not path and a.wait:
        log("waiting for the bootloader (Fn+P, or hold the button under Caps Lock while plugging in)")
        deadline = time.time() + 900
        while not path and time.time() < deadline:
            time.sleep(0.3)
            path = find_bootloader()
        time.sleep(1.5)
    if not path:
        log("STM32 bootloader 0483:DF11 not found")
        return 1

    d = Dfu(path)
    try:
        st, state = d.status()
        log("bootloader found: status %d, state %d" % (st, state))
        if a.status:
            return 0

        d.to_idle(a.op_timeout)
        current = d.read(len(fw))
        pages = (len(fw) + PAGE - 1) // PAGE
        todo = [p for p in range(pages) if current[p * PAGE:(p + 1) * PAGE] != fw[p * PAGE:(p + 1) * PAGE]]
        if a.verify:
            log("verify: %d of %d pages differ" % (len(todo), pages))
            return 2 if todo else 0
        log("%d of %d pages already match the file; writing %d" % (pages - len(todo), pages, len(todo)))

        for p in todo:
            if current[p * PAGE:(p + 1) * PAGE] != b"\xff" * len(current[p * PAGE:(p + 1) * PAGE]):
                polls = d.command(CMD_ERASE, BASE + p * PAGE, a.op_timeout)
                log("page %2d erased (%d polls)" % (p, polls))
        if todo:
            d.command(CMD_SET_ADDRESS, BASE, a.op_timeout)
        for p in todo:
            chunk = fw[p * PAGE:(p + 1) * PAGE]
            polls = d.dnload(2 + p, chunk, "write page %d" % p, a.op_timeout)
            log("page %2d written (%d polls)" % (p, polls))

        back = d.read(len(fw))
        bad = [p for p in range(pages) if back[p * PAGE:(p + 1) * PAGE] != fw[p * PAGE:(p + 1) * PAGE]]
        if bad:
            log("VERIFY FAILED on pages %s: run again to rewrite them" % bad)
            return 2
        log("verified: all %d bytes match" % len(fw))

        # Leave DFU: address pointer to the vector table, zero-length DNLOAD, then GETSTATUS
        # until the bootloader jumps to the firmware and drops off the bus.
        d.to_idle(a.op_timeout)
        d.command(CMD_SET_ADDRESS, BASE, a.op_timeout)
        d.send_dnload(2, b"")
        errors = 0
        for _ in range(3000):
            try:
                d._ctrl(0xA1, GETSTATUS, 0, 6)
                errors = 0
            except IOError:
                errors += 1
                if errors >= 10:
                    break
            time.sleep(random.uniform(0.002, 0.06))
        if errors >= 10:
            log("done: the keyboard left the bootloader and is starting the firmware")
        else:
            log("written and verified, but the bootloader did not start it: unplug and plug the keyboard back in")
        return 0
    except BootloaderBusy as e:
        log(str(e))
        log("unplug the keyboard, hold the button under Caps Lock, plug it in and run this again: it resumes")
        return 3
    finally:
        if d.retries:
            log("(%d requests were retried)" % d.retries)
        d.close()


if __name__ == "__main__":
    sys.exit(main())
