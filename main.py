#!/usr/bin/env python3
"""MLBB Undersea Restaurant — autonomous cooking agent.

    python main.py run                 # real session (asks to confirm unless dry_run)
    python main.py run --dry-run        # read-only: decides + logs, never taps
    python main.py run --duration 300
    python main.py doctor               # environment/ADB/preflight checks
    python main.py calibrate            # shortcut to tools/calibrate.py
    python main.py record --seconds 60  # shortcut to tools/record_session.py
    python main.py replay <recording>   # shortcut to tools/replay_session.py

Interactive controls (GUI window focused, or terminal when --no-preview):
    p / SPACE  pause      r  resume      s  stop      ESC / e  EMERGENCY STOP

Safety: unless `runtime.dry_run: false` in config.yaml (or --live), the agent
never sends gestures. It never taps purchase/top-up/confirm buttons, never
roots the device, never modifies game files, never injects memory, and never
touches game network traffic.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from core.action_executor import ActionExecutor, SafetyGuard
from core.action_journal import ActionJournal
from core.adb_controller import AdbController, AdbError
from core.config import load_config, load_env_file
from core.cooking_scheduler import Planner, Scheduler
from core.decision_engine import build_decision_engine
from core.entry_gate import EntryGate
from core.jev_client import JevClient, JevConfig
from core.kitchen_detector import KitchenDetector
from core.layout_profile import LayoutProfile
from core.order_detector import OrderDetector
from core.presentation import overlay_lines
from core.recipe_engine import RecipeBook
from core.recorder import Recorder, prune_recordings
from core.round_clock import RoundClock
from core.screen_capture import AdbCapture, build_capture, frame_image
from core.shop_state import ShopState
from core.state_machine import CookingAgent, State
from core.ticket_guard import TicketGuard
from core.vision_engine import TemplateLibrary, VisionEngine


# --------------------------------------------------------------------- logging
def setup_logging(config) -> tuple[logging.Logger, Path]:
    log_dir = config.resolve_path(config.get("logging.dir"))
    log_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    log_path = log_subdir(log_dir, "session") / f"session-{stamp}.log"
    logger = logging.getLogger("cooking")
    logger.setLevel(getattr(logging, str(config.get("logging.level", "INFO")).upper(), logging.INFO))
    logger.handlers.clear()
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s | %(message)s", "%H:%M:%S")
    fh = logging.FileHandler(log_path, encoding="utf-8")
    fh.setFormatter(fmt)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    logger.addHandler(fh)
    logger.addHandler(sh)
    return logger, log_path


class JsonlLog:
    """Append-only JSONL writer.

    `path` is used verbatim. `new_run=True` truncates it and stamps the session
    start, so a second `play` cannot append a new round onto the previous run's
    events: two runs in one file made a single round look 1169 s long because the
    timestamps of both runs were interleaved.
    """

    def __init__(self, path: Path, new_run: bool = False):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._fh = path.open("w" if new_run else "a", encoding="utf-8")
        if new_run:
            self.write("run_start", {"pid": os.getpid()})

    def write(self, kind: str, payload: dict) -> None:
        self._fh.write(json.dumps({"ts": time.time(), "kind": kind, **payload}, default=str) + "\n")
        self._fh.flush()

    def close(self) -> None:
        self._fh.close()


# Run artefacts live in one subdirectory per kind so a 40-entry `logs/` root
# does not mix three different journals with two reports. The timestamp and pid
# stay in the file name: a date-only name would let two runs on the same day
# truncate each other, which is the exact bug `JsonlLog(new_run=True)` exists to
# prevent.
LOG_SUBDIRS = {
    "session": "sessions",      # human-readable run log
    "events": "runs",           # `main.py run` decision log (events.jsonl)
    "round": "rounds",          # play_round_events-<stamp>-<pid>.jsonl
    "journal": "journals",      # action_journal-<stamp>-<pid>.jsonl
    "report": "reports",        # navigator_report.json / play_report.json
    "labels": "labels",         # serve-verification work items / human labels
}


def log_subdir(log_dir: Path, kind: str) -> Path:
    """Resolve (and create) the per-kind subdirectory under the logging root."""
    sub = log_dir / LOG_SUBDIRS[kind]
    sub.mkdir(parents=True, exist_ok=True)
    return sub


def _build_kitchen_detector(config, logger) -> KitchenDetector | None:
    if not config.get("vision.kitchen_detector", False):
        return None
    raw = config.get("vision.kitchen_baseline_path", "assets/reference/real_session/frame_kitchen_empty.png")
    path = config.resolve_path(raw)
    if path.exists():
        logger.info("kitchen detector: baseline %s", path)
        return KitchenDetector(path)
    logger.warning("kitchen detector enabled but baseline missing: %s", path)
    return None


# ------------------------------------------------------------------ preflight
def preflight(config, logger) -> dict:
    report: dict = {"ok": True, "issues": [], "info": {}}
    adb_path = config.get("device.adb_path", "adb")
    try:
        ctrl = AdbController(serial=config.get("device.serial"), adb_path=adb_path)
        ctrl.ensure_binary()
        info = ctrl.wait_for_device(timeout=10)
        size = ctrl.screen_size()
        report["info"].update({"serial": info.serial, "model": info.model, "size": size})
        logger.info("device %s (%s) %sx%s", info.serial, info.model, *size)
    except Exception as exc:  # noqa: BLE001
        report["ok"] = False
        report["issues"].append(f"ADB: {exc}")

    profile_path = config.resolve_path(config.get("vision.profile_path"))
    if profile_path.exists():
        profile = LayoutProfile.load(profile_path)
        report["info"]["profile"] = profile.to_dict()
        if report["info"].get("size") and profile.base_width and \
                tuple(report["info"]["size"]) != (profile.base_width, profile.base_height):
            report["issues"].append(
                f"profile calibrated at {profile.base_width}x{profile.base_height} but device is "
                f"{report['info']['size'][0]}x{report['info']['size'][1]} (will scale; recalibrate for accuracy)")
        if not profile.rois:
            report["issues"].append("profile has no ROIs")
    else:
        report["issues"].append(f"no layout profile at {profile_path}; run: python main.py calibrate")

    template_dir = config.resolve_path(config.get("vision.template_dir"))
    n_templates = len(list(template_dir.rglob("*.png"))) if template_dir.exists() else 0
    report["info"]["templates"] = n_templates
    if n_templates == 0:
        report["issues"].append("no templates harvested; vision will detect nothing")

    recipes = RecipeBook(config.resolve_path(config.get("recipes.dir"))).load()
    report["info"]["recipes"] = {name: r.validated for name, r in recipes.recipes.items()}
    report["info"]["recipe_errors"] = recipes.errors
    if not recipes.recipes:
        report["issues"].append("no recipes found")
    if not recipes.usable():
        report["issues"].append("no *validated* recipes: scheduler will refuse to cook")

    jev_cfg = JevConfig.from_config(config.section("jev"))
    codiv_conf = jev_cfg.provider_conf(jev_cfg.provider)
    codiv_env = str(codiv_conf.get("api_key_env") or "CODIV_API_KEY")
    report["info"]["capture"] = capture_health(config, report["info"].get("serial"))
    report["info"]["jev"] = {
        "enabled": jev_cfg.enabled,
        "provider": jev_cfg.provider,
        "visual_provider": jev_cfg.visual_provider,
        "codiv_key_present": bool(os.environ.get(codiv_env)),
    }

    if not report["ok"]:
        logger.error("preflight failed: %s", report["issues"])
    return report


# --------------------------------------------------------------------- agent
class Runner:
    def __init__(self, config, args, logger, jsonl: JsonlLog):
        self.config = config
        self.args = args
        self.logger = logger
        self.jsonl = jsonl
        self.thread: threading.Thread | None = None
        self.agent: CookingAgent | None = None
        self.stop_event = threading.Event()
        self.paused = threading.Event()
        self.abort = threading.Event()
        self.error: BaseException | None = None
        self.recorder: Recorder | None = None
        self.last_obs = None
        self.last_frame = None
        self._capture = None

    # ----------------------------------------------------------- build
    def _build_capture(self, controller, profile, serial: str | None):
        """Build the configured capture provider and log what was chosen.

        `capture.backend` defaults to `adb`, so an existing config keeps the
        previous behaviour. `scrcpy` is opt-in and needs the calibrated frame
        size (the profile's base size), because a downscaled frame would put
        every tap in the wrong coordinate space.
        """
        cfg = self.config
        backend = str(cfg.get("capture.backend") or "adb").lower()
        size = (int(profile.base_width or 0), int(profile.base_height or 0))
        try:
            capture = build_capture(cfg, controller=controller,
                                    expected_size=size, serial=serial)
        except (ValueError, RuntimeError) as exc:
            raise SystemExit(f"capture backend {backend!r} unusable: {exc}")
        self.logger.info("capture backend: %s (%s)", backend,
                         getattr(capture, "name", backend))
        self.jsonl.write("capture_backend", {
            "configured": backend,
            "provider": getattr(capture, "name", backend),
            "frame_size": list(size),
            "async": bool(cfg.get("capture.async_capture", False)),
            "fallback": bool(cfg.get("capture.fallback.enabled", False)),
        })
        if hasattr(capture, "start"):
            capture.start()
        self._capture = capture
        return capture

    def _stop_capture(self) -> None:
        """Stop the capture provider once, and report the fallback state if any.

        A scrcpy stream owns two child processes; failing to stop them leaves a
        zombie decoder and a stuck adb forward in a long-lived session. Repeated
        calls are safe (every provider's `stop()` is idempotent).
        """
        capture = getattr(self, "_capture", None)
        if capture is None:
            return
        switches = getattr(capture, "switches", 0)
        using = getattr(capture, "using", None)
        if switches:
            self.logger.warning("capture provider fell back to %s (%d switch(es)): %s",
                                using, switches, getattr(capture, "last_error", ""))
            self.jsonl.write("capture_fallback", {"using": using,
                                                  "switches": switches,
                                                  "error": getattr(capture, "last_error", "")})
        try:
            if hasattr(capture, "stop"):
                capture.stop()
        except Exception as exc:  # noqa: BLE001 - cleanup must not mask the result
            self.logger.warning("capture stop failed: %s", exc)
        finally:
            self._capture = None

    def build(self) -> CookingAgent:
        cfg = self.config
        adb_kwargs = {
            "serial": cfg.get("device.serial"),
            "adb_path": cfg.get("device.adb_path", "adb"),
            "dry_run": bool(cfg.get("runtime.dry_run", True)),
        }
        controller = AdbController(**adb_kwargs)
        try:
            info = controller.wait_for_device(timeout=8)
            self.logger.info("ADB device: %s (%s)", info.serial, info.model)
            self.jsonl.write("device", {"serial": info.serial, "model": info.model,
                                        "size": list(controller.screen_size())})
        except AdbError as exc:
            raise SystemExit(f"ADB not ready: {exc}")

        profile_path = cfg.resolve_path(cfg.get("vision.profile_path"))
        if profile_path.exists():
            profile = LayoutProfile.load(profile_path)
        else:
            self.logger.warning("no profile at %s — using full-frame ROIs (run: python main.py calibrate)",
                                profile_path)
            profile = LayoutProfile()

        library = TemplateLibrary(cfg.resolve_path(cfg.get("vision.template_dir")),
                                  defaults=cfg.section("vision"))
        if len(library) == 0:
            self.logger.warning("no templates; detections will be empty. Harvest them via calibrate.")
        engine = VisionEngine(library, cfg.section("vision"))
        kitchen_detector = _build_kitchen_detector(cfg, self.logger)
        detector = OrderDetector(engine, profile, cfg.section("vision"),
                                 kitchen_detector=kitchen_detector)

        recipes = RecipeBook(cfg.resolve_path(cfg.get("recipes.dir"))).load()
        for name, err in recipes.errors.items():
            self.logger.warning("recipe %s invalid: %s", name, err)
        usable = recipes.usable()
        self.logger.info("recipes: %d loaded, %d validated → %s", len(recipes),
                         len(usable), [r.name for r in usable])
        scheduler = Scheduler(Planner(recipes, cfg.section("scheduling"), require_validated=True))

        capture = self._build_capture(controller, profile, info.serial)
        guard = SafetyGuard(profile, cfg.section("safety"),
                            dry_run=bool(cfg.get("runtime.dry_run", True)))
        executor = ActionExecutor(controller, capture, profile, guard=guard,
                                  config=cfg.section("runtime"),
                                  anchors=self._anchors(profile))
        executor.tap_log_writer = lambda rec: self.jsonl.write("tap", rec)

        jev_cfg = JevConfig.from_config(cfg.section("jev"))
        client = None
        if jev_cfg.enabled:
            client = JevClient(jev_cfg)
            key_conf = jev_cfg.provider_conf()
            if not client._api_key(jev_cfg.provider, key_conf):
                self.logger.warning("Jev enabled but no API key (env %s); calls will fail and "
                                    "fall back to the deterministic scheduler",
                                    key_conf.get("api_key_env"))
        decision = build_decision_engine(cfg.data, client=client, recipes=recipes)

        shop_state = None
        shop_path = cfg.resolve_path(cfg.get("shop.state_path", "logs/shop_state.json"))
        if cfg.get("shop.enabled", True):
            shop_state = ShopState.load(shop_path)
            self.logger.info("shop state: %s (verified fields: %s)",
                             shop_path, sorted(k for k, v in shop_state.as_dict().items()
                                               if isinstance(v, dict) and v))

        rec_dir = cfg.resolve_path(cfg.get("capture.recording_dir"))
        if self.args.record:
            self.recorder = Recorder(rec_dir, config_fingerprint=cfg.fingerprint(),
                                     device={"serial": info.serial, "model": info.model})
            self.logger.info("recording frames -> %s", self.recorder.dir)

        entry_gate = None
        if cfg.get("runtime.entry_gate", True) and len(library):
            entry_gate = EntryGate(engine, controller, capture,
                                   config={
                                       **cfg.section("runtime"),
                                       "entry_templates": cfg.get("runtime.entry_templates"),
                                       "entry_threshold": cfg.get("runtime.entry_threshold", 0.85),
                                       "forbidden_check": lambda x, y, w, h: bool(
                                           profile.forbidden and profile.is_forbidden(x, y, w, h)),
                                   },
                                   logger=lambda k, e: self.logger.info("ENTRY %s", e),
                                   ticket_reader=TicketGuard(adb=controller).read_entry_affordable)
            self.logger.info("entry gate armed with templates: %s",
                             cfg.get("runtime.entry_templates"))

        agent = CookingAgent(
            capture, detector, scheduler, executor, cfg.section("runtime"),
            logger=self._on_agent_log, decision_engine=decision,
            preview_writer=self._on_frame, entry_gate=entry_gate,
            shop_state=shop_state,
        )
        return agent

    @staticmethod
    def _anchors(profile: LayoutProfile) -> dict:
        anchors = {}
        for name, box in profile.anchors.items():
            anchors[name] = box.center
        return anchors

    # ---------------------------------------------------------- callbacks
    def _on_agent_log(self, kind: str, extra: dict) -> None:
        if kind == "action":
            res = extra.get("result", {})
            act = res.get("action", {})
            self.logger.info("ACTION %s %s ok=%s %s", act.get("type"), act.get("station") or
                             act.get("customer") or act.get("item") or "", res.get("ok"),
                             res.get("error", ""))
        elif kind == "state":
            pass
        elif kind in {"error", "guard"}:
            self.logger.error("%s: %s", kind, extra)
        else:
            self.logger.debug("%s %s", kind, extra)
        self.jsonl.write(kind, extra)

    def _on_frame(self, frame, obs) -> None:
        self.last_frame = frame
        self.last_obs = obs
        if self.recorder is not None:
            self.recorder.add_frame(frame, obs.as_dict())
        self.jsonl.write("observe", obs.as_dict())

    # ------------------------------------------------------------- controls
    def pause(self) -> None:
        if self.agent:
            self.agent.pause()
            self.paused.set()

    def resume(self) -> None:
        if self.agent:
            self.agent.resume()
            self.paused.clear()

    def stop(self) -> None:
        self.stop_event.set()
        if self.agent:
            self.agent.stop()

    def emergency_stop(self) -> None:
        self.logger.error("EMERGENCY STOP")
        self.abort.set()
        self.stop_event.set()
        if self.agent:
            self.agent.emergency_stop()

    # ----------------------------------------------------------------- run
    def run(self) -> int:
        self.agent = self.build()
        agent = self.agent
        duration = float(self.args.duration or self.config.get("runtime.session_seconds", 300))
        agent.session_seconds = duration
        self.logger.info("starting session: dry_run=%s duration=%.0fs tick=%.2fs profile=%s",
                         self.config.get("runtime.dry_run"), duration, agent.tick,
                         self.config.get("vision.profile_path"))
        signal.signal(signal.SIGINT, lambda *_: self.emergency_stop())
        signal.signal(signal.SIGTERM, lambda *_: self.emergency_stop())
        if self.args.headless:
            return self._run_headless(duration)
        return self._run_with_preview(duration)

    def _run_headless(self, duration: float) -> int:
        self.agent.start()
        deadline = time.monotonic() + duration
        while not self.stop_event.is_set() and time.monotonic() < deadline:
            if self.abort.is_set():
                break
            self.agent.step()
            time.sleep(max(0.0, self.agent.tick))
        return self._finish()

    def _run_with_preview(self, duration: float) -> int:
        import cv2

        win = "MLBB Cooking Agent — live"
        try:
            cv2.namedWindow(win, cv2.WINDOW_NORMAL)
        except cv2.error as exc:
            # `opencv-python-headless` has no GUI backend, and `namedWindow` raises
            # rather than degrading — which killed a run at startup, before any tap.
            # Falling back to the headless loop keeps the round alive and tells the
            # operator how to actually watch, instead of aborting a live session on a
            # display detail.
            print(f"preview unavailable ({str(exc).splitlines()[0][:80]}…)")
            print("running headless. To watch, mirror the phone separately:")
            print(f"  scrcpy --no-audio --max-fps 30")
            return self._run_headless(duration)
        self.agent.start()
        deadline = time.monotonic() + duration
        while not self.stop_event.is_set() and time.monotonic() < deadline:
            if self.abort.is_set():
                break
            self.agent.step()
            if self.last_frame is not None:
                # frame_image(): a streaming provider has no PNG bytes.
                img = frame_image(self.last_frame)
                if img is not None:
                    lines = overlay_lines(self.last_obs)
                    decision = self.agent.decision_engine.last_trace.as_dict() \
                        if self.agent.decision_engine else None
                    if decision:
                        lines.append(f"decide: {decision['source']} "
                                     f"{(decision.get('jev') or {}).get('choice', '')}")
                    for i, text in enumerate(lines):
                        cv2.putText(img, text, (8, 18 + i * 15), cv2.FONT_HERSHEY_SIMPLEX,
                                    0.42, (0, 255, 200), 1, cv2.LINE_AA)
                    cv2.imshow(win, img)
            key = cv2.waitKey(1) & 0xFF
            if key in (ord("p"), 32):
                self.pause() if not self.agent._paused else self.resume()
            elif key == ord("r"):
                self.resume()
            elif key == ord("s"):
                self.stop()
            elif key in (27, ord("e")):
                self.emergency_stop()
            time.sleep(max(0.0, self.agent.tick))
        cv2.destroyAllWindows()
        return self._finish()

    def _finish(self) -> int:
        agent = self.agent
        assert agent is not None
        # Stop the provider before summarising: a live scrcpy stream owns child
        # processes and must be reaped even when the session ended in ERROR.
        self._stop_capture()
        summary = agent.summary()
        self.jsonl.write("summary", summary)
        if self.recorder is not None:
            path = self.recorder.close()
            self.logger.info("recording saved: %s", path)
            prune_recordings(self.config.resolve_path(self.config.get("capture.recording_dir")), keep=10)
        if self.config.get("logging.screenshot_on_error"):
            err_dir = self.config.resolve_path(self.config.get("logging.dir")) / "errors"
            err_dir.mkdir(parents=True, exist_ok=True)
            if agent.metrics["failed_actions"] > 0 and self.last_frame is not None:
                (err_dir / f"fail-{time.strftime('%H%M%S')}.png").write_bytes(self.last_frame.png)
        self.logger.info("session end: %s", json.dumps(summary["metrics"]))
        self.logger.info("states: %s", summary["transitions"][-5:])
        return 0 if agent.state != State.ERROR else 1


# ----------------------------------------------------------------------- CLI
def capture_health(config, serial: str | None = None) -> dict:
    """Report which capture providers this machine can actually run.

    A provider that is installed but cannot be *proven* usable is reported with
    the reason, so `doctor` distinguishes "not installed" from "installed but
    untested". It never starts a stream: `doctor` must stay free and passive.
    """
    import shutil

    backend = str(config.get("capture.backend") or "adb").lower()
    scrcpy_bin = shutil.which(str(config.get("capture.scrcpy_path") or "scrcpy"))
    ffmpeg_bin = shutil.which(str(config.get("capture.scrcpy.ffmpeg_path") or "ffmpeg"))
    adb_bin = shutil.which(str(config.get("device.adb_path") or "adb"))
    profile = None
    path = config.get("vision.profile_path")
    if path:
        try:
            profile = LayoutProfile.load(config.resolve_path(path))
        except Exception:
            profile = None
    frame_size = None
    if profile is not None and profile.base_width and profile.base_height:
        frame_size = [int(profile.base_width), int(profile.base_height)]

    problems: list[str] = []
    if backend == "scrcpy":
        if not scrcpy_bin:
            problems.append(f"scrcpy not on PATH ({config.get('capture.scrcpy_path')})")
        if not ffmpeg_bin:
            problems.append("ffmpeg not on PATH (Arch: sudo pacman -S ffmpeg)")
        if not serial:
            problems.append("no device serial; scrcpy needs an attached device")
        if not frame_size:
            problems.append("no calibrated profile size; refusing to guess the frame size")
    elif backend in {"adb", "adb_raw", "adb_png"}:
        if not adb_bin:
            problems.append(f"adb not on PATH ({config.get('device.adb_path', 'adb')})")
    else:
        problems.append(f"unknown capture.backend {backend!r}")

    return {
        "configured": backend,
        "adb": adb_bin,
        "scrcpy": scrcpy_bin,
        "ffmpeg": ffmpeg_bin,
        "frame_size": frame_size,
        "async_capture": bool(config.get("capture.async_capture", False)),
        "fallback": bool(config.get("capture.fallback.enabled", False)),
        # `max_frame_age_seconds` is a SECONDS value; the old key said `_ms` and
        # reported 0.75, which reads as 0.75 ms (1 ms) instead of 750 ms. A
        # safety threshold must not be mislabelled in the report a human reads.
        "freshness_max_age_seconds": config.get("capture.buffer.max_frame_age_seconds"),
        "usable": not problems,
        "problems": problems,
    }


def cmd_doctor(config, logger) -> int:
    report = preflight(config, logger)
    print(json.dumps(report, indent=2, default=str))
    ok = report["ok"] and not [i for i in report["issues"] if "no *validated*" not in i
                               and "no recipes" not in i]
    return 0 if ok else 1


def cmd_journal(config, args, logger) -> int:
    """Inspect and reconcile action journals from earlier runs.

    This is the operator half of the durability contract: the journal can prove a
    gesture may have been sent, but only a human looking at the game can say
    whether a round actually started. `--reconcile` therefore requires an explicit
    `--observed` verdict and refuses without one.
    """
    from core.journal_recovery import find_action, scan_journals

    journal_dir = log_subdir(config.resolve_path(config.get("logging.dir")), "journal")
    if args.reconcile:
        path = find_action(journal_dir, args.reconcile)
        if path is None:
            print(f"no unresolved action {args.reconcile!r} in {journal_dir}")
            return 1
        if args.observed is None:
            print("refusing to reconcile without --observed.")
            print("Look at the game screen first, then say what you see:")
            print("  --observed round_started   the tap landed and a round is running")
            print("  --observed no_round        no round started; the ticket was not spent")
            return 2
        observed = args.observed == "round_started"
        result = ActionJournal(path).reconcile(args.reconcile, observed=observed,
                                               reason=args.reason or "")
        print(json.dumps(result, indent=2, default=str))
        return 0 if result.get("resolved") else 1

    verdict = scan_journals(journal_dir)
    print(json.dumps(verdict.summary(), indent=2, default=str))
    if args.list and (verdict.blocking or verdict.advisory):
        print()
        for entry in verdict.blocking:
            print(f"BLOCKING  {entry.get('action_id')}  {entry.get('action_type')}  "
                  f"outcome={entry.get('outcome')}  journal={entry.get('journal')}")
        for entry in verdict.advisory:
            print(f"advisory  {entry.get('action_id')}  {entry.get('action_type')}  "
                  f"outcome={entry.get('outcome')}")
    return 0 if verdict.ok else 1


def cmd_run(config, args, logger) -> int:
    live = bool(getattr(args, "live", False))
    dry_run = bool(config.get("runtime.dry_run", True)) and not live
    if not dry_run and not args.yes:
        print("LIVE MODE: this will send real taps to your phone.")
        print("Run inside the Undersea Restaurant minigame, phone unlocked, scrcpy open.")
        if input("type 'yes' to continue: ").strip().lower() != "yes":
            print("aborted")
            return 1
    # Same gate as `play`: this command constructs an ActionExecutor and can send
    # taps, so an unreconciled irreversible gesture from an earlier run must stop it
    # before anything is dispatched. It used to run without this check.
    blocked = _journal_gate(config, dry_run)
    if blocked is not None:
        return blocked
    # Push the resolved mode into the config the Runner reads. This used to be
    # `if dry_run and args.live: ...`, which can never be true: `dry_run` is already
    # False whenever `--live` was passed, so the override was dead code and
    # `main.py run --live` silently started a DRY session while the log looked like a
    # live attempt. Failing safe, but the flag lied — an operator would conclude the
    # bot "does not work" when it had simply never tapped.
    config = config.with_overrides({"runtime": {"dry_run": dry_run}})
    jsonl = JsonlLog(log_subdir(config.resolve_path(config.get("logging.dir")), "events")
                     / "events.jsonl", new_run=True)
    runner = Runner(config, args, logger, jsonl)
    try:
        code = runner.run()
    except SystemExit as exc:
        print(exc)
        return 2
    except KeyboardInterrupt:
        runner.emergency_stop()
        print("interrupted — emergency stop")
        code = 130
    finally:
        jsonl.close()
    return code


def _configured_capture(config, controller, profile, serial: str | None, logger):
    """Build the capture provider named by `capture.backend` for any command.

    `cmd_navigate` and `cmd_play` each hardcoded `AdbCapture`, so setting
    `capture.backend: scrcpy` changed nothing for them — the navigator silently
    ran on ADB screenshots (1612x720) while the operator believed the stream was
    in use. Both now go through this one helper so the configured backend is
    honoured everywhere, and the choice is logged so a run's evidence says which
    provider actually produced its frames.
    """
    backend = str(config.get("capture.backend") or "adb").lower()
    size = (int(profile.base_width or 0), int(profile.base_height or 0))
    capture = build_capture(config, controller=controller,
                            expected_size=size, serial=serial)
    logger.info("capture backend: %s (%s) frame_size=%s", backend,
                getattr(capture, "name", backend), size)
    if hasattr(capture, "start"):
        capture.start()
    return capture


def cmd_navigate(config, args, logger) -> int:
    """Drive MLBB to the Undersea entry screen from real screenshots."""
    from core.game_navigator import build_navigator
    from core.vision_engine import TemplateLibrary, VisionEngine

    dry_run = bool(config.get("runtime.dry_run", True)) and not args.live
    if not dry_run and not args.yes:
        print("LIVE NAVIGATION: this will send real taps to your phone.")
        print("It navigates the MLBB lobby and the Event page only.")
        print("It does NOT tap 'Mulai' / start a round unless --tap-mulai is also given.")
        if input("type 'yes' to continue: ").strip().lower() != "yes":
            print("aborted")
            return 1

    controller = AdbController(serial=config.get("device.serial"),
                               adb_path=config.get("device.adb_path", "adb"),
                               dry_run=dry_run)
    info = controller.wait_for_device(timeout=10)
    logger.info("ADB device: %s (%s)", info.serial, info.model)
    profile_path = config.resolve_path(config.get("vision.profile_path"))
    profile = LayoutProfile.load(profile_path) if profile_path.exists() else LayoutProfile()
    capture = _configured_capture(config, controller, profile, info.serial, logger)
    library = TemplateLibrary(config.resolve_path(config.get("vision.template_dir")),
                              defaults=config.section("vision"))
    engine = VisionEngine(library, config.section("vision"))

    nav_cfg = dict(config.section("navigator"))
    nav_cfg["dry_run"] = dry_run
    nav_cfg["allow_ticket_spend"] = bool(args.tap_mulai)

    jev_cfg = JevConfig.from_config(config.section("jev"))
    visual_advisor = None
    if jev_cfg.enabled and not getattr(args, "no_jev", False):
        visual_advisor = JevClient(jev_cfg)

    from core.ticket_guard import TicketGuard
    ticket_guard = TicketGuard(adb=controller)
    nav = build_navigator(config, controller, capture, engine, logger=logger,
                          dry_run=dry_run, visual_advisor=visual_advisor,
                          ticket_reader=ticket_guard.read_entry_affordable)
    nav.allow_ticket_spend = bool(args.tap_mulai)
    if args.max_steps:
        nav.max_steps = args.max_steps

    # Report the ticket count we can actually read *before* touching anything.
    try:
        reading = ticket_guard.read_ticket()
        logger.info("ticket before: known=%s count=%s conf=%.3f source=%s",
                    reading.known, reading.count, reading.confidence, reading.source)
    except Exception as exc:  # noqa: BLE001 - observation only
        logger.warning("ticket read before failed: %s", exc)

    try:
        result = nav.run()
    except KeyboardInterrupt:
        nav.emergency_stop()
        print("interrupted — emergency stop")
        return 130

    report = result.as_dict()
    report["device"] = {"serial": info.serial, "model": info.model}
    print(json.dumps(report, indent=2, default=str))
    log_dir = config.resolve_path(config.get("logging.dir"))
    report_dir = log_subdir(log_dir, "report")
    (report_dir / "navigator_report.json").write_text(json.dumps(report, indent=2, default=str),
                                                      encoding="utf-8")
    logger.info("navigator: status=%s final=%s", result.status, result.final_state)
    return 0 if result.status in {"entry_ready", "reached"} else 1


def cmd_jev_check(config, args, logger) -> int:
    """Check Codiv Jev configuration and optional live connectivity (zero secrets printed)."""
    jev_cfg = JevConfig.from_config(config.section("jev"))
    providers = [args.provider] if getattr(args, "provider", None) else ["codiv", "codiv-visual"]
    results = []
    for prov in providers:
        # Fresh client per provider so consecutive pings never hit shared rate cooldown.
        client = JevClient(jev_cfg)
        results.append(client.healthcheck(provider=prov, ping=bool(args.ping)))
    report = {
        "enabled": jev_cfg.enabled,
        "default_provider": jev_cfg.provider,
        "visual_provider": jev_cfg.visual_provider,
        "providers": results,
    }
    print(json.dumps(report, indent=2, default=str))
    all_keys = all(bool(r.get("api_key_present")) for r in results)
    if args.ping:
        all_pings = all(bool((r.get("ping") or {}).get("ok")) for r in results)
        return 0 if (all_keys and all_pings) else 1
    return 0 if all_keys else 1


def _journal_gate(config, dry_run: bool) -> int | None:
    """Reconcile earlier journals before any command that can dispatch a gesture.

    Returns `None` when the caller may proceed, or an exit code when it must not.
    Exit 3 means "an irreversible gesture from an earlier run may already have
    reached the game, and nobody has looked since".

    Every command that constructs an `ActionExecutor` must call this. It was first
    wired into `cmd_play` only, which left `cmd_run --live` able to send taps with
    an unreconciled `TAP_MULAI` on disk — the exact failure the journal exists to
    prevent. Centralising it here means a future entry point gets the gate by
    construction rather than by remembering.
    """
    from core.journal_recovery import scan_journals

    verdict = scan_journals(
        log_subdir(config.resolve_path(config.get("logging.dir")), "journal"))
    if not verdict.ok:
        print(verdict.describe())
        if not dry_run:
            print("refusing to start a live session with an unreconciled "
                  "irreversible gesture from an earlier run")
            return 3
        print("(dry run: continuing, nothing will be dispatched)")
    elif verdict.advisory:
        print(verdict.describe())
    return None


def cmd_play(config, args, logger) -> int:
    """Orchestrate navigation -> ticket check -> round -> Tagihan confirm -> repeat."""
    from core.game_navigator import build_navigator
    from core.screen_capture import decode_png
    from core.session_orchestrator import SessionOrchestrator

    dry_run = bool(getattr(args, "dry_run", False)) or (
        bool(config.get("runtime.dry_run", True)) and not bool(args.live)
    )

    # Preflight reconciliation, BEFORE navigating and before any ticket is spent.
    blocked = _journal_gate(config, dry_run)
    if blocked is not None:
        return blocked

    if not dry_run and not args.yes:
        print("LIVE PLAY: this will navigate, check HUD tickets, and play rounds on your phone.")
        if input("type 'yes' to continue: ").strip().lower() != "yes":
            print("aborted")
            return 1
    if not dry_run:
        config = config.with_overrides({"runtime": {"dry_run": False}})
    else:
        config = config.with_overrides({"runtime": {"dry_run": True}})

    controller = AdbController(serial=config.get("device.serial"),
                               adb_path=config.get("device.adb_path", "adb"),
                               dry_run=dry_run)
    try:
        info = controller.wait_for_device(timeout=10)
    except AdbError as exc:
        print(f"ADB not ready: {exc}")
        return 2
    logger.info("ADB device: %s (%s)", info.serial, info.model)

    profile_path = config.resolve_path(config.get("vision.profile_path"))
    profile = LayoutProfile.load(profile_path) if profile_path.exists() else LayoutProfile()
    library = TemplateLibrary(config.resolve_path(config.get("vision.template_dir")),
                              defaults=config.section("vision"))
    engine = VisionEngine(library, config.section("vision"))
    kitchen_detector = _build_kitchen_detector(config, logger)
    detector = OrderDetector(engine, profile, config.section("vision"),
                             kitchen_detector=kitchen_detector)

    log_dir = config.resolve_path(config.get("logging.dir"))
    log_dir.mkdir(parents=True, exist_ok=True)
    # One file per run: appending let two runs interleave and made a single
    # round appear far longer than it was. The pid+suffix keeps two runs started
    # in the same second from truncating each other's file.
    stamp = time.strftime("%Y%m%d-%H%M%S")
    run_id = f"{stamp}-{os.getpid()}"
    round_dir = log_subdir(log_dir, "round")
    run_path = round_dir / f"play_round_events-{run_id}.jsonl"
    bump = 1
    while run_path.exists():
        bump += 1
        run_path = round_dir / f"play_round_events-{run_id}-{bump}.jsonl"
    round_jsonl = JsonlLog(run_path, new_run=True)
    round_log_paths: list[Path] = []
    active_round_jsonl: JsonlLog | None = None
    active_round_number = 0

    def write_round_event(kind: str, payload: dict) -> None:
        event = {**payload, "round": active_round_number}
        round_jsonl.write(kind, event)
        if active_round_jsonl is not None:
            active_round_jsonl.write(kind, event)

    recipes = RecipeBook(config.resolve_path(config.get("recipes.dir"))).load()
    usable = recipes.usable()
    capture = _configured_capture(config, controller, profile, info.serial, logger)
    guard = SafetyGuard(profile, config.section("safety"), dry_run=dry_run)
    # Durable pre-dispatch journal: a crash after an irreversible gesture must
    # leave evidence that the input may have been sent, instead of the round
    # being unaccountable from the run's own artifacts.
    journal = ActionJournal(log_subdir(log_dir, "journal") / f"action_journal-{run_id}.jsonl")
    executor = ActionExecutor(controller, capture, profile, guard=guard,
                              config=config.section("runtime"),
                              anchors=Runner._anchors(profile),
                              journal=journal)
    executor.tap_log_writer = lambda rec: write_round_event("tap", rec)

    shop_state = None
    if config.get("shop.enabled", True):
        shop_state = ShopState.load(config.resolve_path(config.get("shop.state_path", "logs/shop_state.json")))

    jev_cfg = JevConfig.from_config(config.section("jev"))
    use_jev = jev_cfg.enabled and not getattr(args, "no_jev", False)
    jev_client = JevClient(jev_cfg) if use_jev else None
    if use_jev:
        decision = build_decision_engine(config.data, client=jev_client, recipes=recipes)
    else:
        decision = build_decision_engine(
            {**config.data, "jev": {**config.section("jev"), "enabled": False}},
            recipes=recipes,
        )

    ticket_guard = TicketGuard(adb=controller)
    nav = build_navigator(config, controller, capture, engine, logger=logger,
                          dry_run=dry_run, visual_advisor=jev_client,
                          ticket_reader=ticket_guard.read_entry_affordable,
                          # The navigator issues TAP_MULAI and CONFIRM_ROUND_END itself,
                          # so it needs the same durable journal the executor uses. On the
                          # first live round those two gestures spent the ticket and were
                          # the only ones missing from the journal.
                          journal=journal)
    # Spending a ticket is a separate, explicit authorisation from going live. The flag
    # is threaded into the navigator here because nothing in cmd_play set it before, so
    # `play --live` could navigate but never start a round.
    nav.allow_ticket_spend = bool(getattr(args, "tap_mulai", False)) and not dry_run
    if nav.allow_ticket_spend:
        logger.info("ticket spend AUTHORISED: navigator may tap Mulai "
                    "(max_rounds=%s)", getattr(args, "max_rounds", 1))
    elif not dry_run:
        logger.info("ticket spend NOT authorised: navigation only, no Mulai tap "
                    "(pass --tap-mulai to allow it)")

    orch_box: list[SessionOrchestrator] = []

    def _on_round_log(kind: str, extra: dict) -> None:
        write_round_event(kind, extra)
        if kind == "action":
            res = extra.get("result", {})
            act = res.get("action", {})
            logger.info("ROUND ACTION %s item=%s target=%s ok=%s %s",
                        act.get("type"), act.get("item"),
                        act.get("customer") or act.get("station") or "",
                        res.get("ok"), res.get("error", ""))
        elif kind in {"serve_verify", "guard", "error", "recover"}:
            logger.info("ROUND %s %s", kind.upper(), extra)
        else:
            logger.debug("ROUND %s %s", kind, extra)

    def round_runner() -> dict:
        nonlocal active_round_jsonl, active_round_number
        active_round_number = len(round_log_paths) + 1
        round_path = round_dir / f"play_round_events-{run_id}-round-{active_round_number}.jsonl"
        active_round_jsonl = JsonlLog(round_path, new_run=True)
        round_log_paths.append(round_path)
        write_round_event("round_start", {"round": active_round_number})
        detector._customer_ids.clear()
        detector.reset_stations()
        detector.tracker.reset()
        round_scheduler = Scheduler(Planner(recipes, config.section("scheduling"), require_validated=True))
        round_dur = float(getattr(args, "round_seconds", None) or 180.0)
        agent_cfg = dict(config.section("runtime"))
        agent_cfg["dry_run"] = dry_run
        agent = CookingAgent(
            capture, detector, round_scheduler, executor, agent_cfg,
            logger=_on_round_log,
            decision_engine=decision, entry_gate=None, shop_state=shop_state,
        )
        # The measured round clock reads the game's own banner bar. The configured
        # length only supplies the seconds-per-fraction scale, so a wrong guess
        # cannot stop cooking (see core/round_clock.py).
        agent.round_clock = RoundClock(
            round_seconds=agent.default_round_seconds,
            started_at=agent.clock.now(),
            clock_now=agent.clock.now(),
        )
        agent.session_seconds = round_dur
        agent.start()
        deadline = time.monotonic() + round_dur
        clock_log_every = 1.0
        next_clock_log = 0.0
        while (not (orch_box and orch_box[0]._stop)
               and agent.state not in {State.STOPPED, State.DONE, State.ERROR}
               and time.monotonic() < deadline):
            tick_t0 = time.monotonic()
            agent.step()
            # Per-tick observability: the clock sample and the decision it produced
            # are what make a "why did cooking stop" question answerable offline.
            sample = getattr(agent, "_clock_sample", None)
            if sample is not None and tick_t0 >= next_clock_log:
                next_clock_log = tick_t0 + clock_log_every
                write_round_event("clock", {
                    "state": sample.state.value,
                    "remaining": (None if sample.remaining is None
                                  else round(sample.remaining, 2)),
                    "fraction": sample.fraction,
                    "confidence": round(sample.confidence, 3),
                    "source": sample.source,
                    "frame": agent.metrics.get("frames"),
                })
            if decision is not None and decision.last_source in {"jev", "fallback"}:
                trace = decision.last_trace.as_dict()
                write_round_event("jev", trace)
                logger.info("ROUND JEV %s (%s) reason=%s",
                            trace.get("source"), trace.get("ambiguity"),
                            trace.get("fallback_reason") or (trace.get("jev") or {}).get("choice"))
            if agent.frame is not None:
                try:
                    img = frame_image(agent.frame)
                    if nav._read_signal(img, "nav:round_confirm").passed:
                        capture_dir = (log_dir / "capture" / f"play-{run_id}"
                                       / f"round-{active_round_number}")
                        end_shot = capture_dir / "play_round_end.png"
                        end_shot.parent.mkdir(parents=True, exist_ok=True)
                        # as_png() encodes from bgr once when the provider
                        # delivered pixels instead of bytes.
                        end_shot.write_bytes(agent.frame.as_png())
                        # Positive round-end observation: the only signal allowed
                        # to make the clock report a measured 0.0.
                        if agent.round_clock is not None:
                            agent.round_clock.observe(
                                img, now=agent.clock.now(),
                                round_end_confirmed=True)
                        # The game's own tally, for counter reconciliation. The
                        # values are not machine-readable at this glyph size, so
                        # the reading records the panel geometry and stays None;
                        # a crop is saved for a human to transcribe.
                        try:
                            from core.score_reader import crop_value, read_results_panel

                            score = read_results_panel(img)
                            write_round_event("score_panel", score.as_dict())
                            served_row = score.rows.get("items_served")
                            shot = crop_value(img, served_row) if served_row else None
                            if shot is not None:
                                from core.screen_capture import encode_png

                                score_crop = capture_dir / "play_round_score.png"
                                score_crop.parent.mkdir(parents=True, exist_ok=True)
                                score_crop.write_bytes(encode_png(shot))
                                write_round_event("score_crop_saved",
                                                  {"path": str(score_crop)})
                        except Exception as exc:  # noqa: BLE001
                            write_round_event("score_panel", {"error": str(exc)})
                        write_round_event("round_end_saved", {"path": str(end_shot)})
                        agent.stop()
                        break
                except Exception:  # noqa: BLE001
                    pass
            time.sleep(max(0.0, agent.tick))
        summary = agent.summary()
        # Reconcile from this round's event stream, not the run-wide stream, so
        # each round summary contains counters for that round only.
        try:
            from core.counter_reconcile import CounterReconciler

            with round_path.open(encoding="utf-8") as fh:
                recon = CounterReconciler()
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    recon.on_event(rec.get("kind", ""), rec)
            summary["counters"] = recon.reconcile(game_items_served=None)
        except Exception as exc:  # noqa: BLE001 - reporting must never break a round
            summary["counters"] = {"error": str(exc)}
        summary["round_log_path"] = str(round_path)
        write_round_event("round_summary", summary)
        logger.info("ROUND %d LOG %s", active_round_number, round_path)
        active_round_jsonl.close()
        active_round_jsonl = None
        return summary

    orch = SessionOrchestrator(
        nav,
        ticket_reader=ticket_guard.read_entry_affordable,
        round_runner=round_runner,
        validated_recipe_count=len(usable),
        dry_run=dry_run,
        max_rounds=int(getattr(args, "max_rounds", 1) or 1),
        until_empty=bool(getattr(args, "until_empty", False)),
        allow_ticket_spend=bool(getattr(args, "tap_mulai", False)),
        jev_enabled=use_jev,
        jev_provider=jev_cfg.provider if use_jev else "",
        logger=logger,
    )
    orch_box.append(orch)
    signal.signal(signal.SIGINT, lambda *_: orch.emergency_stop())
    signal.signal(signal.SIGTERM, lambda *_: orch.emergency_stop())

    try:
        res = orch.run()
    except KeyboardInterrupt:
        orch.emergency_stop()
        print("interrupted — emergency stop")
        return 130
    finally:
        if active_round_jsonl is not None:
            active_round_jsonl.close()
        round_jsonl.close()
        # Release the journal descriptor too. Every intent was fsync'd on write,
        # so nothing is lost by closing; leaving it open would leak one fd per run.
        journal.close()

    report = res.as_dict()
    report["device"] = {"serial": info.serial, "model": info.model}
    (log_subdir(log_dir, "report") / "play_report.json").write_text(
        json.dumps(report, indent=2, default=str), encoding="utf-8")
    print(json.dumps(report, indent=2, default=str))
    logger.info("play: status=%s rounds=%d", res.status, res.rounds_played)
    return 0 if res.status in {"dry_run", "entry_ready", "completed_no_tickets",
                               "completed_max_rounds", "no_tickets"} else 1


def cmd_forward(config, args, logger) -> int:
    import subprocess

    scrcpy = config.get("capture.scrcpy_path", "scrcpy")
    cmd = [scrcpy]
    if config.get("device.serial") and config.get("device.serial") != "0":
        cmd += ["-s", str(config.get("device.serial"))]
    print("running:", " ".join(cmd))
    return subprocess.call(cmd)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="MLBB Undersea Restaurant cooking agent")
    ap.add_argument("--config", default=str(ROOT / "config.yaml"))
    ap.add_argument("--env", default=str(ROOT / ".env"))
    sub = ap.add_subparsers(dest="cmd")

    run = sub.add_parser("run", help="run a session")
    run.add_argument("--duration", type=float, default=None)
    run.add_argument("--dry-run", action="store_true", help="(default) decide but never tap")
    run.add_argument("--live", action="store_true", help="send real taps")
    run.add_argument("--yes", action="store_true", help="skip live-mode confirmation")
    run.add_argument("--headless", action="store_true", help="no preview window")
    run.add_argument("--record", action="store_true", help="save frames to a recording folder")
    run.add_argument("--serial", default=None)

    sub.add_parser("doctor", help="environment + preflight checks")
    nav = sub.add_parser("navigate", help="drive MLBB to the Undersea entry screen")
    nav.add_argument("--dry-run", action="store_true", help="(default) decide but never tap")
    nav.add_argument("--live", action="store_true", help="send real navigation taps")
    nav.add_argument("--yes", action="store_true", help="skip live-mode confirmation")
    nav.add_argument("--tap-mulai", action="store_true",
                     help="ALSO tap Mulai (starts a round; costs a ticket)")
    nav.add_argument("--max-steps", type=int, default=None)
    nav.add_argument("--no-jev", action="store_true", help="disable Jev visual diagnostics")
    nav.add_argument("--serial", default=None)

    jc = sub.add_parser("jev-check", help="check Codiv Jev configuration and connectivity")
    jc.add_argument("--ping", action="store_true", help="send live read-only ping requests")
    jc.add_argument("--provider", default=None, help="specific provider (default: codiv and codiv-visual)")

    pl = sub.add_parser("play", help="orchestrate navigation, HUD ticket check, and rounds")
    pl.add_argument("--dry-run", action="store_true", help="(default) decide/observe only, zero taps")
    pl.add_argument("--live", action="store_true", help="send real taps (requires validated recipes)")
    pl.add_argument("--yes", action="store_true", help="skip live-mode confirmation")
    pl.add_argument("--max-rounds", type=int, default=1)
    pl.add_argument("--until-empty", action="store_true", help="play until HUD ticket balance is 0")
    pl.add_argument("--round-seconds", type=float, default=180.0)
    pl.add_argument("--no-jev", action="store_true", help="run deterministic without Jev")
    # `play` navigates and orchestrates rounds, but nothing in cmd_play set
    # navigator.allow_ticket_spend, so it could never start a round from the CLI even
    # with explicit authorisation -- the flag existed only on `navigate`.
    pl.add_argument("--tap-mulai", action="store_true",
                    help="ALSO tap Mulai (starts a round; costs a ticket)")
    pl.add_argument("--serial", default=None)

    sub.add_parser("calibrate", help="interactive ROI/template calibration")
    rec = sub.add_parser("record", help="record gameplay frames")
    rec.add_argument("--seconds", type=float, default=60)
    rec.add_argument("--fps", type=float, default=2)
    rep = sub.add_parser("replay", help="replay a recording offline")
    rep.add_argument("recording")
    rep.add_argument("--actions", action="store_true")
    rep.add_argument("--overlay", default=None)
    sub.add_parser("forward", help="launch scrcpy for the connected device")
    jr = sub.add_parser("journal", help="inspect/reconcile action journals from earlier runs")
    jr.add_argument("--list", action="store_true",
                    help="list unresolved actions, not just counts")
    jr.add_argument("--reconcile", metavar="ACTION_ID", default=None,
                    help="close one unresolved action with a fresh-observation verdict")
    jr.add_argument("--observed", choices=["round_started", "no_round"], default=None,
                    help="what the game screen shows now (required with --reconcile)")
    jr.add_argument("--reason", default="", help="free-text note recorded with the verdict")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    load_env_file(args.env)
    config_path = Path(args.config)
    config = load_config(config_path if config_path.exists() else None)
    if getattr(args, "serial", None):
        config = config.with_overrides({"device": {"serial": args.serial}})
    logger, log_path = setup_logging(config)
    logger.info("config=%s log=%s", config.path or "(defaults)", log_path)

    if args.cmd is None:
        try:
            rounds_text = input("Mau main berapa round? ").strip()
            rounds = int(rounds_text)
            if rounds < 1:
                raise ValueError
        except (ValueError, EOFError):
            print("Jumlah round harus bilangan bulat positif; dibatalkan.")
            return 1

        try:
            confirm = input(
                f"Mulai live play untuk maksimal {rounds} round? [y/N] "
            ).strip().lower()
        except EOFError:
            print("Dibatalkan; tidak ada aksi dikirim ke HP.")
            return 0
        if confirm not in {"y", "yes"}:
            print("Dibatalkan; tidak ada aksi dikirim ke HP.")
            return 0

        play_args = build_parser().parse_args(["play"])
        play_args.live = True
        play_args.yes = True  # The interactive Yes above is the live-mode confirmation.
        play_args.tap_mulai = True  # Ticket spend is authorized for the selected rounds.
        play_args.max_rounds = rounds
        return cmd_play(config, play_args, logger)
    if args.cmd == "run":
        return cmd_run(config, args, logger)
    if args.cmd == "doctor":
        return cmd_doctor(config, logger)
    if args.cmd == "navigate":
        return cmd_navigate(config, args, logger)
    if args.cmd == "jev-check":
        return cmd_jev_check(config, args, logger)
    if args.cmd == "play":
        return cmd_play(config, args, logger)
    if args.cmd == "forward":
        return cmd_forward(config, args, logger)
    if args.cmd == "journal":
        return cmd_journal(config, args, logger)
    if args.cmd == "calibrate":
        from tools import calibrate

        return calibrate.main(["--config", str(args.config)])
    if args.cmd == "record":
        from tools import record_session

        return record_session.main(["--config", str(args.config), "--seconds", str(args.seconds),
                                    "--fps", str(args.fps)])
    if args.cmd == "replay":
        from tools import replay_session

        extra = ["--config", str(args.config), args.recording]
        if args.actions:
            extra.append("--actions")
        if args.overlay:
            extra += ["--overlay", args.overlay]
        return replay_session.main(extra)
    print("unknown command", args.cmd)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
