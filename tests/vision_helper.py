"""Shared helpers for vision tests."""


def make_engine(tmp_path, **defaults):
    from core.vision_engine import VisionEngine
    from tests import synthetic

    base = {"confidence_threshold": 0.8, "use_grayscale": True, "max_detections_per_template": 4}
    base.update(defaults)
    return VisionEngine(synthetic.template_library(tmp_path), defaults=base)


def make_detector(tmp_path, profile=None):
    from core.order_detector import OrderDetector
    from tests import synthetic

    eng = make_engine(tmp_path)
    prof = profile or synthetic.profile()
    det = OrderDetector(eng, prof, {"confidence_threshold": 0.8, "order_confidence_threshold": 0.8,
                                    "temporal_window": 2, "temporal_min_hits": 1})
    return eng, det
