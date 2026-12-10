#!/usr/bin/env python3
"""Такты 68000 по таблицам Motorola (M68000UM, раздел 8) — для `dynatrace.py`.

`instruction(read_word, pc)` -> (длина в байтах, такты). Ядро unicorn тактов не
считает, а число кадров, за которое игра распакует картинку или соберёт карту,
зависит только от них.

Приближения: ветвление считается взятым; `mulu`/`muls`, `divu`/`divs` и сдвиг
на регистр берутся средними; ожидание шины и регенерация ОЗУ не учтены.
Портам VDP счёт ведёт `dynatrace.py`.
"""

# Выборка операнда: (байт/слово, длинное, слов расширения для .w, для .l).
EA = {0: (0, 0, 0, 0), 1: (0, 0, 0, 0), 2: (4, 8, 0, 0), 3: (4, 8, 0, 0), 4: (6, 10, 0, 0), 5: (8, 12, 1, 1),
      6: (10, 14, 1, 1)}
EA7 = {0: (8, 12, 1, 1), 1: (12, 16, 2, 2), 2: (8, 12, 1, 1), 3: (10, 14, 1, 1), 4: (4, 8, 1, 2)}


def ea(mode, reg, long_):
    """-> (такты выборки, слов расширения)."""
    e = EA7.get(reg) if mode == 7 else EA[mode]
    if e is None:
        return 0, 0
    return (e[1], e[3]) if long_ else (e[0], e[2])


def control(mode, reg, table):
    """Такты `lea`, `pea`, `jmp`, `jsr` по адресации: (An), d16, индекс, abs.w, abs.l."""
    k = {2: 0, 5: 1, 6: 2}.get(mode) if mode != 7 else {0: 3, 1: 4, 2: 1, 3: 2}.get(reg)
    words = {2: 0, 5: 1, 6: 1}.get(mode, 0) if mode != 7 else {0: 1, 1: 2, 2: 1, 3: 1}.get(reg, 0)
    return (table[k] if k is not None else 4), words


LEA = (4, 8, 12, 8, 12)
PEA = (12, 16, 20, 16, 20)
JMP = (8, 10, 14, 10, 12)
JSR = (16, 18, 22, 18, 20)


def instruction(read, pc):
    op = read(pc)
    top = op >> 12
    mode, reg = op >> 3 & 7, op & 7
    size = op >> 6 & 3
    long_ = size == 2
    if top in (1, 2, 3):                                # move, movea
        long_ = top == 2
        src, w1 = ea(mode, reg, long_)
        dm, dr = op >> 6 & 7, op >> 9 & 7
        dst, w2 = ea(dm, dr, long_)
        if dm == 4:
            dst -= 2                                    # запись в -(An) на два такта короче чтения
        return 2 + 2 * (w1 + w2), 4 + src + dst
    if top == 7:
        return 2, 4                                     # moveq
    if top == 6:
        wide = op & 0xFF == 0
        return (4 if wide else 2), (18 if op >> 8 & 15 == 1 else 10)
    if top == 5:
        if size == 3:
            if mode == 1:
                return 4, 10                            # dbcc
            t, w = ea(mode, reg, False)
            return 2 + 2 * w, (4 if mode == 0 else 8 + t)
        t, w = ea(mode, reg, long_)
        if mode < 2:
            return 2, (8 if long_ or mode == 1 else 4)
        return 2 + 2 * w, (12 if long_ else 8) + t
    if top == 14:                                       # сдвиги
        if size == 3:
            t, w = ea(mode, reg, False)
            return 2 + 2 * w, 8 + t
        n = 8 if op & 0x20 else (op >> 9 & 7 or 8)
        return 2, (8 if long_ else 6) + 2 * n
    if top == 0:
        if op & 0x100 or op >> 9 & 7 == 4:              # биты, movep
            static = not op & 0x100
            if mode == 1:
                return 4, 24 if op & 0x40 else 16
            t, w = ea(mode, reg, False)
            base = (6, 8, 10, 8)[size] if mode == 0 else (4 if size == 0 else 8) + t
            return 2 + 2 * w + 2 * static, base + 4 * static
        imm = 2 if long_ else 1
        if mode == 7 and reg == 4:
            return 4, 20                                # ori/andi/eori в SR и CCR
        t, w = ea(mode, reg, long_)
        compare = op >> 9 & 7 == 6
        if mode == 0:
            c = (14 if compare else 16) if long_ else 8
        elif compare:
            c = (12 if long_ else 8) + t
        else:
            c = (20 if long_ else 12) + t
        return 2 + 2 * imm + 2 * w, c
    if top == 4:
        return miscellaneous(op, mode, reg, size, long_, read, pc)
    if top in (10, 15):
        return 2, 34                                    # line-A, line-F
    # 8, 9, B, C, D: арифметика и логика
    kind = op >> 6 & 7
    if kind in (3, 7):
        if top in (8, 12):                              # divu, divs, mulu, muls
            t, w = ea(mode, reg, False)
            return 2 + 2 * w, {(8, 3): 130, (8, 7): 150}.get((top, kind), 54) + t
        long_ = kind == 7                               # adda, suba, cmpa
        t, w = ea(mode, reg, long_)
        c = 6 if long_ or top == 11 else 8
        if long_ and top != 11 and (mode < 2 or mode == 7 and reg == 4):
            c = 8
        return 2 + 2 * w, c + t
    if kind < 3:                                        # <ea>,Dn
        t, w = ea(mode, reg, long_)
        c = 6 if long_ else 4
        if long_ and top != 11 and (mode < 2 or mode == 7 and reg == 4):
            c = 8
        return 2 + 2 * w, c + t
    if top == 12 and kind in (5, 6) and mode < 2:
        return 2, 6                                     # exg
    if mode < 2 and top != 11:                          # addx, subx, abcd, sbcd
        return 2, ((8 if long_ else 4) if mode == 0 else (30 if long_ else 18))
    if top == 11 and mode == 1:
        return 2, (20 if long_ else 12)                 # cmpm
    t, w = ea(mode, reg, long_)
    if mode == 0:
        return 2, 8 if long_ else 4                     # eor Dn,Dn
    return 2 + 2 * w, (12 if long_ else 8) + t


def miscellaneous(op, mode, reg, size, long_, read, pc):
    if op & 0x1C0 == 0x1C0:
        c, w = control(mode, reg, LEA)
        return 2 + 2 * w, c
    if op & 0x1C0 == 0x180:
        t, w = ea(mode, reg, False)
        return 2 + 2 * w, 10 + t                        # chk
    if op in (0x4E70, 0x4E71, 0x4E72, 0x4E73, 0x4E75, 0x4E76, 0x4E77):
        return (4 if op == 0x4E72 else 2), {0x4E70: 132, 0x4E73: 20, 0x4E75: 16, 0x4E77: 20}.get(op, 4)
    if op & 0xFFF0 == 0x4E40:
        return 2, 34                                    # trap
    if op & 0xFFF8 == 0x4E50:
        return 4, 16                                    # link
    if op & 0xFFF8 == 0x4E58:
        return 2, 12                                    # unlk
    if op & 0xFFF0 == 0x4E60:
        return 2, 4                                     # move usp
    if op & 0xFFC0 == 0x4E80:
        c, w = control(mode, reg, JSR)
        return 2 + 2 * w, c
    if op & 0xFFC0 == 0x4EC0:
        c, w = control(mode, reg, JMP)
        return 2 + 2 * w, c
    if op & 0xFB80 == 0x4880 and mode >= 2:             # movem
        n = bin(read(pc + 2)).count("1")
        per = 8 if op & 0x40 else 4
        load = op & 0x400
        if mode in (2, 3, 4):
            c, w = 8, 0
        else:
            c, w = control(mode, reg, (8, 12, 14, 12, 16))
        return 4 + 2 * w, c + per * n + (4 if load else 0)
    if op & 0xFFF8 in (0x4880, 0x48C0, 0x4840):
        return 2, 4                                     # ext, swap
    if op & 0xFFC0 == 0x4840:
        c, w = control(mode, reg, PEA)
        return 2 + 2 * w, c
    if op & 0xFFC0 == 0x4800:
        t, w = ea(mode, reg, False)
        return 2 + 2 * w, 6 if mode == 0 else 8 + t     # nbcd
    if op & 0xFFC0 == 0x40C0:
        t, w = ea(mode, reg, False)
        return 2 + 2 * w, 6 if mode == 0 else 8 + t     # move sr,<ea>
    if op & 0xFFC0 in (0x44C0, 0x46C0):
        t, w = ea(mode, reg, False)
        return 2 + 2 * w, 12 + t                        # move <ea>,ccr / sr
    if op & 0xFFC0 == 0x4AC0:
        t, w = ea(mode, reg, False)
        return 2 + 2 * w, 4 if mode == 0 else 14 + t    # tas
    t, w = ea(mode, reg, long_)
    if op & 0xFF00 == 0x4A00:
        return 2 + 2 * w, 4 + t                         # tst
    if mode == 0:
        return 2, 6 if long_ else 4                     # negx, clr, neg, not
    return 2 + 2 * w, (12 if long_ else 8) + t


def block(read, address, size):
    """Такты блока кода [address, address + size)."""
    total, pc = 0, address
    while pc < address + size:
        length, cycles = instruction(read, pc)
        total += cycles
        pc += length
    return total
