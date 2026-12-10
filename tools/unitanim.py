#!/usr/bin/env python3
u"""Анимации юнитов поодиночке: своя полоса кадров на каждую анимацию.

    python tools/unitanim.py            # все различные наборы
    python tools/unitanim.py 5          # только тип 5
    python tools/unitanim.py 5 --split  # и отдельным файлом на анимацию

`unitgfx.py` сваливает все кадры типа в один лист и убирает повторы —
этого хватает, чтобы опознать вид, но не чтобы им анимировать. Здесь
каждая анимация выводится **отдельной полосой** в порядке показа, с
длительностями и точкой возврата, а рядом кладётся `units.json` для
переноса в чужой движок.

## Что такое одна анимация

Набор анимаций юнита — 232 байта, то есть **29 записей по 8 байт**, и
номера в них идут с 4: `$04`…`$20`. Каждая запись — четыре слова, по
слову на сторону, и слово это смещение на скрипт от начала набора.
Анимации `$00`…`$03` общие для всех типов и лежат в отдельной таблице
(`CommonFrameTable`). Итого 33 анимации на тип.

Сторон в записи четыре, а не восемь: скрипт индексируется **чётным**
направлением, а восточные стороны получаются отражением — бит 11 слова
кадра. Поэтому у половины анимаций все четыре стороны различны, а у
другой половины (яйцо, смерть, общие) — одна на все.

## Скрипт

`RunAnimScript` `$014F80` читает записи **по три байта**: слово кадра и
байт длительности. Значения от `$F0` — команды (`AnimScriptCommands`
`$014FB8`):

| код | байт | что |
|---|---:|---|
| `$FF` | 3 | цикл: назад на **первый** операнд, второй — сколько раз |
| `$FE` | 2 | переход на знаковое смещение |
| `$FD` | 2 | пропустить байт |
| `$FC` | — | выровнять на чётный адрес и перейти по длинному слову |
| `$FB` | 7 | кадр СРАЗУ ДЛЯ ДВУХ СЛОЁВ: `+1` в `+$17`, `+2..+3` первый слой, `+4..+5` второй, `+6` длительность |
| `$FA` | 2 | операнд в `+$1E` |
| `$F9` | 2 | операнд в `+$1F` |
| `$F8` | 1 | пусто |

Таблица `AnimScriptCommands` читается **задом наперёд**: индекс считается
как `-(байт) - 1`, поэтому нулевая запись обслуживает `$FF`, а последняя
`$F8`. Записей ровно восемь; байты `$F0`…`$F7` ушли бы за таблицу, и в
здоровых скриптах их нет — встреченный `$F0`…`$F7` здесь означает, что
ячейка набора пустая (см. ниже).

У слова кадра младший байт — номер кадра, **бит 8** переключает на общий
банк вместо своего, **бит 11** отражает по горизонтали.

## Где анимация кончается

Скрипт **не умеет останавливаться**: `RunAnimScript` крутит записи, пока
не кончится бюджет тактов, и следующий вызов продолжает с того же места.
Значит одноразовая анимация может кончиться только двумя способами —
уйти в вечный цикл (переход назад) или **перетечь в другую анимацию**,
то есть дойти до её входного адреса.

Второе встречается у **1314 лент из 11769**, каждой девятой. Раньше обход
этого не замечал и утаскивал в ленту кадры продолжения — именно так
смерть ｽﾃｺﾞ обрастала лишними кадрами. Теперь обход останавливается на
чужом входе, а куда он вёл, записано в `next` росписи.

## Пустые ячейки набора

В наборе 29 ячеек, но не у каждого типа заполнены все. Пустая ячейка
опознаётся двумя признаками, и оба означают, что слово смещения ведёт не
на скрипт:

1. обход натыкается на байт `$F0`…`$F7`, которому в таблице команд не
   соответствует ничего — 243 сочетания (тип, анимация, сторона) из 12012;
2. лента ссылается на **номер кадра за границей банка типа** — ещё
   несколько сотен. Банк у простых типов крошечный: у гнёзд девять
   записей, у пустого яйца три, а ячейки `$17`…`$20` у них заполнены
   мусором.

Затронуты только типы 1…4 (гнёзда), 62…66 и 68 — декорации и части
ﾒｶﾞｻﾞｳﾙｽ. **У шести видов игрока (типы 5…10) промахов нет ни одного.**

## Чего здесь нет

- **Счётчик цикла `$FF`** не отслеживается. Он и в игре живёт недолго:
  ячейка счётчика `-$2(a6)` обнуляется в начале КАЖДОГО вызова
  `RunAnimScript`, так что на практике `$FF` работает как вечный цикл.
  Здесь обратный переход просто считается точкой возврата.
- **Второй слой команды `$FB`** прочитан, но не рисуется: в ленту идёт
  только первый.
"""
import collections
import io
import json
import os
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

import gfx                                                   # noqa: E402
import unitgfx                                               # noqa: E402
from paths import OUT as out_path                            # noqa: E402

rom = gfx.rom
L = gfx.L
W = unitgfx.W

N_TYPES = unitgfx.N_TYPES          # 91
COMMON_ANIMS = range(0, 4)
OWN_ANIMS = range(4, 33)           # 29 записей набора
FACINGS = (0, 2, 4, 6)
SIDE = 4                           # кадр — 4x4 тайла
FRAME = SIDE * 8                   # 32 точки
# Предохранитель на длинный скрипт. При 64 обрывались 239 полос из 7122,
# при 256 — двадцать шесть; такие помечаются в росписи как truncated.
MAX_STEPS = 256


def sb(v):
    return v - 256 if v > 127 else v


def entry_map(t):
    u"""{адрес входа: (анимация, сторона)} по всему набору типа."""
    out = {}
    for an in list(COMMON_ANIMS) + list(OWN_ANIMS):
        for f in FACINGS:
            try:
                out.setdefault(unitgfx.script_addr(t, an, f), (an, f))
            except Exception:
                pass
    return out


def sounds(a, entries=None):
    u"""Звуки скрипта: [(перед каким шагом, номер или None)].

    Опкод `$FD` `$014524` кладёт в защёлку `PendingSfxId` байт скрипта, `$F8`
    `$014584` — звук удара `data_115b[+$29]`, здесь это None. Номер шага —
    того кадра, перед которым опкод исполняется при первом проходе; равный
    числу кадров — на переходе с последнего кадра в петлю. Опкод, который
    лежит уже за точкой возврата, звучит и на каждом обороте, поэтому он
    повторяется с номером конца.
    """
    out, seen, start, n = [], {}, a, 0
    while n < MAX_STEPS and 0 < a < len(rom) - 8:
        if entries and a != start and a in entries:
            break
        if a in seen:
            # что из уже пройденного исполнится снова, прежде чем дойти до кадра
            out += [(n, s) for at, i, s in seen_sounds(seen, out, rom)
                    if i == seen[a] and at >= a]
            break
        seen[a] = n
        b = rom[a]
        if b < 0xF0:
            n, a = n + 1, a + 3
        elif b == 0xFB:
            n, a = n + 1, a + 7
        elif b == 0xFE:
            a += 2 + sb(rom[a + 1])
        elif b == 0xFF:
            a += 3 + sb(rom[a + 1])
        elif b == 0xFC:
            a = L(a + 1 + ((a + 1) & 1))
        elif b == 0xFD:
            out.append((n, rom[a + 1]))
            a += 2
        elif b in (0xFA, 0xF9):
            a += 2
        elif b == 0xF8:
            out.append((n, None))
            a += 1
        else:
            break
    return out


def seen_sounds(seen, out, rom_):
    u"""[(адрес опкода, шаг, звук)] пройденных звуковых опкодов."""
    return [(at, i, rom_[at + 1] if rom_[at] == 0xFD else None)
            for at, i in sorted(seen.items()) if rom_[at] in (0xFD, 0xF8)]


def steps(a, entries=None):
    u"""[(слово, длительность)], точка возврата, годность и продолжение.

    Останавливается на входе ЧУЖОЙ анимации: скрипт сам по себе не
    кончается, и одноразовая анимация перетекает в следующую.
    """
    out, seen, loop, nxt, start = [], {}, None, None, a
    while len(out) < MAX_STEPS:
        if not (0 < a < len(rom) - 8):
            return out, loop, False, nxt
        if entries and a != start and a in entries:
            nxt = entries[a]
            break
        if a in seen:
            loop = seen[a]
            break
        seen[a] = len(out)
        b = rom[a]
        if b < 0xF0:                          # кадр: слово и длительность
            out.append((W(a), rom[a + 2]))
            a += 3
        elif b == 0xFB:                       # кадр двух слоёв
            out.append((W(a + 2), rom[a + 6]))
            a += 7
        elif b == 0xFE:
            a += 2 + sb(rom[a + 1])
        elif b == 0xFF:                       # смещение — ПЕРВЫЙ операнд
            a += 3 + sb(rom[a + 1])
        elif b == 0xFC:
            a = L(a + 1 + ((a + 1) & 1))
        elif b == 0xFD:
            a += 2
        elif b in (0xFA, 0xF9):
            a += 2
        elif b == 0xF8:
            a += 1
        else:                                 # $F0..$F7 — ячейка пустая
            return out, loop, False, nxt
    return out, loop, True, nxt


def frames_fit(t, seq):
    u"""Все ли номера кадров попадают в банк: иначе ячейка не заполнена."""
    own = gfx.table_len(unitgfx.frame_table(t))
    com = gfx.table_len(L(unitgfx.COMMON_FRAMES))
    for w, _d in seq:
        if (w & 0xFF) >= (com if w & 0x100 else own):
            return False
    return True


def frame_pixels(t, word, pal):
    u"""32x32 цветов, None вместо прозрачного; None, если кадра нет."""
    idx = word & 0xFF
    tbl = L(unitgfx.COMMON_FRAMES) if word & 0x100 else unitgfx.frame_table(t)
    n = gfx.table_len(tbl)
    if not n or idx >= n:
        return None
    p = L(tbl + 4 * idx)
    if not (0 < p < 0x200000):
        return None
    try:
        data = gfx.columnwise(bytes(gfx.unpack(rom, p)[2]))
    except Exception:
        return None
    hf = bool(word & 0x800)
    out = [[None] * FRAME for _ in range(FRAME)]
    for ty in range(SIDE):
        for tx in range(SIDE):
            tile = data[(ty * SIDE + tx) * 32:(ty * SIDE + tx + 1) * 32]
            if len(tile) < 32:
                continue
            for y in range(8):
                row = out[ty * 8 + y]
                for x in range(8):
                    b = tile[y * 4 + (x >> 1)]
                    v = (b >> 4) if x % 2 == 0 else (b & 15)
                    if v:
                        px = tx * 8 + x
                        row[FRAME - 1 - px if hf else px] = pal[v]
    return out


def strip(frames, pal, t, path, bg=(24, 24, 28)):
    u"""Полоса кадров одной анимации, слева направо."""
    w = FRAME * len(frames)
    img = [[bg + (0,)] * w for _ in range(FRAME)]
    for i, (word, _dur) in enumerate(frames):
        f = frame_pixels(t, word, pal)
        if f is None:
            continue
        for y in range(FRAME):
            row = img[y]
            src = f[y]
            for x in range(FRAME):
                if src[x] is not None:
                    row[i * FRAME + x] = src[x] + (255,)
    gfx.png(path, w, FRAME, img, alpha=True)


def anim_rows(t):
    u"""[(номер анимации, стороны, кадры, петля)] — по строке на показ.

    Стороны, у которых скрипт совпадает кадр в кадр, склеиваются в одну
    строку: у яйца, смерти и общих анимаций она всегда одна.
    """
    rows = []
    entries = entry_map(t)
    for an in list(COMMON_ANIMS) + list(OWN_ANIMS):
        groups = collections.OrderedDict()
        for f in FACINGS:
            try:
                seq, loop, ok, nxt = steps(unitgfx.script_addr(t, an, f),
                                           entries)
            except Exception:
                continue
            if not ok or not frames_fit(t, seq):
                continue
            key = (tuple(seq), loop, nxt)
            groups.setdefault(key, []).append(f)
        for (seq, loop, nxt), fs in groups.items():
            if seq:
                rows.append((an, fs, list(seq), loop, nxt))
    return rows


SHEET_MAX = 48             # кадров в строке листа; полные ленты — в --split


def sheet(t, rows, pal, path):
    u"""Лист типа: строка — одна анимация одной группы сторон.

    Ширину задаёт самая длинная полоса, поэтому она подрезана: иначе один
    скрипт на 256 кадров растягивал бы лист на восемь тысяч точек. Целиком
    такие ленты лежат в `--split` и в росписи.
    """
    gap = 2
    cols = min(SHEET_MAX, max(len(r[2]) for r in rows))
    w = cols * FRAME + gap * 2
    h = len(rows) * (FRAME + gap) + gap
    img = [[(24, 24, 28, 255)] * w for _ in range(h)]
    for i, (_an, _fs, seq, _loop, _nxt) in enumerate(rows):
        oy = gap + i * (FRAME + gap)
        for k, (word, _dur) in enumerate(seq[:SHEET_MAX]):
            f = frame_pixels(t, word, pal)
            if f is None:
                continue
            ox = gap + k * FRAME
            for y in range(FRAME):
                row = img[oy + y]
                src = f[y]
                for x in range(FRAME):
                    if src[x] is not None:
                        row[ox + x] = src[x] + (255,)
    gfx.png(path, w, h, img, alpha=True)


def describe(word):
    return {"frame": word & 0xFF,
            "common": bool(word & 0x100),
            "hflip": bool(word & 0x800)}


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    split = "--split" in sys.argv[1:]
    only = int(args[0]) if args else None

    # типы с одинаковым набором сводятся к первому: 43 различных из 91
    same, first = {}, {}
    for t in range(1, N_TYPES + 1):
        try:
            s = unitgfx.signature(t)
        except Exception:
            continue
        if s in first:
            same[t] = first[s]
        else:
            first[s] = t

    outdir = out_path("units")
    os.makedirs(outdir, exist_ok=True)
    manifest, drawn, strips, cut = {}, 0, 0, 0

    for t in range(1, N_TYPES + 1):
        if only is not None and t != only:
            continue
        if only is None and t in same:
            manifest[t] = {"same_as": same[t]}
            continue
        try:
            rows = anim_rows(t)
        except Exception:
            continue
        if not rows:
            continue
        row = unitgfx.palette_row(t)
        pal = unitgfx.row_palette(row)
        sheet(t, rows, pal, os.path.join(outdir, "type_%03d.png" % t))
        drawn += 1

        rec = {"bank": "$%06X" % unitgfx.frame_table(t),
               "palette_row": row, "anims": {}}
        for an, fs, seq, loop, nxt in rows:
            entry = {"facings": fs,
                     "loop": loop,
                     "next": ("$%02X" % nxt[0]) if nxt else None,
                     "truncated": len(seq) >= MAX_STEPS,
                     "frames": [dict(describe(w), dur=d) for w, d in seq]}
            if entry["truncated"]:
                cut += 1
            rec["anims"].setdefault("$%02X" % an, []).append(entry)
            if split:
                d = os.path.join(outdir, "type_%03d" % t)
                os.makedirs(d, exist_ok=True)
                strip(seq, pal, t,
                      os.path.join(d, "anim_%02X_f%d.png" % (an, fs[0])))
                strips += 1
        manifest[t] = rec

    path = os.path.join(outdir, "units.json")
    io.open(path, "w", encoding="utf-8", newline="\n").write(
        json.dumps(manifest, ensure_ascii=False, indent=1))

    print("наборов нарисовано: %d (типов всего %d, различных наборов %d)"
          % (drawn, N_TYPES, len(first)))
    if split:
        print("отдельных полос: %d" % strips)
    if cut:
        print("оборвано предохранителем: %d" % cut)
    print("роспись: %s" % os.path.relpath(path, HERE))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
