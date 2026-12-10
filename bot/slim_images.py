"""One-time clean-up: make shop/images small enough for GitHub Pages (limit 1 GB).
- keeps all photos (max 4 per product)
- drops photos of removed products and photos nobody uses
- shrinks every photo to 700 px (JPEG q72 / WEBP q70 / PNG 128 colours)
Safe to run again."""
import json, sys
from pathlib import Path
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
IMAGES = ROOT / "shop" / "images"
PJ = ROOT / "shop" / "products.json"
KEEP, SIDE = 4, 700


def size_mb(): return sum(f.stat().st_size for f in IMAGES.iterdir() if f.is_file()) / 1e6


def shrink(path):
    try:
        with Image.open(path) as im:
            fmt = (im.format or "JPEG").upper(); im.load(); im = im.copy()
        im.thumbnail((SIDE, SIDE))
        if fmt in ("JPEG", "JPG"):
            im.convert("RGB").save(path, "JPEG", quality=72, optimize=True)
        elif fmt == "WEBP":
            im.save(path, "WEBP", quality=70)
        else:
            if im.mode in ("RGBA", "LA", "P"):
                im = im.convert("RGBA")
                q = im.quantize(128, method=Image.FASTOCTREE)
            else:
                q = im.convert("RGB").quantize(128)
            q.save(path, "PNG", optimize=True)
    except Exception as e:
        print("  skip", path.name, e)


def main():
    print(f"before: {size_mb():.0f} MB, {sum(1 for _ in IMAGES.iterdir())} files")
    prods = json.loads(PJ.read_text("utf-8"))
    used = set()
    for p in prods:
        if p.get("removed"):
            p["gallery"] = []
            continue
        g = [x for x in (p.get("gallery") or []) if x]
        if p.get("image") and p["image"] not in g:
            g.insert(0, p["image"])
        p["gallery"] = g[:KEEP]
        used.update(Path(x).name for x in p["gallery"])
        if p.get("image"):
            used.add(Path(p["image"]).name)
    PJ.write_text(json.dumps(prods, ensure_ascii=False, indent=1), "utf-8")
    gone = 0
    for f in IMAGES.iterdir():
        if f.is_file() and f.name not in used:
            f.unlink(); gone += 1
        elif f.is_file():
            shrink(f)
    print(f"deleted {gone} unused photos; after: {size_mb():.0f} MB")
    big = sorted(((f.stat().st_size, f.name) for f in IMAGES.iterdir()), reverse=True)[:5]
    print("largest:", big)
    if size_mb() > 800:
        print("STILL TOO BIG"); sys.exit(1)

main()
