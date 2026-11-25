"""Configuration loading with layered defaults from config.yaml."""

from __future__ import annotations

import copy
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

DEFAULT_CONFIG: dict[str, Any] = {
    "device": {
        "serial": None,
        "adb_path": "adb",
        "num_shards": 0,
        "orientation": "portrait",
    },
    "runtime": {
        "entry_gate": True,          # tap the lobby "Mulai" button before working
        "entry_templates": ["entry:mulai", "button:mulai"],
        "entry_threshold": 0.85,
        "entry_post_tap_wait": 2.5,
        "entry_max_attempts": 2,
        "tick_seconds": 0.45,
        "session_seconds": 300.0,
        "round_seconds_default": 0.0,
        "max_actions_before_resync": 40,
        "action_settle_seconds": 0.35,
        "detection_timeout_seconds": 3.0,
        "frame_diff_threshold": 2.0,
        "unknown_state_recovery_attempts": 3,
        "dry_run": True,
        "block_transactions": True,
        "serve_gesture": "tap",
        "drag_duration_ms": 600,
        "serve_batch_gap_seconds": 0.15,
    },
    "vision": {
        "confidence_threshold": 0.78,
        "order_confidence_threshold": 0.82,
        "template_dir": "assets/templates",
        "profile_path": "assets/profiles/itel_p661n_1612x720.yaml",
        "search_outside_order_roi": False,
        "match_method": "ccoeff_normed",
        "multiscale": [0.85, 0.92, 1.0, 1.08, 1.15],
        "max_detections_per_template": 6,
        "use_grayscale": True,
        "temporal_window": 3,
        "temporal_min_hits": 2,
    },
    "capture": {
        # adb | adb_raw | adb_png | scrcpy
        # adb      : raw screencap when capture.raw_screencap is true, else PNG
        # adb_raw  : force the raw (uncompressed RGBA) screencap path
        # adb_png  : force the PNG screencap path
        # scrcpy   : persistent H.264 stream, decoded in the background (opt-in)
        "backend": "adb",
        "raw_screencap": True,
        "recording_dir": "logs/recordings",
        "scrcpy_path": "scrcpy",
        "scrcpy_port": 27183,
        "async_capture": False,
        "scrcpy": {
            "max_fps": 30,
            "video_bit_rate": "8M",
            "video_codec": "h264",
            "ffmpeg_path": "ffmpeg",
            "startup_timeout_seconds": 10.0,
            "fps_mode": "",
        },
        "buffer": {
            # Capacity 1 = "newest frame only": older pending frames are dropped.
            "capacity": 1,
            # Host-side residence age above which a streamed frame is refused.
            # null disables the check (correct for on-demand ADB capture).
            "max_frame_age_seconds": 0.75,
        },
        "fallback": {
            "enabled": False,
            "provider": "adb_raw",
        },
    },
    "recipes": {
        "dir": "assets/recipes",
        "max_parallel_stations": 3,
    },
    "scheduling": {
        "min_deadline_margin_seconds": 1.2,
        "max_parallel_orders": 4,
        "max_serves_per_batch": 3,
        "retry_backoff_seconds": 12.0,
        "deadline_abandon_below": 0.05,
    },
    "jev": {
        "enabled": False,
        "provider": "opencode",
        "timeout_seconds": 8.0,
        "max_requests_per_minute": 6,
        "min_seconds_between_requests": 4.0,
        "cache_ttl_seconds": 6.0,
        "confidence_floor": 0.6,
        "providers": {
            "opencode": {
                "base_url": "https://opencode.ai/inference/systemone/v1/systemone",
                "model": "jev-1.13-free",
                "api_key_env": "OPENCODE_API_KEY",
            },
            "codiv": {
                "base_url": "https://api.codiv.ai/v1/systemone",
                "model": "openjev-latest",
                "api_key_env": "CODIV_API_KEY",
            },
            "codiv-visual": {
                "base_url": "https://api.codiv.ai/v1/chat/completions",
                "model": "clef-flash-1.0",
                "api_key_env": "CODIV_API_KEY",
                "visual": True,
            },
        },
    },
    "safety": {
        "forbidden_regions": [],
        "forbidden_templates": ["buy", "purchase", "topup", "diamond", "transaction", "confirm_payment"],
        "max_taps_per_second": 6,
    },
    "shop": {
        "enabled": True,
        "state_path": "logs/shop_state.json",
    },
    "logging": {
        "dir": "logs",
        "level": "INFO",
        "keep_screenshots": 200,
        "screenshot_on_error": True,
    },
}


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


@dataclass
class Config:
    data: dict[str, Any] = field(default_factory=lambda: copy.deepcopy(DEFAULT_CONFIG))
    path: Path | None = None
    root: Path = field(default_factory=lambda: Path.cwd())

    def get(self, dotted: str, default: Any = None) -> Any:
        node: Any = self.data
        for part in dotted.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    def section(self, name: str) -> dict[str, Any]:
        value = self.data.get(name, {})
        return value if isinstance(value, dict) else {}

    def resolve_path(self, dotted_or_path: str | Path) -> Path:
        p = Path(dotted_or_path)
        if p.is_absolute():
            return p
        return (self.root / p).resolve()

    def with_overrides(self, overrides: dict[str, Any]) -> "Config":
        return Config(data=_deep_merge(self.data, overrides), path=self.path, root=self.root)

    def fingerprint(self) -> str:
        import hashlib
        import json

        blob = json.dumps(self.data, sort_keys=True, default=str).encode()
        return hashlib.blake2b(blob, digest_size=8).hexdigest()


def load_config(path: str | Path | None = None, overrides: dict[str, Any] | None = None) -> Config:
    data = copy.deepcopy(DEFAULT_CONFIG)
    cfg_path: Path | None = None
    if path:
        cfg_path = Path(path).expanduser().resolve()
        if not cfg_path.exists():
            raise FileNotFoundError(f"config file not found: {cfg_path}")
        loaded = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
        if not isinstance(loaded, dict):
            raise ValueError(f"config root must be a mapping: {cfg_path}")
        data = _deep_merge(data, loaded)
    if overrides:
        data = _deep_merge(data, overrides)
    root = cfg_path.parent if cfg_path else Path.cwd()
    return Config(data=data, path=cfg_path, root=root)


def load_env_file(path: str | Path = ".env") -> dict[str, str]:
    """Minimal .env reader (KEY=VALUE, # comments) that never overwrites os.environ."""
    p = Path(path)
    found: dict[str, str] = {}
    if not p.exists():
        return found
    for raw in p.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip().removeprefix("export ").strip()
        value = value.strip().strip('"').strip("'")
        if not key:
            continue
        found[key] = value
        os.environ.setdefault(key, value)
    return found
