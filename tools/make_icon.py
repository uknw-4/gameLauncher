"""Génère gamelauncher.ico et launcher/rsrc_windows_amd64.syso (icône intégrée au .exe)."""
import io, struct, sys
from pathlib import Path
from PIL import Image, ImageDraw, ImageFilter

ROOT = Path(__file__).resolve().parent.parent


def draw(size=1024):
    im = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    # dégradé orange -> violet en diagonale
    grad = Image.new("RGBA", (size, size))
    gp = grad.load()
    a, b = (255, 106, 61), (176, 107, 255)
    for y in range(size):
        for x in range(0, size, 4):
            t = (x + y) / (2 * size)
            c = tuple(int(a[i] * (1 - t) + b[i] * t) for i in range(3)) + (255,)
            for dx in range(4):
                gp[x + dx, y] = c
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, size - 1, size - 1], radius=int(size * 0.24), fill=255)
    im.paste(grad, (0, 0), mask)
    # lettre G : un arc ouvert en haut à droite + une barre horizontale
    import math
    d = ImageDraw.Draw(im)
    w = size * 0.11
    cx, cy, r = size / 2, size / 2, size * 0.25
    R = r + w / 2
    d.arc([cx - R, cy - R, cx + R, cy + R], start=0, end=318, fill="white", width=int(w))
    dot = lambda x, y: d.ellipse([x - w / 2, y - w / 2, x + w / 2, y + w / 2], fill="white")
    ang = math.radians(318)
    dot(cx + r * math.cos(ang), cy + r * math.sin(ang))
    d.rectangle([cx + r * 0.05, cy - w / 2, cx + r + w / 2, cy + w / 2], fill="white")
    dot(cx + r * 0.05, cy)
    return im


def png(im, s):
    buf = io.BytesIO()
    im.resize((s, s), Image.LANCZOS).save(buf, "PNG")
    return buf.getvalue()


def build_syso(images):
    """Fichier objet COFF contenant les ressources RT_ICON + RT_GROUP_ICON (lu par l'éditeur de liens Go)."""
    res = {3: [(i + 1, data) for i, (_, data) in enumerate(images)]}
    grp = struct.pack("<HHH", 0, 1, len(images))
    for i, (s, data) in enumerate(images):
        grp += struct.pack("<BBBBHHIH", 0 if s >= 256 else s, 0 if s >= 256 else s, 0, 0, 1, 32, len(data), i + 1)
    res[14] = [(1, grp)]
    types = sorted(res)
    dsz = lambda n: 16 + 8 * n
    off = dsz(len(types))
    tdir, ldir, dent, doff = {}, {}, {}, {}
    for t in types:
        tdir[t] = off; off += dsz(len(res[t]))
    for t in types:
        for i, _ in res[t]:
            ldir[t, i] = off; off += dsz(1)
    for t in types:
        for i, _ in res[t]:
            dent[t, i] = off; off += 16
    for t in types:
        for i, b in res[t]:
            off = (off + 7) & ~7; doff[t, i] = off; off += len(b)
    raw = bytearray((off + 7) & ~7)

    def put_dir(o, entries):
        struct.pack_into("<IIHHHH", raw, o, 0, 0, 0, 0, 0, len(entries))
        for k, (eid, tgt, sub) in enumerate(entries):
            struct.pack_into("<II", raw, o + 16 + 8 * k, eid, tgt | (0x80000000 if sub else 0))

    relocs = []
    put_dir(0, [(t, tdir[t], True) for t in types])
    for t in types:
        put_dir(tdir[t], [(i, ldir[t, i], True) for i, _ in res[t]])
        for i, b in res[t]:
            put_dir(ldir[t, i], [(0x0409, dent[t, i], False)])
            struct.pack_into("<IIII", raw, dent[t, i], doff[t, i], len(b), 0, 0)
            relocs.append(dent[t, i])
            raw[doff[t, i]:doff[t, i] + len(b)] = b
    raw_ptr = 20 + 40
    rel_ptr = raw_ptr + len(raw)
    sym_ptr = rel_ptr + 10 * len(relocs)
    out = struct.pack("<HHIIIHH", 0x8664, 1, 0, sym_ptr, 1, 0, 0)
    out += struct.pack("<8sIIIIIIHHI", b".rsrc", 0, 0, len(raw), raw_ptr, rel_ptr, 0, len(relocs), 0, 0x40000040)
    out += bytes(raw)
    for r in relocs:
        out += struct.pack("<IIH", r, 0, 3)  # IMAGE_REL_AMD64_ADDR32NB
    out += struct.pack("<8sIhHBB", b".rsrc", 0, 1, 0, 3, 0)
    out += struct.pack("<I", 4)
    return out


if __name__ == "__main__":
    big = draw()
    sizes = [16, 24, 32, 48, 64, 128, 256]
    big.resize((256, 256), Image.LANCZOS).save(ROOT / "gamelauncher.ico", sizes=[(s, s) for s in sizes])
    big.resize((512, 512), Image.LANCZOS).save(ROOT / "icon.png")
    (ROOT / "launcher" / "rsrc_windows_amd64.syso").write_bytes(build_syso([(s, png(big, s)) for s in sizes]))
    print("ok")
