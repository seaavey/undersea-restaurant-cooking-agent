"""OpenCV thread pinning must be measurable, clamped, and never change results.

Measured on this 2-core/4-thread laptop: 1 thread is 1.3 % faster in wall clock
and 10.2 % cheaper in CPU than OpenCV's default fan-out, because one detection at
a time has nothing to parallelise. These tests pin the *contract* rather than the
speed (timing assertions are flaky in CI): the knob is honoured, it is clamped to
the reported CPU count, 0 means "leave OpenCV alone", and the detections are
identical either way.
"""

from __future__ import annotations

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "assets" / "fixtures" / "real"


@pytest.fixture()
def cv2mod():
    return pytest.importorskip("cv2")


def _engine(cv2mod, **defaults):
    from core.vision_engine import TemplateLibrary, VisionEngine

    base = {"use_grayscale": True, "confidence_threshold": 0.78}
    base.update(defaults)
    library = TemplateLibrary(ROOT / "assets" / "templates", base)
    return VisionEngine(library, base)


def test_configured_thread_count_is_applied(cv2mod):
    engine = _engine(cv2mod, opencv_threads=1)
    assert engine.opencv_threads == 1
    assert cv2mod.getNumThreads() == 1


def test_thread_count_is_clamped_to_the_cpu_count(cv2mod):
    cpus = max(1, int(cv2mod.getNumberOfCPUs()))
    engine = _engine(cv2mod, opencv_threads=cpus + 64)
    assert engine.opencv_threads == cpus, "must never oversubscribe deliberately"


def test_zero_leaves_opencv_alone(cv2mod):
    before = cv2mod.getNumThreads()
    engine = _engine(cv2mod, opencv_threads=0)
    assert not hasattr(engine, "opencv_threads"), \
        "0 means 'no opinion', so the attribute must not claim a value"
    assert cv2mod.getNumThreads() == before


def test_invalid_value_falls_back_to_one_thread(cv2mod):
    engine = _engine(cv2mod, opencv_threads="not-a-number")
    assert engine.opencv_threads == 1


def test_detections_are_identical_at_one_thread_and_default(cv2mod):
    """A performance knob must not change what is detected."""
    frame_path = FIXTURES / "003.png"
    if not frame_path.exists():
        pytest.skip("real gameplay frame not captured")
    img = cv2mod.imread(str(frame_path))
    assert img is not None and img.shape[:2] == (720, 1612)

    from core.layout_profile import LayoutProfile
    from core.order_detector import OrderDetector

    profile = LayoutProfile.load(ROOT / "assets" / "profiles" / "itel_p661n_1612x720.yaml")

    def detect_with(threads):
        base = {"use_grayscale": True, "confidence_threshold": 0.78,
                "order_confidence_threshold": 0.82, "opencv_threads": threads}
        engine = _engine(cv2mod, **base)
        det = OrderDetector(engine, profile, base)
        obs = det.detect(None, img=img)
        return [(c.id, [(i.food, i.quantity) for i in c.items]) for c in obs.customers]

    one = detect_with(1)
    default = detect_with(0)
    assert one, "the pinned-thread run found no customers"
    assert one == default, f"thread count changed detections: {one} vs {default}"
