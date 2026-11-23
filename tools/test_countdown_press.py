"""Bounded live test: press when a station countdown reaches ~3 seconds.

    python tools/test_countdown_press.py --seconds 23 --dry-run
    python tools/test_countdown_press.py --seconds 23

What it does
------------
1. Pre-flight (outside the 23 s budget): ticket count, digit templates, the
   countdown ROI for the chosen station, and whether the Mulai button exists.
2. Tap Mulai once, then *only observe* until a station countdown reads 3 or
   less. No game tap happens unless --press is passed, and even then the tap
   goes through ActionExecutor's guards (dry_run honoured, no transactions).
3. Force-stop at the deadline (TicketGuard), wait for the lobby, re-read the
   ticket and print a verdict.

The point of this run is to answer a factual question: does a machine really
show a ~3 s countdown before its product is ready, and can we read it reliably?
If digits cannot be read the run still reports the progress/state timeline so
we learn something instead of guessing.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.adb_controller import AdbController
from core.config import load_config
from main import _live_journal
from core.countdown import ProgressDrain, _digit_library, digit_countdown
from core.layout_profile import LayoutProfile
from core.order_detector import OrderDetector
from core.screen_capture import AdbCapture
from core.ticket_guard import TicketGuard
from core.vision_engine import TemplateLibrary, VisionEngine


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="countdown-gated press test")
    ap.add_argument("--seconds", type=float, default=23.0)
    ap.add_argument("--threshold", type=int, default=3, help="press when countdown <= N")
    ap.add_argument("--out", default="logs/capture/countdown_test")
    ap.add_argument("--poll", type=float, default=0.0)
    ap.add_argument("--dry-run", action="store_true", help="never tap Mulai")
    ap.add_argument("--press", action="store_true",
                    help="allow ONE tap on the station when the countdown hits the threshold")
    args = ap.parse_args(argv)

    config = load_config("config.yaml" if Path("config.yaml").exists() else None)
    controller = AdbController(serial=config.get("device.serial"))
    capture = AdbCapture(controller=controller)
    library = TemplateLibrary(config.resolve_path(config.get("vision.template_dir")),
                              defaults=config.section("vision"))
    engine = VisionEngine(library, defaults=config.section("vision"))
    profile = LayoutProfile.load("assets/profiles/itel_p661n_1612x720.yaml")
    detector = OrderDetector(engine, profile, config.section("vision"))
    guard = TicketGuard(adb=controller, logger=lambda m: print("  ", m, flush=True),
                        journal=_live_journal(config, args.dry_run))

    def cfg_runtime() -> dict:
        return dict(config.section("runtime") or {})

    # ---------------------------------------------------------- pre-flight
    digits = _digit_library()
    timer_ids = [k.split(":", 1)[1] for k in profile.anchors if k.startswith("timer:")]
    before = guard.read_ticket()
    print(f"ticket: {before.as_dict()}")
    print(f"digit templates: {sorted(digits) or 'NONE'}")
    print(f"countdown ROIs: {timer_ids or 'NONE (add anchors timer:<station> to the profile)'}")
    if args.dry_run:
        print("dry-run: not tapping")
        return 0
    if before.known and before.count == 0:
        print("no tickets — aborting")
        return 3
    if not digits:
        print("WARNING: no digit templates; countdown will fall back to temporal tracking")
    if not timer_ids:
        print("WARNING: no countdown ROI; only progress/state timeline will be recorded")

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    drain = ProgressDrain(window=4)
    timeline: list[dict] = []
    presses = {"count": 0, "at": None}
    state = {"n": 0}

    def body(deadline: float) -> None:
        state["n"] += 1
        n = state["n"]
        frame = capture.capture()
        (out / f"{n:03d}.png").write_bytes(frame.as_png())
        obs = detector.detect(frame)
        entry = {"frame": n, "t": round(time.monotonic(), 3),
                 "orders": [c.item for c in obs.customers],
                 "timer_ratio": obs.timer_ratio, "stations": {}}
        press_target = None
        for st in obs.stations:
            drain_info = drain.update(st.id, getattr(st, "progress", None), st.state)
            reading = None
            roi_key = f"timer:{st.id}"
            if roi_key in profile.anchors and digits:
                roi = profile.scaled(profile.anchors[roi_key], frame.width, frame.height)
                reading = digit_countdown(engine, frame.image, roi, digits)
            entry["stations"][st.id] = {
                "state": st.state, "progress": getattr(st, "progress", None),
                "countdown": reading.as_dict() if reading else None,
                "drain": drain_info,
            }
            if reading and reading.seconds is not None and reading.seconds <= args.threshold:
                press_target = (st.id, reading.seconds)
        timeline.append(entry)
        (out / f"{n:03d}.json").write_text(json.dumps(entry, indent=2))
        order_state = ", ".join(
            f"{st}={(v['countdown'] or {}).get('seconds') if v['countdown'] else '-'}"
            f"/{v['state']}/{v['drain']['progress']}" for st, v in entry["stations"].items()
        )
        print(f"   frame {n}: orders={entry['orders']} timer={entry['timer_ratio']} "
              f"stations[{order_state}] left={deadline - time.monotonic():.1f}s", flush=True)

        if press_target and args.press and presses["count"] == 0:
            presses["count"] += 1
            presses["at"] = {"station": press_target[0], "countdown": press_target[1],
                             "frame": n}
            print(f"   >>> countdown {press_target[1]}s on {press_target[0]}: "
                  f"PRESSING (single tap)", flush=True)
            # The press goes through ActionExecutor's guards (forbidden zones,
            # working hours, no transactions) so this test cannot tap anything
            # the bot itself would refuse to tap.
            from core.action_executor import Action, ActionExecutor, GuardError
            executor = ActionExecutor(controller, capture, profile,
                                      config={"dry_run": False, **cfg_runtime(),
                                              "forbidden": list(profile.forbidden)})
            try:
                res = executor.execute(Action(type="START_COOKING",
                                              station=press_target[0]),
                                       obs_view=obs.as_dict())
                presses["result"] = {"ok": res.ok, "changed": res.changed,
                                     "point": list(res.point.as_tuple()) if res.point else None,
                                     "error": res.error}
                print(f"   >>> press result: ok={res.ok} changed={res.changed} "
                      f"err={res.error}", flush=True)
            except GuardError as exc:
                presses["result"] = {"ok": False, "detail": f"guarded: {exc}"}
                print(f"   >>> press blocked by guard: {exc}", flush=True)

    result = guard.start_bounded(lambda deadline: guard.poll_until(deadline, body),
                                 max_seconds=args.seconds, await_lobby=90.0)
    summary = {
        "session": result.as_dict(),
        "presses": presses,
        "frames": state["n"],
        "countdown_seen": [s for e in timeline for s in e["stations"].values()
                           if s["countdown"] and s["countdown"]["seconds"] is not None],
        "timeline": timeline,
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=2))
    print(json.dumps({k: summary[k] for k in ("presses", "frames", "session")}, indent=2)[:1600])
    seen = summary["countdown_seen"]
    print(f"\nVERDICT: countdown readings={len(seen)} "
          f"{[s['countdown']['seconds'] for s in seen]} "
          f"| ticket {before.count} -> "
          f"{result.ticket_after.count if result.ticket_after else '?'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
