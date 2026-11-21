"""Crop the Mulai button's ticket counter with generous margin.

The button's pixel location moves with the device orientation and with the
post-force-stop transition screens, so the crop is taken from a fixed generous
window and then upscaled for visual confirmation.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cv2

from core.screen_capture import decode_png, encode_png


def main() -> int:
    src = Path(sys.argv[1])
    out = Path(sys.argv[2])
    x, y, w, h, zoom = (int(v) for v in sys.argv[3:8])
    img = decode_png(src.read_bytes())
    print(f"{src.name}: {img.shape[1]}x{img.shape[0]}")
    crop = img[y:y + h, x:x + w]
    if crop.size == 0:
        print("crop is outside the frame")
        return 1
    big = cv2.resize(crop, (crop.shape[1] * zoom, crop.shape[0] * zoom),
                     interpolation=cv2.INTER_NEAREST)
    out.write_bytes(encode_png(big))
    print(f"wrote {out} ({big.shape[1]}x{big.shape[0]})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
