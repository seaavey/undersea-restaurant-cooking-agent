import cv2
import numpy as np
import pytest

from core.layout_profile import LayoutProfile
from core.order_detector import OrderDetector
from core.types import Box, Detection
from core.vision_engine import TemplateLibrary, TemporalTracker, VisionEngine
from tests import synthetic


from tests.vision_helper import make_detector as _make_detector
from tests.vision_helper import make_engine as engine


def test_template_library_loads_sidecar_names(tmp_path):
    lib = synthetic.template_library(tmp_path)
    assert "order:burger" in lib.names()
    assert lib.by_prefix("station:")[0].name == "station:fryer"
    assert len(lib) == 7  # 2 orders, 2 stations, customer, 2 products


def test_template_matching_finds_all_instances(tmp_path):
    eng = engine(tmp_path)
    img = synthetic.frame(customers=["burger", "sushi"])
    hits = eng.detect(img, "order:burger")
    assert hits and hits[0].confidence > 0.95
    assert hits[0].box is not None
    assert 60 <= hits[0].box.x <= 320


def test_low_confidence_is_reported_not_swallowed(tmp_path):
    eng = engine(tmp_path, confidence_threshold=0.99)
    img = synthetic.frame(customers=["burger"], noise=140, seed=7)
    hits = eng.detect(img, "order:burger")
    # either it matches weakly or not at all — but never "pretends" to be sure
    assert all(h.confidence < 0.99 for h in hits) or hits == []


def test_region_restricts_search(tmp_path):
    eng = engine(tmp_path)
    img = synthetic.frame(customers=["burger", "sushi"])
    whole = eng.detect(img, "order:sushi")
    region = eng.detect(img, "order:sushi", region=Box(0, 0, 300, 400))
    assert whole and not region


def test_roi_scaling_across_resolution(tmp_path):
    """A 1080p-calibrated profile/template must still work on a 720p stream."""
    img = synthetic.frame(customers=["burger"])
    small = cv2.resize(img, (360, 640), interpolation=cv2.INTER_AREA)

    lib = synthetic.template_library(tmp_path)
    eng = VisionEngine(lib, defaults={"confidence_threshold": 0.6, "use_grayscale": True})
    # sidecar metadata drives multiscale; here we ask explicitly for the 0.5x template
    t = lib.templates["order:burger"]
    t.scales = (0.5,)
    hits = eng.detect(small, "order:burger")
    assert hits, "multiscale matching should handle 0.5x resolution"
    assert hits[0].box.w == 20


def _ready_frame_and_engine(tmp_path):
    eng = engine(tmp_path)
    img = synthetic.frame(customers=["burger"], stations={"grill": 1.0, "fryer": 0.0})
    return eng, img


def _detector(tmp_path, profile=None):
    return _make_detector(tmp_path, profile)


class FakeFrame:
    def __init__(self, png, ts=1.0):
        self.png = png
        self.timestamp = ts


def test_detector_finds_customers_and_orders(tmp_path):
    eng, det = _detector(tmp_path)
    img = synthetic.frame(customers=["burger", "sushi"], stations={"grill": 0.0})
    for _ in range(3):  # warm temporal tracker + station fill history
        obs = det.detect(None, img)
    items = sorted(c.item for c in obs.customers)
    assert items == ["burger", "sushi"]
    assert all(c.order_confidence > 0.8 for c in obs.customers)
    assert [s.id for s in obs.stations] == ["grill"]
    assert obs.stations[0].state == "idle"


def test_detector_reads_station_progress_and_ready_product(tmp_path):
    eng, det = _detector(tmp_path)
    img = synthetic.frame(customers=["burger"], stations={"grill": 0.5})
    obs = det.detect(None, img)
    st = obs.stations[0]
    assert st.state == "busy"
    assert 0.3 < st.progress < 0.75

    ready = det.detect(None, synthetic.frame(customers=["burger"], stations={"grill": 1.0}))
    assert ready.stations[0].state == "ready"
    assert "burger" in ready.ready_items


def test_unknown_order_never_guessed(tmp_path):
    eng, det = _detector(tmp_path)
    img = synthetic.frame(customers=[])
    # a customer card with no matching order glyph in the bubble strip
    cv2_glyph = synthetic.glyph("customer", 96)
    synthetic.paste(img, cv2_glyph, 60, 560)
    obs = det.detect(None, img)
    assert obs.customers and obs.customers[0].item is None
    assert any("unknown" in w for w in obs.warnings)


def test_empty_frame_is_unknown_not_crash(tmp_path):
    eng, det = _detector(tmp_path)
    obs = det.detect(None, np.zeros((1280, 720, 3), np.uint8))
    assert obs.customers == [] and obs.stations == []


def test_detector_uses_customer_ids_stable_across_frames(tmp_path):
    eng, det = _detector(tmp_path)
    img = synthetic.frame(customers=["burger"])
    a = det.detect(None, img)
    b = det.detect(None, img)
    assert a.customers[0].id == b.customers[0].id


def test_progress_brightness_reader(tmp_path):
    eng = engine(tmp_path)
    img = np.zeros((40, 200, 3), np.uint8)
    img[10:30, 10:110] = 220  # 50% filled bar
    reading = eng.measure_progress(img, Box(0, 0, 200, 40))
    assert 0.45 < reading.ratio < 0.60
    assert reading.confidence > 0.5


def test_progress_color_reader(tmp_path):
    eng = engine(tmp_path)
    img = np.zeros((40, 200, 3), np.uint8)
    green = cv2.cvtColor(np.uint8([[[60, 220, 60]]]), cv2.COLOR_BGR2HSV)[0][0]
    h, s, v = int(green[0]), int(green[1]), int(green[2])
    img[10:30, 0:100] = (60, 220, 60)
    reading = eng.measure_progress(img, Box(0, 0, 200, 40), lower=(max(0, h - 10), 100, 100),
                                   upper=(min(179, h + 10), 255, 255))
    assert 0.45 < reading.ratio < 0.6


def test_same_card_in_strip_is_stable_id():
    eng_holder = synthetic.profile()
    from core.order_detector import OrderDetector as OD

    det = OD(engine=None, profile=eng_holder)
    a = det._stable_id(Box(60, 560, 96, 96))
    b = det._stable_id(Box(62, 561, 96, 96))
    assert a == b
    assert det._stable_id(Box(300, 560, 96, 96)) != a


def test_temporal_tracker_confirms_after_hits():
    t = TemporalTracker(window=3, min_hits=2)
    det = Detection(kind="template", label="customer", confidence=0.9, box=Box(0, 0, 10, 10))
    assert t.update("k", [det]) == []
    confirmed = t.update("k", [det])
    assert len(confirmed) == 1
    assert confirmed[0].extra["hits"] == 2


def test_temporal_tracker_rejects_single_frame_flicker():
    t = TemporalTracker(window=3, min_hits=2)
    a = Detection(kind="template", label="customer", confidence=0.9, box=Box(0, 0, 10, 10))
    b = Detection(kind="template", label="customer", confidence=0.9, box=Box(100, 100, 10, 10))
    t.update("k", [a])
    assert t.update("k", [b]) == []
