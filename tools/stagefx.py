#!/usr/bin/env python3
u"""Картинки сцен этапов для ремейка (dyna #238): узор поверх поля и кадры палитры.

Четыре сцены сценария закрывают поле узором 4x4 тайла (32x32 точки),
который меняется по ходу: снегопад `ShowSpreadEventIcon` `$00D4A2`, яд
`ShowPoisonEventIcon` `$00D6F6`, пурга `RunAnimatedBackdrop` `$00D5B4` и
дождь `WipePlayfieldRows` `$00E1EE`. Узор лежит в плоскости A (`$E000`),
тайлы подменяются в VRAM, поэтому кадры проще снять с исполнения, чем
собирать из кода: сцену ведёт `tools/dynatrace.py`, здесь каждый кадр
читается блок имён и тайлы под ним.

    python tools/stagefx.py            export/stagefx/<сцена>.png и stagefx.json
    python tools/stagefx.py --frames   ещё и напечатать расписания

В `stagefx.json` у сцены — длина, расписание узора `[кадр, картинка]`
(−1 — узора нет) и кадры, на которых меняется ряд 3 CRAM, палитра местности.
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import dynatrace as dt                                       # noqa: E402

OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "out", "dynabrothers2", "export", "stagefx")
PLANE = 0xE000
ROW = 64 * 2
# сцена -> первый столбец узора; у дождя в столбце 0 другой ряд тайлов
PATTERNS = {"scene-snow": 0, "scene-poison": 0, "scene-blizzard": 0, "scene-rain": 1}


def colour(v):
    return (v >> 1 & 7) * 36, (v >> 5 & 7) * 36, (v >> 9 & 7) * 36


def pattern(vdp, column):
    u"""Узор 32x32 точки; None, если в плоскости ещё не он: тайлы одного блока
    идут подряд и повторяются через четыре столбца и четыре строки."""
    def name(x, y):
        a = PLANE + y * ROW + (x + column) * 2
        return vdp.vram[a] << 8 | vdp.vram[a + 1]

    cells = [[name(x, y) for x in range(4)] for y in range(4)]
    if not all(n & 0x8000 for r in cells for n in r) or len({n for r in cells for n in r}) < 4:
        return None
    if any(name(x + 4, y + 4) != cells[y][x] for y in range(4) for x in range(4)):
        return None
    px = [(0, 0, 0, 0)] * (32 * 32)
    for ty in range(4):
        for tx in range(4):
            n = cells[ty][tx]
            base = (n & 0x7FF) * 32
            for y in range(8):
                for x in range(8):
                    sx = 7 - x if n & 0x800 else x
                    sy = 7 - y if n & 0x1000 else y
                    b = vdp.vram[base + sy * 4 + sx // 2]
                    c = b & 15 if sx & 1 else b >> 4
                    if c:
                        px[(ty * 8 + y) * 32 + tx * 8 + x] = colour(vdp.cram[(n >> 13 & 3) * 16 + c]) + (255,)
    return tuple(px)


def record(m, snapshot, name):
    images, shown, rows = [], [], []

    def each(m, f):
        row = tuple(m.vdp.cram[48:64])
        if not rows or rows[-1][1] != row:
            rows.append((f, row))
        if name not in PATTERNS:
            return
        p = pattern(m.vdp, PATTERNS[name])
        if p is not None and not any(c[3] for c in p):
            p = None
        if p is not None and p not in images:
            images.append(p)
        k = images.index(p) if p is not None else -1
        if not shown or shown[-1][1] != k:
            shown.append([f, k])

    length, _log, _mail = dt.execute(m, snapshot, name, each)
    return length, images, shown, [f for f, _ in rows[1:]]


def main():
    from PIL import Image
    os.makedirs(OUT, exist_ok=True)
    m = dt.Machine()
    dt.boot(m)
    snapshot = m.save()
    doc = {}
    for name in [n for n in dt.SCENARIOS if n.startswith("scene-")]:
        length, images, shown, palette = record(m, snapshot, name)
        key = name[len("scene-"):]
        doc[key] = {"length": length, "palette": palette}
        if images:
            strip = Image.new("RGBA", (32 * len(images), 32))
            for i, p in enumerate(images):
                im = Image.new("RGBA", (32, 32))
                im.putdata(list(p))
                strip.paste(im, (32 * i, 0))
            strip.save(os.path.join(OUT, key + ".png"))
            doc[key]["images"] = len(images)
            doc[key]["shown"] = shown
        if "--frames" in sys.argv:
            print(key, doc[key])
    with open(os.path.join(OUT, "stagefx.json"), "w", encoding="utf-8", newline="\n") as f:
        json.dump(doc, f, ensure_ascii=False, indent=1)
        f.write("\n")
    print("сцен %d, узоров %d -> %s" % (len(doc), sum(1 for d in doc.values() if "images" in d), os.path.normpath(OUT)))


if __name__ == "__main__":
    main()
