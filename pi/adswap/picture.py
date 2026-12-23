"""your own picture over the ads.

  skipper picture ~/Pictures/dog.jpg     use it (any size or shape: it is cropped to fill a 16:9 screen)
  skipper picture default                back to the lake
  skipper picture                        which one is on now

your file is only read. the copy skipper shows is ~/adswap-box/assets/nature.jpg, and stays through updates.
"""
import filecmp
import os
import shutil
import sys
from pathlib import Path

BOX = Path(__file__).resolve().parents[1]
SIZE = (1920, 1080)


def fit(img, size=SIZE):
    """scale to fill size, crop the excess evenly from both sides."""
    import cv2
    w, h = size
    ih, iw = img.shape[:2]
    s = max(w / iw, h / ih)
    nw, nh = max(w, round(iw * s)), max(h, round(ih * s))
    out = cv2.resize(img, (nw, nh), interpolation=cv2.INTER_AREA if s < 1 else cv2.INTER_CUBIC)
    x, y = (nw - w) // 2, (nh - h) // 2
    return out[y:y + h, x:x + w]


def set_picture(path, box=BOX):
    """raises ValueError with a sentence for the person if the file can't be used. the old picture stays then."""
    import cv2
    path = Path(path).expanduser()
    if not path.is_file():
        raise ValueError(f"there's no file at {path}")
    img = cv2.imread(str(path), cv2.IMREAD_COLOR)   # applies the photo's exif rotation
    if img is None:
        heic = " iPhone photos (.heic) need exporting as JPG first." if path.suffix.lower() in (".heic", ".heif") else ""
        raise ValueError(f"can't read {path.name} as a picture. use a JPG or PNG.{heic}")
    assets = Path(box) / "assets"
    tmp = assets / ".new-picture.jpg"
    if not cv2.imwrite(str(tmp), fit(img), [cv2.IMWRITE_JPEG_QUALITY, 92]):
        raise ValueError(f"could not write to {assets}")
    os.replace(tmp, assets / "nature.jpg")


def set_default(box=BOX):
    assets = Path(box) / "assets"
    tmp = assets / ".new-picture.jpg"
    shutil.copyfile(assets / "default-cover.jpg", tmp)
    os.replace(tmp, assets / "nature.jpg")


def is_default(box=BOX):
    a = Path(box) / "assets"
    return filecmp.cmp(a / "nature.jpg", a / "default-cover.jpg", shallow=False)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        print("the cover is " + ("the default lake" if is_default() else "your own picture") + f" ({BOX / 'assets/nature.jpg'})")
        print("change it: skipper picture FILE")
        return 0
    if len(argv) != 1 or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0 if argv[0] in ("-h", "--help") else 2
    try:
        if argv[0] == "default":
            set_default()
        else:
            set_picture(argv[0])
    except (ValueError, OSError) as e:
        print(e, file=sys.stderr)
        return 1
    print("that's the new cover. see it: skipper demo")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
