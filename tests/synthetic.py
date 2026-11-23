"""Synthetic game screens.

We do not have real gameplay screenshots yet, so tests build deterministic
synthetic frames: solid cards with distinctive glyphs. This exercises the
*whole* pipeline (capture -> template match -> order/station parsing ->
scheduler -> executor) without pretending to know the real UI.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import cv2
import numpy as np

W, H = 720, 1280

if TYPE_CHECKING:  # annotation-only: the helpers import the real types at call time
    from core.layout_profile import LayoutProfile
    from core.vision_engine import TemplateLibrary

# profile-space ROIs for the synthetic layout
ROIS = {
    "customers": (40, 500, 640, 300),
    "orders": (40, 420, 640, 80),
    "stations": (40, 860, 640, 300),
    "progress": (0, 0, 0, 0),
    "assembly": (250, 1170, 220, 90),
    "timer": (560, 20, 120, 24),
    "inventory": (40, 1180, 200, 80),
    "forbidden": (520, 1180, 180, 80),
}

# per-station progress bars (wider than the icon, immediately below it)
PROGRESS_BARS = {
    "grill": (60, 972, 160, 16),
    "fryer": (270, 972, 160, 16),
}


def glyph(kind: str, size: int = 48, seed: int = 0) -> np.ndarray:
    """Distinct high-contrast glyph images used as fake game art."""
    rng = np.random.default_rng(seed)
    img = np.zeros((size, size, 3), np.uint8)
    # Glyph line weights are proportional to `size` so the art is scale invariant:
    # a template can then be matched at any resolution.
    unit = max(1, size // 24)
    if kind == "burger":
        img[:] = (30, 90, 200)
        cv2.rectangle(img, (size // 8, size // 5), (size - size // 8, size // 5 + 2 * unit), (90, 200, 255), -1)
        cv2.rectangle(img, (size // 8, size - size // 3), (size - size // 8, size - size // 6),
                      (120, 220, 255), -1)
        cv2.circle(img, (size // 2, size // 2), size // 8, (200, 240, 255), unit)
    elif kind == "sushi":
        img[:] = (200, 90, 30)
        cv2.circle(img, (size // 2, size // 2), size // 3, (250, 250, 250), unit)
        cv2.line(img, (size // 5, size // 5), (size - size // 5, size - size // 5), (255, 255, 255), unit)
    elif kind == "customer":
        img[:] = (90, 120, 60)
        cv2.ellipse(img, (size // 2, size // 3), (size // 4, size // 5), 0, 0, 360, (230, 220, 200), -1)
        cv2.ellipse(img, (size // 2, size), (size // 3, size // 2), 0, 180, 360, (230, 220, 200), -1)
    elif kind == "grill":
        img[:] = (70, 70, 70)
        for i in range(3):
            cv2.line(img, (4, 12 + i * 12), (size - 4, 12 + i * 12), (200, 200, 200), 1)
    elif kind == "fryer":
        img[:] = (60, 100, 120)
        cv2.circle(img, (size // 2, size // 2), size // 4, (240, 240, 200), -1)
    else:
        img[:] = tuple(int(v) for v in rng.integers(20, 60, 3))
        cv2.putText(img, kind[:2].upper(), (8, size - 12), cv2.FONT_HERSHEY_SIMPLEX,
                    0.6, (255, 255, 255), 2)
    return img


def paste(img: np.ndarray, art: np.ndarray, x: int, y: int) -> None:
    h, w = art.shape[:2]
    img[y:y + h, x:x + w] = art


def frame(
    customers: list[str] | None = None,
    stations: dict[str, float] | None = None,
    timer_ratio: float = 0.5,
    noise: float = 0.0,
    seed: int = 0,
) -> np.ndarray:
    """Build one synthetic restaurant screen.

    customers: list of order items, one per visible customer card
    stations:  station id -> progress ratio (0=idle, 1=ready)
    """
    rng = np.random.default_rng(seed)
    img = np.full((H, W, 3), (18, 26, 34), np.uint8)
    customers = customers or []
    stations = stations or {}

    # customer cards + order bubbles
    for i, item in enumerate(customers[:3]):
        x = 60 + i * 210
        paste(img, glyph("customer", 96), x, 560)
        paste(img, glyph(item, 40), x + 28, 420)

    # stations with progress bars
    for i, (sid, ratio) in enumerate(stations.items()):
        x = 60 + i * 210
        # station tile: icon top-left, progress bar bottom (bar overlaps the tile's
        # bottom edge, like a real "under the icon" bar). Bar spans x..x+160.
        tile_y = 880
        paste(img, glyph(sid, 72), x, tile_y)
        bx, by, bw, bh = PROGRESS_BARS[sid]
        bar = img[by:by + bh, bx:bx + bw]
        bar[:] = (40, 40, 40)
        filled = int(bw * max(0.0, min(1.0, ratio)))
        bar[:, :filled] = (60, 200, 60) if ratio < 1 else (0, 255, 0)
        if ratio >= 0.99:
            # finished dish sits just above the icon tile so it never covers the icon
            paste(img, glyph("burger" if sid == "grill" else "sushi", 32), x + 20, tile_y - 36)

    # timer bar
    bar = img[22:40, 560:680]
    bar[:] = (40, 40, 40)
    bar[:, : int(120 * max(0.0, min(1.0, timer_ratio)))] = (200, 160, 40)

    # assembly plate
    cv2.circle(img, (360, 1215), 30, (120, 120, 120), 2)

    if noise:
        img = np.clip(img.astype(np.int16) + rng.integers(-noise, noise, img.shape), 0, 255).astype(np.uint8)
    return img


def encode(img: np.ndarray) -> bytes:
    ok, buf = cv2.imencode(".png", img)
    assert ok
    return buf.tobytes()


def profile() -> "LayoutProfile":
    from core.layout_profile import LayoutProfile
    from core.types import Box

    return LayoutProfile(
        name="synthetic",
        base_width=W,
        base_height=H,
        rois={k: Box(*v) for k, v in ROIS.items() if v[2] > 0},
        anchors={f"progress:{sid}": Box(*bar) for sid, bar in PROGRESS_BARS.items()},
        forbidden=[Box(520, 1180, 180, 80)],
    )


def template_library(tmp_path) -> "TemplateLibrary":
    from core.vision_engine import TemplateLibrary

    root = tmp_path / "templates"
    root.mkdir(parents=True, exist_ok=True)
    for name, art in {
        "customer_card": glyph("customer", 96),
        "order_burger": glyph("burger", 40),
        "order_sushi": glyph("sushi", 40),
        "station_grill": glyph("grill", 72),
        "station_fryer": glyph("fryer", 72),
        "product_burger": glyph("burger", 32),
        "product_sushi": glyph("sushi", 32),
    }.items():
        ok, buf = cv2.imencode(".png", art)
        assert ok
        (root / f"{name}.png").write_bytes(buf.tobytes())
    # map file names to semantic labels through sidecar metadata
    import json

    for fname, label in {
        "customer_card.json": "customer",
        "order_burger.json": "order:burger",
        "order_sushi.json": "order:sushi",
        "station_grill.json": "station:grill",
        "station_fryer.json": "station:fryer",
        "product_burger.json": "product:burger",
        "product_sushi.json": "product:sushi",
    }.items():
        (root / fname).write_text(json.dumps({"name": label, "threshold": 0.9,
                                              "scales": [0.9, 1.0, 1.125, 1.25], "max_instances": 4}))
    return TemplateLibrary(root, defaults={"confidence_threshold": 0.8, "use_grayscale": True,
                                           "max_detections_per_template": 4})
