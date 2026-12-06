"""Tests air75v2_flash.py against a simulated STM32 DfuSe bootloader that behaves like the
flaky one: operations run only on some GETSTATUS polls, requests are randomly refused.

    python tools/test_air75v2_flash.py
"""
import importlib.util
import os
import random
import sys
import tempfile

spec = importlib.util.spec_from_file_location("fl", os.path.join(os.path.dirname(os.path.abspath(__file__)), "air75v2_flash.py"))
fl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fl)
random.seed(int(sys.argv[1]) if len(sys.argv) > 1 else 1)
FW = os.path.join(tempfile.mkdtemp(), "fw.bin")
open(FW, "wb").write(bytes(random.randrange(256) for _ in range(60190)))


class Sim:
    def __init__(self, flash, p_exec=0.05, p_stall=0.03):
        self.flash, self.p_exec, self.p_stall = flash, p_exec, p_stall
        self.state, self.status_, self.pointer, self.pending, self.left = 2, 0, fl.BASE, None, False
        self.ops = 0

    def ctrl(self, rt, req, val, data):
        if self.left:
            raise IOError("gone")
        if random.random() < self.p_stall:
            raise IOError("stall")
        if req == fl.GETSTATUS:
            if self.state == 3:
                self.state = 4
            elif self.state == 4 and random.random() < self.p_exec:
                self.execute()
            elif self.state == 7:
                self.left = True
            return bytes([self.status_, 40, 0, 0, self.state, 0])
        if req == fl.DNLOAD:
            if self.state not in (2, 5):
                raise IOError("stall: DNLOAD in state %d" % self.state)
            if len(data) == 0:
                self.state = 7
                return b""
            self.pending = (val, bytes(data))
            self.state = 3
            if random.random() < self.p_stall:
                raise IOError("handshake lost after the request was accepted")
            return b""
        if req == fl.UPLOAD:
            if self.state not in (2, 9):
                raise IOError("stall: UPLOAD in state %d" % self.state)
            self.state = 9
            off = self.pointer - fl.BASE + (val - 2) * 2048
            return bytes(self.flash[off:off + data])
        if req == fl.ABORT or req == fl.CLRSTATUS:
            self.state, self.status_ = 2, 0
            return b""
        raise IOError("unknown request %d" % req)

    def execute(self):
        block, data = self.pending
        self.ops += 1
        if block == 0:
            if data[0] == fl.CMD_SET_ADDRESS:
                self.pointer = int.from_bytes(data[1:5], "little")
            elif data[0] == fl.CMD_ERASE:
                self.pointer = int.from_bytes(data[1:5], "little")
                off = (self.pointer - fl.BASE) // 2048 * 2048
                self.flash[off:off + 2048] = b"\xff" * 2048
        else:
            off = self.pointer - fl.BASE + (block - 2) * 2048
            if any(b != 0xFF for b in self.flash[off:off + len(data)]):
                self.state, self.status_ = 10, 0x0A
                return
            self.flash[off:off + len(data)] = data
        self.state = 5


def run(sim, *args):
    fl.find_bootloader = lambda: "sim"
    def init(self, path):
        self.retries = 0
    fl.Dfu.__init__ = init
    fl.Dfu._ctrl = lambda self, rt, req, val, data: sim.ctrl(rt, req, val, data)
    fl.Dfu.close = lambda self: None
    fl.time.sleep = lambda s: None
    sys.argv = ["air75v2_flash.py", *args]
    return fl.main()


fw = fl.load_firmware(FW)
ok = True

# 1. blank chip
flash = bytearray(b"\xff" * fl.FLASH_SIZE)
code = run(Sim(flash), FW)
print("case 1 blank chip: exit", code, "match", flash[:len(fw)] == fw)
ok &= code == 0 and flash[:len(fw)] == fw

# 2. old firmware everywhere (needs erase) + 3. interrupted run: pages 0-4 done, page 5 half written, rest old
old = bytes(random.randrange(256) for _ in range(len(fw)))
flash = bytearray(old + b"\xff" * (fl.FLASH_SIZE - len(old)))
code = run(Sim(flash), FW)
print("case 2 old firmware: exit", code, "match", flash[:len(fw)] == fw)
ok &= code == 0 and flash[:len(fw)] == fw

flash = bytearray(fw[:5 * 2048] + fw[5 * 2048:5 * 2048 + 700] + b"\xff" * (2048 - 700) + old[6 * 2048:] + b"\xff" * (fl.FLASH_SIZE - len(fw)))
sim = Sim(flash)
code = run(sim, FW)
print("case 3 resume: exit", code, "match", flash[:len(fw)] == fw, "bootloader operations", sim.ops)
ok &= code == 0 and flash[:len(fw)] == fw

# 4. bootloader that never finishes: must give up with exit 3, not hang
flash = bytearray(b"\xff" * fl.FLASH_SIZE)
code = run(Sim(flash, p_exec=0.0), FW, "--op-timeout", "0")
print("case 4 stuck bootloader: exit", code)
ok &= code == 3

# 5. verify-only on a correct chip, and on a wrong one
flash = bytearray(fw + b"\xff" * (fl.FLASH_SIZE - len(fw)))
c1 = run(Sim(flash), FW, "--verify")
flash[100] ^= 1
c2 = run(Sim(flash), FW, "--verify")
print("case 5 verify: correct ->", c1, " wrong ->", c2)
ok &= c1 == 0 and c2 == 2

print("ALL PASSED" if ok else "FAILED")
sys.exit(0 if ok else 1)
