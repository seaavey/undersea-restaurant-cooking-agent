"""Read the lobby ticket count from the yellow "Mulai" button.

The button shows a ticket icon plus a number (seen as 1). The count matters:
starting a session consumes it, so a capture run must not burn tickets that
the user wants to keep. OCR on such a small digit is unreliable, so the
digit is read by template matching against digit crops harvested from the
button itself, with the ticket icon region measured rather than guessed.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cv2
import numpy as np

from core.screen_capture import decode_png
from core.types import Box


def crop_number_zone(img: np.ndarray, button: Box) -> np.ndarray:
    """Right part of the button, where the ticket icon + digit live."""
    x0 = button.x + int(button.w * 0.60)
    return img[button.y:button.y2, x0:button.x2]


def dark_mask(zone: np.ndarray, v_threshold: int = 175) -> np.ndarray:
    """Dark *brown* glyphs on the yellow button (orange shading must not match).

    Measured on the real button: label/digit pixels sit at V≈140-170 while the
    yellow face is V≈210-255, so the cutoff lives between them.
    """
    hsv = cv2.cvtColor(zone, cv2.COLOR_BGR2HSV)
    return ((hsv[:, :, 2] < v_threshold) & (hsv[:, :, 1] < 190)).astype(np.uint8) * 255


def components(zone: np.ndarray) -> list[dict]:
    mask = dark_mask(zone)
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((2, 2), np.uint8))
    n, _, stats, cents = cv2.connectedComponentsWithStats(mask, 8)
    out = []
    for i in range(1, n):
        x, y, w, h, area = (int(v) for v in stats[i])
        if area < 12 or h < 6:
            continue
        out.append({"x": x, "y": y, "w": w, "h": h, "area": area,
                    "cx": float(cents[i][0]), "cy": float(cents[i][1])})
    return sorted(out, key=lambda c: c["cx"])


def main() -> int:
    path = Path(sys.argv[1] if len(sys.argv) > 1 else "logs/capture/current.png")
    img = decode_png(path.read_bytes())
    button = Box(1257, 602, 276, 92)
    zone = crop_number_zone(img, button)
    parts = components(zone)
    print(f"{path.name}: number zone {zone.shape[1]}x{zone.shape[0]}, dark components:")
    for p in parts:
        print("  ", p)
    if parts:
        last = parts[-1]
        Path("logs/capture/ticket_digit.png").write_bytes(
            cv2.imencode(".png", zone[last["y"]:last["y"] + last["h"],
                                      last["x"]:last["x"] + last["w"]])[1].tobytes())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
