"""Vision engine: template matching, progress-bar measurement, temporal voting.

Design rules
------------
* Every detection carries a confidence; callers must gate on thresholds.
* Templates are harvested from real screenshots via tools/calibrate.py.
  Nothing in this module knows what "burger" looks like.
* Works on any resolution: matching is done in profile space (screenshots are
  rescaled to the profile resolution) and results are mapped back.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

import cv2
import numpy as np

from .types import Box, Detection

MATCH_METHODS = {
    "ccoeff_normed": cv2.TM_CCOEFF_NORMED,
    "ccorr_normed": cv2.TM_CCORR_NORMED,
    "sqdiff_normed": cv2.TM_SQDIFF_NORMED,
}


@dataclass
class Template:
    name: str
    path: Path
    image: np.ndarray
    threshold: float = 0.78
    grayscale: bool = True
    scales: tuple[float, ...] = (1.0,)
    max_instances: int = 4
    #: Resized copies per scale, built once. `cv2.resize` on a 68x68 template is
    #: cheap per call but a full frame scan asks for 25 of them, every frame.
    #: Keyed by (scale, channels) because a grayscale frame and a colour frame
    #: need different template shapes.
    _resized: dict[tuple[float, int], np.ndarray] = field(
        default_factory=dict, repr=False, compare=False)

    @property
    def size(self) -> tuple[int, int]:
        h, w = self.image.shape[:2]
        return w, h

    def scaled_image(self, scale: float, channels: int) -> np.ndarray:
        """Template resized to `scale`, cached per (scale, channels).

        Returns the cached array by reference: callers must not mutate it, and
        `cv2.matchTemplate` does not. The cache is per Template instance, and
        templates are immutable after `TemplateLibrary.load()`.
        """
        source = self.image
        key = (float(scale), int(channels))
        cached = self._resized.get(key)
        if cached is not None:
            return cached
        if scale == 1.0:
            resized = source
        else:
            tw = max(1, int(round(source.shape[1] * scale)))
            th = max(1, int(round(source.shape[0] * scale)))
            down = scale < 1.0
            resized = cv2.resize(source, (tw, th),
                                 interpolation=cv2.INTER_AREA if down else cv2.INTER_LINEAR)
        self._resized[key] = resized
        return resized


class TemplateLibrary:
    """Loads assets/templates/**/*.png with sidecar .json metadata."""

    def __init__(self, root: str | Path, defaults: dict[str, Any] | None = None):
        self.root = Path(root)
        self.defaults = defaults or {}
        self.templates: dict[str, Template] = {}
        self.load()

    def _iter_files(self) -> Iterable[Path]:
        if not self.root.exists():
            return []
        return sorted(p for p in self.root.rglob("*.png") if not p.name.startswith("."))

    def load(self) -> None:
        self.templates.clear()
        flag = cv2.IMREAD_GRAYSCALE if self.defaults.get("use_grayscale", True) else cv2.IMREAD_COLOR
        for path in self._iter_files():
            img = cv2.imread(str(path), flag)
            if img is None:
                continue
            meta_path = path.with_suffix(".json")
            meta: dict[str, Any] = {}
            if meta_path.exists():
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                except json.JSONDecodeError:
                    meta = {}
            rel = path.relative_to(self.root).with_suffix("")
            name = str(meta.get("name") or str(rel).replace("/", ":"))
            scales = tuple(meta.get("scales") or self.defaults.get("multiscale") or (1.0,))
            self.templates[name] = Template(
                name=name,
                path=path,
                image=img,
                threshold=float(meta.get("threshold", self.defaults.get("confidence_threshold", 0.78))),
                grayscale=bool(meta.get("grayscale", self.defaults.get("use_grayscale", True))),
                scales=tuple(float(s) for s in scales),
                max_instances=int(meta.get("max_instances",
                                           self.defaults.get("max_detections_per_template", 6))),
            )

    def __len__(self) -> int:
        return len(self.templates)

    def names(self) -> list[str]:
        return sorted(self.templates)

    def by_prefix(self, prefix: str) -> list[Template]:
        return [t for n, t in sorted(self.templates.items()) if n.startswith(prefix)]


@dataclass
class ProgressReading:
    ratio: float
    confidence: float
    method: str
    box: Box | None = None


class VisionEngine:
    def __init__(self, library: TemplateLibrary, defaults: dict[str, Any] | None = None):
        self.library = library
        self.defaults = defaults or {}
        self.method = MATCH_METHODS.get(
            str(self.defaults.get("match_method", "ccoeff_normed")), cv2.TM_CCOEFF_NORMED
        )
        self.threshold = float(self.defaults.get("confidence_threshold", 0.78))
        self.grayscale = bool(self.defaults.get("use_grayscale", True))
        self._configure_threads()

    def _configure_threads(self) -> None:
        """Pin OpenCV to the thread count that was measured to be cheapest here.

        One detection at a time on a 2-core/4-thread i5-6200U has nothing to
        parallelise, so OpenCV's default fan-out only adds contention (and competes
        with the ffmpeg decoder on the scrcpy backend). Interleaved over 48
        detections of real frames:

            cv2 threads   wall p50    cpu per detect
            1             46.72 ms    46.04 ms
            default (4)   47.34 ms    51.25 ms

        i.e. 1 thread is 1.3 % faster in wall clock and 10.2 % cheaper in CPU. Small
        but free, and it lowers CPU pressure rather than trading one for the other.

        `vision.opencv_threads: 0` keeps OpenCV's own default; the value is clamped
        to the reported CPU count so it can never oversubscribe deliberately.
        """
        wanted = self.defaults.get("opencv_threads", 1)
        try:
            n = int(wanted)
        except (TypeError, ValueError):
            n = 1
        if n <= 0:
            return
        try:
            cpus = max(1, int(cv2.getNumberOfCPUs()))
        except Exception:  # noqa: BLE001 - a thread hint must never break import
            return
        self.opencv_threads = min(n, cpus)
        cv2.setNumThreads(self.opencv_threads)

    # --------------------------------------------------------------- matching
    def _prepare(self, img: np.ndarray) -> np.ndarray:
        if self.grayscale and img.ndim == 3:
            return cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        return img

    def match_template(self, img: np.ndarray, template: Template,
                       region: Box | None = None,
                       threshold: float | None = None,
                       prepared: np.ndarray | None = None) -> list[Detection]:
        """Match one template in `region` at up to `len(template.scales)` scales.

        `prepared` lets a caller pass an already-grey-converted (and optionally
        already-cropped) array. `detect_any` uses it to convert the frame once
        instead of once per template: `cvtColor` on a 1142x260 ROI measured
        ~1.9 ms, so a 25-template scan was paying it 25 times per frame.

        When `prepared` is supplied it must already correspond to `region`; the
        caller owns that correspondence (see `detect_any`).
        """
        if prepared is not None:
            gt = prepared
            off_x = off_y = 0
            if region is not None:
                off_x, off_y = region.x, region.y
        else:
            gt = self._prepare(img)
            off_x = off_y = 0
            if region is not None:
                h_img, w_img = gt.shape[:2]
                r = region.clip(w_img, h_img)
                if r.is_empty():
                    return []
                gt = gt[r.y:r.y2, r.x:r.x2]
                off_x, off_y = r.x, r.y

        tt = template.image
        if gt.ndim == 2 and tt.ndim == 3:
            tt = cv2.cvtColor(tt, cv2.COLOR_BGR2GRAY)
        elif gt.ndim == 3 and tt.ndim == 2:
            tt = cv2.cvtColor(tt, cv2.COLOR_GRAY2BGR)

        thr = template.threshold if threshold is None else threshold
        found: list[Detection] = []
        for scale in template.scales or (1.0,):
            if scale == 1.0 and tt.shape[:2] == template.image.shape[:2]:
                scaled = tt
            else:
                scaled = template.scaled_image(scale, gt.shape[2] if gt.ndim == 3 else 1)
                if gt.ndim == 2 and scaled.ndim == 3:
                    scaled = cv2.cvtColor(scaled, cv2.COLOR_BGR2GRAY)
                elif gt.ndim == 3 and scaled.ndim == 2:
                    scaled = cv2.cvtColor(scaled, cv2.COLOR_GRAY2BGR)
            tw, th = scaled.shape[1], scaled.shape[0]
            if tw > gt.shape[1] or th > gt.shape[0]:
                continue
            res = cv2.matchTemplate(gt, scaled, self.method)
            score_map = (1.0 - res) if self.method == cv2.TM_SQDIFF_NORMED else res
            # NaN never satisfies `>= thr`, so a single mask pass is both the
            # correctness guard and the only array scan needed here.
            mask = score_map >= thr
            if not mask.any():
                continue
            hits = np.argwhere(mask)
            values = score_map[mask]
            order = np.argsort(values)[::-1][: template.max_instances * 2]
            picked: list[Detection] = []
            for idx in order:
                y, x = int(hits[idx][0]), int(hits[idx][1])
                score = min(1.0, max(0.0, float(values[idx])))
                box = Box(off_x + x, off_y + y, tw, th)
                if any(_iou(box, p.box) > 0.35 for p in picked if p.box):
                    continue
                picked.append(Detection(
                    kind="template",
                    label=template.name,
                    confidence=score,
                    box=box,
                    point=box.center,
                    source="template",
                    extra={"scale": scale},
                ))
                if len(picked) >= template.max_instances:
                    break
            found.extend(picked)
        found.sort(key=lambda d: d.confidence, reverse=True)
        return found

    def detect(self, img, name: str, region: Box | None = None,
               threshold: float | None = None) -> list[Detection]:
        template = self.library.templates.get(name)
        if template is None:
            return []
        return self.match_template(img, template, region, threshold)

    def detect_any(self, img, names: list[str] | None = None,
                   region: Box | None = None, exact: bool = True) -> list[Detection]:
        """Match one template per name. Names resolve against the library exactly,
        so asking for `product:*` can never accidentally run a `station:*` template.

        `names=None` means "every template"; an empty list means "none". That
        distinction matters: a missing prefix used to fall through to `or` and
        scan the whole frame with all 16 templates (~2 s on 1612x720).

        The region is cropped and grey-converted **once** here and reused for
        every template; doing it per template was measurable waste (see
        `match_template`). A region that clips to nothing returns no detections.
        """
        if names is None:
            names = self.library.names()
        prepared: np.ndarray | None = None
        if region is not None:
            h_img, w_img = img.shape[:2]
            r = region.clip(w_img, h_img)
            if r.is_empty():
                return []
            crop = img[r.y:r.y2, r.x:r.x2]
            prepared = self._prepare(crop)
            region = r
        elif self.grayscale and img.ndim == 3:
            prepared = self._prepare(img)
        out: list[Detection] = []
        for name in names:
            if exact and name not in self.library.templates:
                continue
            template = self.library.templates.get(name)
            if template is None:
                continue
            out.extend(self.match_template(img, template, region, prepared=prepared))
        return out

    def best(self, img, name: str, region: Box | None = None) -> Detection | None:
        hits = self.detect(img, name, region)
        return hits[0] if hits else None

    # -------------------------------------------------------- colour helpers
    @staticmethod
    def regions_of_color(img: np.ndarray, lower: tuple[int, int, int],
                         upper: tuple[int, int, int], region: Box | None = None,
                         min_area: int = 40, hsv: bool = True) -> list[Detection]:
        """Find blobs in an HSV/colour range. Used for bars, glows, highlights."""
        h_img, w_img = img.shape[:2]
        off_x = off_y = 0
        work = img
        if region is not None:
            r = region.clip(w_img, h_img)
            work = img[r.y:r.y2, r.x:r.x2]
            off_x, off_y = r.x, r.y
        space = cv2.cvtColor(work, cv2.COLOR_BGR2HSV) if hsv else work
        mask = cv2.inRange(space, np.array(lower, np.uint8), np.array(upper, np.uint8))
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        out: list[Detection] = []
        for c in contours:
            x, y, w, h = cv2.boundingRect(c)
            area = w * h
            if area < min_area:
                continue
            out.append(Detection(
                kind="color",
                label="blob",
                confidence=min(1.0, area / (min_area * 4)),
                box=Box(off_x + x, off_y + y, w, h),
                source="color",
                extra={"area": area},
            ))
        return out

    def measure_progress_station(self, img: np.ndarray, station_box: Box,
                                 bar_box: Box | None = None) -> "ProgressReading":
        """Measure a station's progress.

        Priority:
          1. `bar_box` (from the layout profile anchor `progress:<station>`) — exact;
          2. the bar band: the bottom slice of the station tile, grown into a
             horizontal strip that stays inside the stations ROI so the bar can
             be wider than the icon itself;
          3. the whole tile (low confidence).
        """
        h, w = img.shape[:2]
        r = station_box.clip(w, h)
        if r.is_empty():
            return ProgressReading(0.0, 0.0, "empty", station_box)
        if bar_box is not None and not bar_box.is_empty():
            bar = bar_box.clip(w, h)
            g = cv2.cvtColor(img[bar.y:bar.y2, bar.x:bar.x2], cv2.COLOR_BGR2GRAY) if img.ndim == 3 \
                else img[bar.y:bar.y2, bar.x:bar.x2]
            col = g.mean(axis=0)
            contrast = float(col.max() - col.min())
            if contrast >= 12:
                return self.measure_progress(img, bar)
            # a bar with no horizontal contrast is either fully empty or fully filled:
            # that is decided by brightness relative to its own surroundings, and the
            # caller confirms it with the fill trend across frames.
            # Compare the bar against a reference ring *around* it (above and below):
            # an empty track is usually darker than the surrounding UI, a full bar is
            # at least as bright as it.
            y0, y1 = max(0, bar.y - 6), min(img.shape[0], bar.y2 + 6)
            ring = np.concatenate([
                img[y0:bar.y, bar.x:bar.x2].reshape(-1, img.shape[2] if img.ndim == 3 else 1),
                img[bar.y2:y1, bar.x:bar.x2].reshape(-1, img.shape[2] if img.ndim == 3 else 1),
            ]) if y1 > y0 else np.zeros((1, 1))
            ref = float(ring.mean()) if ring.size else 0.0
            level = float(col.mean())
            delta = level - ref
            if delta > 18:
                return ProgressReading(1.0, 0.8, "filled", bar)
            if delta < -18:
                return ProgressReading(0.0, 0.8, "empty", bar)
            return ProgressReading(0.0, 0.3, "flat", bar)
        band_h = max(2, int(r.h * 0.22))
        band = Box(r.x, r.y + r.h - band_h, r.w, band_h)
        wide = Box(max(0, r.x - r.w // 2), band.y, min(w - max(0, r.x - r.w // 2), r.w * 2), band_h)
        reading = self.measure_progress(img, wide)
        if reading.confidence < 0.5:
            reading = self.measure_progress(img, band)
        if reading.confidence < 0.5:
            whole = self.measure_progress(img, _shrink_box(r, 0.05))
            if whole.confidence > reading.confidence:
                return whole
        return reading

    def measure_progress(self, img: np.ndarray, box: Box,
                         lower: tuple[int, int, int] | None = None,
                         upper: tuple[int, int, int] | None = None,
                         filled_dark: bool = False) -> ProgressReading:
        """Estimate fill ratio of a progress bar by scanning columns.

        Two modes:
          * colour mode  – fraction of columns containing fill colour pixels
          * brightness   – fraction of columns whose mean brightness exceeds
                           the row median (works for grey/dark bars)
        """
        h, w = img.shape[:2]
        r = box.clip(w, h)
        if r.is_empty():
            return ProgressReading(0.0, 0.0, "empty", box)
        crop = img[r.y:r.y2, r.x:r.x2]
        if crop.size == 0:
            return ProgressReading(0.0, 0.0, "empty", box)
        if lower is not None and upper is not None:
            hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
            mask = cv2.inRange(hsv, np.array(lower, np.uint8), np.array(upper, np.uint8))
            col_has = (mask > 0).any(axis=0)
            ratio = float(col_has.mean())
            confidence = 0.9 if mask.any() or ratio == 0 else 0.5
            return ProgressReading(ratio, confidence, "color", r)
        gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY) if crop.ndim == 3 else crop
        if gray.size == 0 or gray.shape[1] < 2:
            return ProgressReading(0.0, 0.0, "brightness", r)
        col_mean = gray.mean(axis=0)
        mid = (col_mean.min() + col_mean.max()) / 2.0
        if col_mean.max() - col_mean.min() < 8:
            return ProgressReading(0.0, 0.2, "flat", r)
        filled = col_mean < mid if filled_dark else col_mean > mid
        ratio = float(filled.mean())
        # confidence: a real bar has a sharp step, a noisy one does not
        step = abs(float(col_mean.max() - col_mean.min()))
        confidence = float(min(1.0, step / 120.0))
        return ProgressReading(ratio, confidence, "brightness", r)

    # ------------------------------------------------------------- overlays
    @staticmethod
    def annotate(img: np.ndarray, detections: list[Detection],
                 rois: dict[str, Box] | None = None) -> np.ndarray:
        out = img.copy()
        for name, box in (rois or {}).items():
            cv2.rectangle(out, (box.x, box.y), (box.x2, box.y2), (255, 0, 255), 1)
            cv2.putText(out, name, (box.x + 2, box.y + 12), cv2.FONT_HERSHEY_SIMPLEX,
                        0.35, (255, 0, 255), 1, cv2.LINE_AA)
        for det in detections:
            if det.box is None:
                continue
            colour = (0, 220, 0) if det.confidence >= 0.8 else (0, 200, 255)
            cv2.rectangle(out, (det.box.x, det.box.y), (det.box.x2, det.box.y2), colour, 2)
            label = f"{det.label} {det.confidence:.2f}"
            cv2.putText(out, label, (det.box.x, max(10, det.box.y - 3)),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.4, colour, 1, cv2.LINE_AA)
        return out


def _iou(a: Box, b: Box) -> float:
    x1 = max(a.x, b.x); y1 = max(a.y, b.y)
    x2 = min(a.x2, b.x2); y2 = min(a.y2, b.y2)
    inter = max(0, x2 - x1) * max(0, y2 - y1)
    if inter == 0:
        return 0.0
    return inter / float(a.area + b.area - inter)


def _shrink_box(box: Box, ratio: float) -> Box:
    dx = int(box.w * ratio); dy = int(box.h * ratio)
    return Box(box.x + dx, box.y + dy, max(1, box.w - 2 * dx), max(1, box.h - 2 * dy))


class TemporalTracker:
    """Confirms detections across frames to suppress single-frame flicker."""

    def __init__(self, window: int = 3, min_hits: int = 2, iou_threshold: float = 0.5):
        self.window = max(1, int(window))
        self.min_hits = max(1, min(int(min_hits), self.window))
        self.iou_threshold = iou_threshold
        self._history: dict[str, list[list[Detection]]] = {}

    def update(self, key: str, detections: list[Detection]) -> list[Detection]:
        hist = self._history.setdefault(key, [])
        hist.append(list(detections))
        if len(hist) > self.window:
            hist.pop(0)
        if len(hist) < self.min_hits:
            return []
        confirmed: list[Detection] = []
        for det in detections:
            hits = 1
            for past in hist[:-1]:
                if any(p.label == det.label and p.box and det.box
                       and _iou(p.box, det.box) >= self.iou_threshold for p in past):
                    hits += 1
            if hits >= self.min_hits:
                merged = det
                conf = float(np.mean([det.confidence] + [
                    max((p.confidence for p in past if p.label == det.label and p.box and det.box
                         and _iou(p.box, det.box) >= self.iou_threshold), default=det.confidence)
                    for past in hist[:-1]
                ]))
                merged = Detection(kind=det.kind, label=det.label, confidence=conf, box=det.box,
                                   point=det.point, count=det.count, source=det.source,
                                   extra={**det.extra, "hits": hits})
                confirmed.append(merged)
        return confirmed

    def reset(self, key: str | None = None) -> None:
        if key is None:
            self._history.clear()
        else:
            self._history.pop(key, None)

    def stable(self, key: str, label: str) -> bool:
        hist = self._history.get(key, [])
        if len(hist) < self.min_hits:
            return False
        return all(any(d.label == label for d in frame) for frame in hist[-self.min_hits:])
