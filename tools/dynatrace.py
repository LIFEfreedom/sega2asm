#!/usr/bin/env python3
"""Трасса Dyna Brothers 2: игра на ядре 68000, и что она по кадрам велит звуку.

    python tools/dynatrace.py                  все сценарии, таблицы по кадрам
    python tools/dynatrace.py storm quake-ai   только названные
    python tools/dynatrace.py --list           список сценариев
    python tools/dynatrace.py --mail storm     ещё и записи в ящик Z80
    python tools/dynatrace.py --shots DIR storm   картинки каждого десятого кадра
    python tools/dynatrace.py --doc            все сценарии -> docs/game-sound-trace.md
    python tools/dynatrace.py --check          прогнать всё заново и сверить с этим документом

ROM загружается с включения и доходит до первого этапа ﾚﾝｼｭｳ нажатиями Start;
снимок машины в партии — общее начало всех сценариев. Сценарий зовёт процедуру
ROM (колбэк погоды игрока, эффект ИИ, сцену этапа) на входе `GameFrameTick`
`$0162D4`, как её позвал бы главный цикл, и пишет каждую операцию звука: трап
line-F (`$FF2D`…`$FF38`), `trap #0`, запись в `SoundRequest` и в ящик Z80.
Кадр 0 — кадр вызова, счёт — по прерываниям кадра, как в «Погоде по кадрам»
`docs/game-sound-events.md`.

Что здесь настоящее, а что модель:

* код — весь из ROM, включая обработчики `$000668` (line-F) и `$0005AE`
  (прерывание кадра); ядро отдаёт исключение в хук, и вход в вектор делает
  `_intr`, как и `rte` с `rtr`, которых ядро не знает;
* такты — `m68kcycles.py`; кадр NTSC — 262 строки по 488 тактов, первые 38 —
  гашение. Запрос прерывания под маской ждёт, как у VDP;
* порт данных VDP и DMA — по пропускной способности: 205 байт на строку в
  гашении (или при выключенном показе), 18 на строку показа, очередь 4 слова;
* Z80 не исполняется (`render.c` исполняет). От него взято то, чего ждёт
  68000: команда из `$1C0A` забрана в начале кадра, `$E1` и конец затухания
  обнуляют `$1C09`–`$1F9F`, в `$1C09` стоит `$80` — драйвер свободен.

Строчных прерываний нет: в партии их не включают (`$00D946` — рябь — мерит
строки сам, ожиданием HBlank).
"""
import ctypes
import os
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from unicorn import (UC_ARCH_M68K, UC_HOOK_BLOCK, UC_HOOK_INTR, UC_HOOK_MEM_UNMAPPED,  # noqa: E402
                     UC_HOOK_MEM_WRITE, UC_HOOK_MEM_WRITE_PROT, UC_MODE_BIG_ENDIAN, UC_PROT_ALL, UC_PROT_EXEC,
                     UC_PROT_READ, Uc, UcError)
from unicorn import m68k_const as M  # noqa: E402

import m68kcycles  # noqa: E402
from paths import rom_path  # noqa: E402
from vdp import Vdp  # noqa: E402

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

ROM = open(rom_path(), "rb").read()

LINE = 488                       # тактов 68000 на строку
FRAME = 262 * LINE
VBLANK = 38 * LINE               # строки 224-261, с них кадр здесь и начинается
WAIT_OFF, WAIT_ON = 0x000AC0, 0x000ACC      # два цикла VDPWaitVBlank `$000AB6`
VINT_VECTOR = 0x78
LINE_F = 11
BUTTONS = "UDLRBCAS"

GAME_STATE = 0xFF0564
SOUND_REQUEST = 0xFF0282
DELAY_TIMER = 0xFF0062
PLAYER1, PLAYER2 = 0xFF9C84, 0xFF9CDA
GAME_TICK = 0xFFE05C
GAME_FRAME = 0x0162D4            # GameFrameTick
AI_PICK_LINE = 0x02B8BC
TERRAIN_MAP = 0xFFACEA           # слово на клетку, 40x40
OUTCOME = 0xFFE0BF               # MissionOutcomeOverride

SOUND_TRAPS = {0xFF2D, 0xFF2F, 0xFF30, 0xFF31, 0xFF33, 0xFF35, 0xFF36, 0xFF37, 0xFF38}
WITH_ARG = {0xFF2D, 0xFF2F, 0xFF30, 0xFF35, 0xFF38}

DATA = [getattr(M, "UC_M68K_REG_D%d" % i) for i in range(8)]
ADDR = [getattr(M, "UC_M68K_REG_A%d" % i) for i in range(8)]
PC, SR, SP = M.UC_M68K_REG_PC, M.UC_M68K_REG_SR, M.UC_M68K_REG_A7


def pad_byte(buttons):
    v = 0
    for ch in buttons:
        v |= 1 << BUTTONS.index(ch)
    return v


class TimedVdp(Vdp):
    """VDP, который берёт с 68000 такты за порт данных и DMA."""

    def __init__(self, read_word, machine):
        Vdp.__init__(self, read_word)
        self.machine = machine
        self.busy = 0.0          # такт кадра, к которому очередь записи пуста

    def _slow(self):
        return self.reg[1] & 0x40 and self.machine.spent % FRAME >= VBLANK

    def _data(self, w):
        m = self.machine
        wide = self.code & 0x0F == 1
        slot = (LINE / 18.0 if self._slow() else LINE / 205.0) * (2 if wide else 1)
        self.busy = max(self.busy, m.spent) + slot
        over = self.busy - m.spent - 4 * slot
        if over > 0:
            m.spent += int(over)
        Vdp._data(self, w)

    def _dma_68k(self):
        left = self._length() * 2
        m = self.machine
        while left > 0:
            rate = 18.0 if self._slow() else 205.0
            at = m.spent % FRAME
            room = (VBLANK if at < VBLANK else FRAME) - at
            part = min(left, max(2, int(room * rate / LINE)))
            m.spent += int(part * LINE / rate)
            left -= part
        Vdp._dma_68k(self)


class Machine:
    SCRATCH = 0x00900000
    RETURN = SCRATCH + 0x60      # сюда возвращается позванная процедура

    def __init__(self, rom=ROM):
        self.rom = bytes(rom)
        uc = self.uc = Uc(UC_ARCH_M68K, UC_MODE_BIG_ENDIAN)
        uc.ctl_set_cpu_model(M.UC_CPU_M68K_M68000)
        uc.mem_map(0, 0x400000, UC_PROT_READ | UC_PROT_EXEC)
        uc.mem_write(0, self.rom)
        self.ram = ctypes.create_string_buffer(0x10000)
        uc.mem_map_ptr(0x00FF0000, 0x10000, UC_PROT_ALL, self.ram)
        uc.mem_map_ptr(0xFFFF0000, 0x10000, UC_PROT_ALL, self.ram)
        self.z80 = bytearray(0x2000)
        self.th, self.pad = 1, 0
        self.spent = 0
        self.vint = False
        self.frames = 0
        self.frame_sp = None
        self.fault = None
        self.stop_at = None
        self.reached = False
        self.left = False
        self.block = self.end = 0
        self.log = []
        self.mail = []
        self.cost = {}
        uc.mmio_map(0xA00000, 0x20000, self._io_read, None, self._io_write, None)
        uc.mmio_map(0xC00000, 0x1000, self._vdp_read, None, self._vdp_write, None)
        self.vdp = TimedVdp(self._bus_word, self)
        uc.hook_add(UC_HOOK_MEM_UNMAPPED, self._unmapped)
        uc.hook_add(UC_HOOK_INTR, self._intr)
        uc.hook_add(UC_HOOK_BLOCK, self._block)
        uc.hook_add(UC_HOOK_MEM_WRITE_PROT, lambda *a: True, None, 0, 0x3FFFFF)
        for base in (0, 0xFF000000):
            uc.hook_add(UC_HOOK_MEM_WRITE, self._request, None, base + SOUND_REQUEST, base + SOUND_REQUEST)
        uc.mem_map(self.SCRATCH, 0x1000, UC_PROT_ALL)
        self.stub_irq = self.SCRATCH + 0x20
        vint = struct.unpack_from(">I", self.rom, VINT_VECTOR)[0]
        uc.mem_write(self.stub_irq, bytes.fromhex("40E7" "46FC2600" "4EF9") + struct.pack(">I", vint))
        uc.mem_write(self.RETURN, bytes.fromhex("4E71" "60FC"))
        ssp, self.pc = struct.unpack_from(">II", self.rom, 0)
        uc.reg_write(SR, 0x2700)
        uc.reg_write(SP, ssp)

    # --- память ---

    def read(self, address, length):
        a = address & 0xFFFF
        return bytes(self.ram.raw[a:a + length])

    def word(self, address):
        return struct.unpack(">H", self.read(address, 2))[0]

    def long(self, address):
        return struct.unpack(">I", self.read(address, 4))[0]

    def write(self, address, data):
        ctypes.memmove(ctypes.addressof(self.ram) + (address & 0xFFFF), bytes(data), len(data))

    def _bus_word(self, address):
        a = address & 0xFFFFFE
        if a < len(self.rom):
            return self.rom[a] << 8 | self.rom[a + 1]
        if a >= 0xFF0000:
            return struct.unpack_from(">H", self.ram, a & 0xFFFF)[0]
        return 0

    def _io_read(self, uc, offset, size, user):
        a = 0xA00000 + offset
        if a < 0xA04000:
            v = self.z80[offset & 0x1FFF]
            return v << 8 | v if size == 2 else v
        if a in (0xA10000, 0xA10001):
            return 0x20                                 # японская NTSC, без дисковода
        if a in (0xA10002, 0xA10003):
            p = self.pad
            if self.th:
                return 0x40 | ~p & 0x3F
            return ~(p & 3 | (p >> 6 & 1) << 4 | (p >> 7 & 1) << 5) & 0x33
        if a in (0xA10004, 0xA10005):
            return 0x7F
        return 0                                        # шина Z80 выдана, TMSS нет

    def _io_write(self, uc, offset, size, value, user):
        a = 0xA00000 + offset
        if a < 0xA04000:
            if size == 2:
                self._z80_write(offset, value >> 8 & 0xFF)
                offset += 1
            self._z80_write(offset, value & 0xFF)
        elif a in (0xA10002, 0xA10003):
            self.th = value >> 6 & 1

    def _z80_write(self, offset, value):
        a = offset & 0x1FFF
        self.z80[a] = value
        if 0x1C04 <= a <= 0x1C14:
            self.mail.append((self.frames, a, value))

    def _request(self, uc, access, address, size, value, user):
        if value & 0xFF:
            self.log.append((self.frames, self.block, "request", value & 0xFF))
        return True

    def _vdp_read(self, uc, offset, size, user):
        if 4 <= offset < 8:
            self.vdp.pending = False
            bits = 0x3608 if self.spent % FRAME < VBLANK else 0x3600
            # Бит 2 — гашение строки: последние 84 такта из 488.
            if self.spent % LINE >= LINE - 84:
                bits |= 4
            return bits if size == 2 else bits & 0xFF if offset & 1 else bits >> 8
        return self.vdp.read(offset, size) if offset < 4 else 0

    def _vdp_write(self, uc, offset, size, value, user):
        self.vdp.write(offset, size, value)

    def _unmapped(self, uc, access, address, size, value, user):
        self.fault = "обращение к $%08X (вид %d) из $%06X" % (address, access, uc.reg_read(PC))
        return False

    # --- исключения ---

    def _intr(self, uc, intno, user):
        sp = uc.reg_read(SP)
        pc = uc.reg_read(PC)
        if intno == 0x100:                              # rte: слово SR и адрес, формата у 68000 нет
            sr, back = struct.unpack(">HI", bytes(uc.mem_read(sp, 6)))
            uc.reg_write(SP, (sp + 6) & 0xFFFFFFFF)
            uc.reg_write(SR, sr)
            uc.reg_write(PC, back)
            if sp == self.frame_sp:
                self.frame_sp = None
                uc.emu_stop()
            return
        if intno == 4 and uc.mem_read(pc, 2) == b"\x4e\x77":     # rtr (`HpTakeDamage`, `$01D246`)
            ccr, back = struct.unpack(">HI", bytes(uc.mem_read(sp, 6)))
            uc.reg_write(SP, (sp + 6) & 0xFFFFFFFF)
            uc.reg_write(SR, uc.reg_read(SR) & 0xFF00 | ccr & 0x1F)
            uc.reg_write(PC, back)
            return
        if intno == LINE_F or 32 <= intno < 48:
            # `trap #n` возвращается за собой, line-F — на себя: обработчик
            # `$000668` сам берёт опкод по этому адресу и сдвигает его.
            self._note(uc, intno, pc, sp)
            sp = (sp - 6) & 0xFFFFFFFF
            uc.mem_write(sp, struct.pack(">HI", uc.reg_read(SR) & 0xFFFF, pc + 2 if intno >= 32 else pc))
            uc.reg_write(SP, sp)
            uc.reg_write(PC, struct.unpack_from(">I", self.rom, intno * 4)[0])
            return
        self.fault = "исключение %d в $%06X" % (intno, pc)
        uc.emu_stop()

    def _note(self, uc, intno, pc, sp):
        if 0x1C00 <= pc < 0x2000:                       # трапы внутри трапов звука — не места
            return
        if intno == 32:
            self.log.append((self.frames, pc, "trap #0", uc.reg_read(DATA[0]) & 0xFF))
            return
        op = self._bus_word(pc) if intno == LINE_F else 0
        if op in SOUND_TRAPS:
            arg = uc.mem_read(sp + 1, 1)[0] if op in WITH_ARG else None
            self.log.append((self.frames, pc, "$%04X" % op, arg))

    # --- исполнение ---

    def _block(self, uc, address, size, user):
        through = address == self.end
        self.block, self.end = address, address + size
        cost = self.cost.get((address, size))
        if cost is None:
            cost = self.cost[address, size] = m68kcycles.block(self._bus_word, address, size)
        self.spent += cost
        if address == WAIT_ON or address == WAIT_OFF:
            # Ждать незачем: сразу к краю, которого ждёт цикл.
            at = self.spent % FRAME
            if address == WAIT_ON and at >= VBLANK:
                self.spent += FRAME - at
            elif address == WAIT_OFF and at < VBLANK:
                self.spent += VBLANK - at
        if self.spent > 100 * FRAME:
            self.fault = "сто кадров без остановки, $%06X" % address
            uc.emu_stop()
            return
        if self.frame_sp is not None and uc.reg_read(SP) & 0xFFFFFF > self.frame_sp & 0xFFFFFF:
            # Обработчик бросил прерванный код: выход из экрана этапа — прыжок
            # из RAM (`$FFED86`) на сохранённый стек. Дальше это главный поток.
            self.frame_sp = None
            self.left = True
        # Останавливаться и читать SR можно не везде: у ядра флаги посчитаны
        # лениво, и там, где оно рвёт блок у конца страницы 4 КБ, они ещё не
        # выгружены. Остановка на `$000FFC` сбивала распаковщик `$000F72`.
        # Пришли прыжком — выгружены.
        torn = through and not 0x20 <= address & 0xFFF < 0xFE0
        if self.frame_sp is not None or torn:
            return
        if self.left:
            uc.emu_stop()
        elif address == self.stop_at:
            self.reached = True
            uc.emu_stop()
        elif self.spent >= FRAME or self.vint and (uc.reg_read(SR) >> 8 & 7) < 6:
            uc.emu_stop()

    def _run(self, begin):
        try:
            self.uc.emu_start(begin, 0xFFFFFFFF, 0, 0)
        except UcError as e:
            raise RuntimeError(self.fault or "%s в $%06X" % (e, self.uc.reg_read(PC)))
        if self.fault:
            raise RuntimeError(self.fault)

    def advance(self, stop_at=None):
        """До конца текущего кадра или до блока stop_at (тогда -> True)."""
        if self.spent >= FRAME:
            self.spent -= FRAME
            self.vdp.busy = max(0.0, self.vdp.busy - FRAME)
            self.frames += 1
            self._z80_frame()
            self.vint = bool(self.vdp.reg[1] & 0x20)
        self.stop_at, self.reached = stop_at, False
        while self.spent < FRAME:
            if self.vint and (self.uc.reg_read(SR) >> 8 & 7) < 6:
                self.vint = False
                self._interrupt()
                continue
            self._run(self.pc)
            self.pc = self.uc.reg_read(PC)
            if self.reached:
                self.stop_at = None
                return True
        self.stop_at = None
        return False

    def _interrupt(self):
        uc = self.uc
        sp = (uc.reg_read(SP) - 4) & 0xFFFFFFFF
        uc.mem_write(sp, struct.pack(">I", self.pc))
        uc.reg_write(SP, sp)
        self.frame_sp = (sp - 2) & 0xFFFFFFFF
        self.left = False
        self.spent += 44
        self._run(self.stub_irq)
        if self.left:
            self.left = False
            self.pc = uc.reg_read(PC)
        elif self.frame_sp is not None:
            raise RuntimeError("обработчик кадра не вернулся, $%06X" % uc.reg_read(PC))

    def _z80_frame(self):
        z = self.z80
        command, z[0x1C0A] = z[0x1C0A], 0
        stop = command == 0xE1
        if z[0x1C0D] and z[0x1C0F]:                     # затухание: `$1C0D` ступеней по `$1C0E` кадров
            z[0x1C0F] -= 1
            if not z[0x1C0F]:
                z[0x1C0F] = z[0x1C0E]
                z[0x1C0D] -= 1
                stop |= not z[0x1C0D]
        if stop:
            z[0x1C09:0x1FA0] = bytes(0x1FA0 - 0x1C09)
        z[0x1C09] = 0x80

    # --- снимок и вызов ---

    def save(self):
        v = self.vdp
        return (self.uc.context_save(), self.ram.raw, bytes(self.z80), self.th, self.pad, self.spent, self.vint,
                self.frames, self.pc, list(v.reg), bytes(v.vram), list(v.cram), list(v.vsram), v.code, v.addr,
                v.pending, v.fill, v.busy)

    def load(self, s):
        v = self.vdp
        self.uc.context_restore(s[0])
        self.write(0xFF0000, s[1][:0x10000])
        self.z80[:] = s[2]
        self.th, self.pad, self.spent, self.vint, self.frames, self.pc = s[3:9]
        v.reg, v.vram, v.cram, v.vsram = list(s[9]), bytearray(s[10]), list(s[11]), list(s[12])
        v.code, v.addr, v.pending, v.fill, v.busy = s[13:]
        self.frame_sp = self.fault = None
        self.log, self.mail = [], []

    def to(self, address, limit=600):
        """Исполнять до блока address."""
        for _ in range(limit):
            if self.advance(address):
                return
        raise RuntimeError("за %d кадров не дошли до $%06X (стоим на $%06X)" % (limit, address, self.pc))

    def call(self, address, limit=3000, each=None, **regs):
        """Позвать процедуру ROM с этого места и вернуться в него же; -> сколько кадров она шла."""
        uc = self.uc
        kept = [uc.reg_read(r) for r in DATA + ADDR]
        back = self.pc
        for name, value in regs.items():
            uc.reg_write((DATA if name[0] == "d" else ADDR)[int(name[1])], value)
        sp = (kept[15] - 4) & 0xFFFFFFFF
        uc.mem_write(sp, struct.pack(">I", self.RETURN))
        uc.reg_write(SP, sp)
        self.pc = address
        start = self.frames
        while not self.advance(self.RETURN):
            if each:
                each(self, self.frames - start)
            if self.frames - start > limit:
                raise RuntimeError("$%06X не вернулась за %d кадров, $%06X" % (address, limit, self.pc))
        for r, value in zip(DATA + ADDR, kept):
            uc.reg_write(r, value)
        self.pc = back
        return self.frames - start

    def picture(self):
        from PIL import Image
        rows = self.vdp.picture()
        im = Image.new("RGB", (320, 224))
        im.putdata([p for row in rows for p in row] if len(rows) == 224 else rows)
        return im


# ─────────────────────────────── сценарии ────────────────────────────────

def boot(m):
    """От включения до сотого тика первого этапа: Start раз в 5 секунд."""
    while m.long(GAME_TICK) < 100:
        m.pad = pad_byte("S") if m.frames % 300 < 6 and m.frames >= 300 else 0
        m.advance()
        if m.frames > 6000:
            raise RuntimeError("до партии не дошли")
    m.pad = 0
    m.to(GAME_FRAME)
    m.start = [(f, pc, what, arg) for f, pc, what, arg in m.log if what != "request"]


def rich(m):
    for player in (PLAYER1, PLAYER2):
        m.write(player + 2, struct.pack(">H", 9000))


def ground(m, player, tile):
    """Застелить окно 8x8 вокруг прицела игрока типом местности: погоды судят по младшему байту клетки."""
    if tile is None:
        return
    x, y = m.read(player, 2)
    for row in range(max(0, y - 1), min(40, y + 7)):
        for column in range(max(0, x - 1), min(40, x + 7)):
            m.write(TERRAIN_MAP + (row * 40 + column) * 2 + 1, bytes([tile]))


def cast(address, again=False, tile=None, **regs):
    """Колбэк погоды игрока; again — второй каст по той же клетке сразу за первым."""
    def run(m, each):
        rich(m)
        ground(m, PLAYER1, tile)
        m.write(DELAY_TIMER, struct.pack(">H", 0x7F))
        if again:
            m.call(address, a5=GAME_STATE, **regs)
            m.log, m.mail = [], []
            ground(m, PLAYER1, tile)
        start = m.frames
        return start, m.call(address, a5=GAME_STATE, each=each, **regs)
    return run


def opponent(address, near=False, tile=None, target=None):
    """Эффект ИИ: `AiPickLine`, строка реплики на стек, сам эффект — как `$02A22C`."""
    def run(m, each):
        rich(m)
        if near:
            m.write(PLAYER2, m.read(PLAYER1, 2))
        ground(m, PLAYER2, tile)
        x, y = m.read(PLAYER1, 2)
        d0 = (x + 2) << 16 | (y + 2) if target == "near" else 0x00010001
        code = bytes.fromhex("4EB9") + struct.pack(">I", AI_PICK_LINE) + bytes.fromhex("4856" "4EB9") \
            + struct.pack(">I", address) + bytes.fromhex("588F" "4E75")
        m.uc.mem_write(m.SCRATCH + 0x200, code)
        m.uc.ctl_flush_tb()             # прежний код заглушки уже переведён
        start = m.frames
        return start, m.call(m.SCRATCH + 0x200, each=each, d0=d0)
    return run


def plain(*addresses):
    def run(m, each):
        start = m.frames
        for address in addresses:
            m.call(address, each=lambda machine, f: each(machine, m.frames - start))
        return start, m.frames - start
    return run


def outcome(value):
    def prepare(m):
        m.write(OUTCOME, bytes([value]))
    return prepare


START10 = {f: "S" for f in range(10, 16)}
START70 = {f: "S" for f in range(70, 76)}
FLOOD, SAND, VENT, RIFT = 0x53, 0x0F, 0x54, 0x10      # типы 19, 15, 20 (жерло) и 16


def frames(count, prepare=None, pad=None):
    """Партия идёт сама count кадров; pad — {кадр: кнопки}."""
    def run(m, each):
        if prepare:
            prepare(m)
        start = m.frames
        while m.frames - start < count:
            m.pad = pad_byte((pad or {}).get(m.frames - start, ""))
            m.advance()
            each(m, m.frames - start)
        m.pad = 0
        return start, count
    return run


SCENARIOS = {
    "heavy-rain": ("ｵｵｱﾒ — игрок", cast(0x009064)),
    "heavy-rain-again": ("ｵｵｱﾒ — игрок, повтор", cast(0x009064, True)),
    "heavy-rain-flood": ("ｵｵｱﾒ — игрок, экран залит", cast(0x009064, tile=FLOOD)),
    "storm": ("ﾎﾞｳﾌｳ — игрок", cast(0x009118)),
    "storm-again": ("ﾎﾞｳﾌｳ — игрок, повтор", cast(0x009118, True)),
    "storm-flood": ("ﾎﾞｳﾌｳ — игрок, по типу 19 (EventAnim3)", cast(0x009118, tile=FLOOD)),
    "storm-sand": ("ﾎﾞｳﾌｳ — игрок, по песку", cast(0x009118, tile=SAND)),
    "storm-again-flood": ("ﾎﾞｳﾌｳ — игрок, повтор по типу 19", cast(0x009118, True, FLOOD)),
    "drought": ("ﾋﾃﾞﾘ — игрок", cast(0x009236)),
    "drought-again": ("ﾋﾃﾞﾘ — игрок, повтор", cast(0x009236, True)),
    "quake": ("ｼﾞｼﾝ — игрок", cast(0x0092FE)),
    "quake-again": ("ｼﾞｼﾝ — игрок, повтор", cast(0x0092FE, True)),
    "quake-54": ("ｼﾞｼﾝ — игрок, плитка $54 (EventAnim5)", cast(0x0092FE, tile=VENT)),
    "quake-10": ("ｼﾞｼﾝ — игрок, плитка $10 (EventAnim6)", cast(0x0092FE, tile=RIFT)),
    "quake-again-54": ("ｼﾞｼﾝ — игрок, повтор, плитка $54", cast(0x0092FE, True, VENT)),
    "quake-again-10": ("ｼﾞｼﾝ — игрок, повтор, плитка $10", cast(0x0092FE, True, RIFT)),
    "lightning": ("ｶﾐﾅﾘ — игрок", cast(0x009446)),
    "meteor": ("ｲﾝｾｷ — игрок", cast(0x0094CA)),
    "heavy-rain-ai": ("ｵｵｱﾒ — ИИ, EffectHeavyRain", opponent(0x009DAC)),
    "heavy-rain-ai-near": ("ｵｵｱﾒ — ИИ, EffectHeavyRain, окна сходятся", opponent(0x009DAC, True)),
    "heavy-rain-ai-show": ("ｵｵｱﾒ — ИИ, ShowHeavyRainAtTarget", opponent(0x009E36)),
    "heavy-rain-ai-flood": ("ｵｵｱﾒ — ИИ, EffectHeavyRain, экран залит", opponent(0x009DAC, True, FLOOD)),
    "heavy-rain-ai-show-flood": ("ｵｵｱﾒ — ИИ, ShowHeavyRainAtTarget, экран залит", opponent(0x009E36, True, FLOOD)),
    "storm-ai": ("ﾎﾞｳﾌｳ — ИИ, EffectStorm", opponent(0x009AEA)),
    "storm-ai-flood": ("ﾎﾞｳﾌｳ — ИИ, EffectStorm по типу 19", opponent(0x009AEA, tile=FLOOD)),
    "storm-ai-sand": ("ﾎﾞｳﾌｳ — ИИ, EffectStorm по песку", opponent(0x009AEA, tile=SAND)),
    "drought-ai": ("ﾋﾃﾞﾘ — ИИ, EffectDrought", opponent(0x009C48)),
    "drought-ai-near": ("ﾋﾃﾞﾘ — ИИ, EffectDrought, окна сходятся", opponent(0x009C48, True)),
    "drought-ai-show": ("ﾋﾃﾞﾘ — ИИ, ShowDroughtAtTarget", opponent(0x009CA6)),
    "quake-ai": ("ｼﾞｼﾝ — ИИ, EffectQuake", opponent(0x009D00)),
    "quake-ai-54": ("ｼﾞｼﾝ — ИИ, EffectQuake, плитка $54", opponent(0x009D00, tile=VENT)),
    "quake-ai-10": ("ｼﾞｼﾝ — ИИ, EffectQuake, плитка $10", opponent(0x009D00, tile=RIFT)),
    "quake-ai-show": ("ｼﾞｼﾝ — ИИ, ShowQuakeAtTarget", opponent(0x009D6C)),
    "lightning-ai": ("ｶﾐﾅﾘ — ИИ, цель вне окна", opponent(0x009EC0)),
    "lightning-ai-near": ("ｶﾐﾅﾘ — ИИ, цель в окне", opponent(0x009EC0, True, target="near")),
    "meteor-ai": ("ｲﾝｾｷ — ИИ, EffectMeteor", opponent(0x009C06)),
    "scene-spread": ("RunEventAnimation60 — разлив", plain(0x00D8F4)),
    "scene-ripple": ("PlayWaveTransition — рябь и палитра 7", plain(0x00D946)),
    "scene-fade": ("FadePaletteSlow — палитра 7", plain(0x00D572)),
    "scene-darken": ("DarkenPalette — земля темнее на ступень", plain(0x00E198)),
    "scene-rain": ("WipePlayfieldRows — дождь сценария", plain(0x00E1EE)),
    "scene-shudder": ("StartScreenShudder и StopScreenShudder", plain(0x00E036, 0x00E0CC)),
    "scene-shake": ("ShakeScreen", plain(0x00E10C)),
    "scene-blizzard": ("RunAnimatedBackdrop — пурга во весь экран", plain(0x00D5B4)),
    "scene-meteor": ("EventAnimBig через $00DC1C — падает огромный метеорит", plain(0x00DC1C)),
    "scene-snow": ("ShowSpreadEventIcon — снегопад во весь экран", plain(0x00D4A2)),
    "scene-poison": ("ShowPoisonEventIcon — яд во весь экран", plain(0x00D6F6)),
    "scene-sky": ("FadePaletteRow3 — палитра 2", plain(0x00DE46)),
    "scene-eruption": ("извержение, $00DAF6", plain(0x00DAF6)),
    "pause": ("пауза: Start на 10-м кадре и ещё раз на 70-м", frames(120, pad={**START10, **START70})),
    "win": ("победа: MissionOutcomeOverride = 1", frames(2200, outcome(0x01))),
    "loss": ("поражение: MissionOutcomeOverride = -1", frames(2200, outcome(0xFF))),
}


def execute(m, snapshot, name, each=None):
    m.load(snapshot)
    start, length = SCENARIOS[name][1](m, each or (lambda *a: None))
    log = [(f - start, pc, what, arg) for f, pc, what, arg in m.log if what != "request"]
    mail = [(f - start, a, v) for f, a, v in m.mail]
    return length, log, mail



def folded(log):
    """Строки таблицы: три и больше одинаковых операций через равный шаг — одна строка."""
    rows, i = [], 0
    while i < len(log):
        f, pc, what, arg = log[i]
        run = [f]
        j = i + 1
        while j < len(log) and log[j][1:] == log[i][1:] and (len(run) < 2 or log[j][0] - run[-1] == run[-1] - run[-2]):
            run.append(log[j][0])
            j += 1
        if len(run) < 3:
            run, j = run[:1], i + 1
            rows.append(("%d" % f, what, arg, pc))
        else:
            rows.append(("%d…%d через %d" % (run[0], run[-1], run[1] - run[0]), what, arg, pc))
        i = j
    return rows


def table(log):
    out = ["| кадр | операция | адрес |", "|---|---|---|"]
    for f, what, arg, pc in folded(log):
        out.append("| %s | `%s`%s | `$%06X` |" % (f, what, "" if arg is None else " `$%02X`" % arg, pc))
    return out + [""]


HEAD = """# Звук и сцены по кадрам: трасса

Снято `tools/dynatrace.py` (dyna #235): ROM исполняется на ядре 68000 со счётом
тактов, и каждая операция звука записана с кадром. Файл целиком пишет
`python tools/dynatrace.py --doc`, `--check` прогоняет всё заново и сверяет.
Статический вывод тех же последовательностей — «Погода по кадрам» в
[game-sound-events.md](game-sound-events.md): там видно, от чего зависит ветка,
здесь — сколько она длится на самом деле.

Общее начало — сотый тик первого этапа ﾚﾝｼｭｳ: гнездо игрока в окне, музыка
`$14`. Кадр 0 — вход в процедуру; «через N» — одинаковые операции с равным
шагом.

## Что трасса поправила

- **Кадры анимаций длиннее.** Статика считала шаг сцены ценой одного ожидания.
  В ROM шаг — `FrameWait` до прерывания, затем `VDPWaitVBlank`, то есть два
  кадра, и к ним работа: перерисовка окна 6×6 в VRAM во время показа,
  распаковка кадра, `RebaseNameWords`. У бури (`loc_050A68`) это 2,45 кадра
  работы, и шаг длится **четыре** кадра, а первые восемь шагов, без порыва, —
  по три. Буря идёт 413 кадров вместо 214, ливень (`EffectSweepWindow`) 348
  вместо 244, сцена потопа (`SceneRunWithTrapFF28`) 655 вместо 535.
- **`loc_009514` — 62 кадра, а не 28.** Выезд панели — 24 кадра, остальное —
  `BuildVisibleUnitList`, `UiCopyPlan` и заново построенный HUD. Музыка после
  погоды возвращается на столько же позже.
- **`SlideSpritesOut` — около 30 кадров, а не 25.**
- **`r` здесь 66** (гнездо на экране), `w` после `$FF37` — 2.
- **У метеоритов звучит половина.** `$9E` и `$9F` ставятся только при `$14(a1)`
  = 8, а это бит `Random` (`$0528A0`): быстрые метеориты молчат.
- **Подтвердилось до кадра:** тряски `$00AB44` (77), `$00AB88` (76) и `$00AB94`
  (92), гром молнии через 43 кадра, заставка ИИ `P` = 166 с `$B1` через 50 и
  `$A0` на 148, предупреждение `A` = 205 с `$B1` через 51.

Кадры сцен, где работы больше кадра, зависят от числа юнитов и от местности в
окне: ±1 кадр на шаг — обычное дело и на приставке.
"""


def document(m, results):
    out = [HEAD, "## От включения до партии", "",
           "Нажатия Start — на кадрах 300, 600, …; последние строки — старт миссии (`$003B04`, `$003B16`).", ""]
    out += table(m.start)
    for group, names in GROUPS:
        out += ["## " + group, ""]
        for name in names:
            length, log, _ = results[name]
            out += ["### " + SCENARIOS[name][0], "", "`%s`, %d кадров." % (name, length), ""]
            out += table(log) if log else ["Звука нет.", ""]
    return "\n".join(out).rstrip() + "\n"


GROUPS = [
    ("Погода игрока", [n for n in SCENARIOS if "-ai" not in n and not n.startswith("scene-")
                       and n not in ("pause", "win", "loss")]),
    ("Погода ИИ", [n for n in SCENARIOS if "-ai" in n]),
    ("Сцены этапов", [n for n in SCENARIOS if n.startswith("scene-")]),
    ("Пауза и исход", ["pause", "win", "loss"]),
]
DOCUMENT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "docs", "game-sound-trace.md")


def show(name, result, mail):
    length, log, box = result
    print("%s — %s: %d кадров" % (name, SCENARIOS[name][0], length))
    for f, pc, what, arg in log:
        print("  %5d  $%06X  %s%s" % (f, pc, what, "" if arg is None else " $%02X" % arg))
    if mail:
        for f, a, v in box:
            print("  %5d  $%04X := $%02X" % (f, a, v))


def main():
    args = sys.argv[1:]
    if "--list" in args:
        for name, (title, _) in SCENARIOS.items():
            print("%-24s %s" % (name, title))
        return
    shots = args[args.index("--shots") + 1] if "--shots" in args else None
    names = [a for a in args if a in SCENARIOS] or list(SCENARIOS)
    whole = "--doc" in args or "--check" in args
    m = Machine()
    boot(m)
    snapshot = m.save()
    results = {}
    for name in list(SCENARIOS) if whole else names:
        each = None
        if shots:
            def each(m, f, name=name):
                if f % 10 == 0:
                    m.picture().save(os.path.join(shots, "%s_%04d.png" % (name, f)))
        results[name] = execute(m, snapshot, name, each)
        if not whole:
            show(name, results[name], "--mail" in args)
    if not whole:
        return
    text = document(m, results)
    if "--doc" in args:
        with open(DOCUMENT, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        print("%d сценариев -> docs/game-sound-trace.md" % len(results))
        return
    with open(DOCUMENT, encoding="utf-8", newline="") as f:
        same = f.read().replace("\r\n", "\n") == text
    print("сценариев %d: %s" % (len(results), "с документом совпали" if same else "РАСХОЖДЕНИЕ с документом"))
    sys.exit(0 if same else 1)


if __name__ == "__main__":
    main()
