"""Capture a ticket-safe gameplay session: tap Mulai, work <= N seconds, kill.

    python tools/capture_bounded.py --seconds 23 --out logs/capture/bounded
    python tools/capture_bounded.py --seconds 23 --dry-run     # never taps

Why: tickets are NOT consumed when the game is force-stopped mid-session.
The hard cap is enforced by core.ticket_guard.TicketGuard.start_bounded, which
force-stops the package in a finally block, so an error or Ctrl-C cannot extend
the session or leave it running.

During the window this tool only *observes*: screenshots + detections. It never
taps inside the minigame unless --allow-game-taps is passed explicitly.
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
from core.layout_profile import LayoutProfile
from core.order_detector import OrderDetector
from core.screen_capture import AdbCapture
from core.ticket_guard import TicketGuard
from core.vision_engine import TemplateLibrary, VisionEngine


def build():
    config = load_config("config.yaml" if Path("config.yaml").exists() else None)
    controller = AdbController(serial=config.get("device.serial"))
    capture = AdbCapture(controller=controller)
    library = TemplateLibrary(config.resolve_path(config.get("vision.template_dir")),
                              defaults=config.section("vision"))
    engine = VisionEngine(library, defaults=config.section("vision"))
    profile_path = config.resolve_path("assets/profiles/itel_p661n_1612x720.yaml")
    profile = LayoutProfile.load(profile_path) if profile_path.exists() else LayoutProfile()
    detector = OrderDetector(engine, profile, config.section("vision"))
    return config, controller, capture, engine, detector


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Ticket-safe bounded capture")
    ap.add_argument("--seconds", type=float, default=23.0,
                    help="HARD wall-clock budget from the tap (ticket rule)")
    ap.add_argument("--out", default="logs/capture/bounded")
    ap.add_argument("--interval", type=float, default=1.2)
    ap.add_argument("--await-lobby", type=float, default=150.0,
                    help="max seconds to wait for the Mulai button before re-reading the ticket")
    ap.add_argument("--dry-run", action="store_true", help="read state only, never tap")
    ap.add_argument("--allow-game-taps", action="store_true",
                    help="(not implemented) taps inside the minigame")
    args = ap.parse_args(argv)

    config, controller, capture, engine, detector = build()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    guard = TicketGuard(adb=controller, logger=lambda m: print("  ", m, flush=True),
                        journal=_live_journal(config, args.dry_run))

    before = guard.read_ticket()
    print(f"ticket before: {before.as_dict()}  (button {guard.button_box.as_dict()})")
    if args.dry_run:
        print("dry-run: not tapping. Exiting.")
        return 0
    if before.known and before.count == 0:
        print("no tickets left — aborting before touching anything")
        return 3

    observations: list[dict] = []
    state = {"n": 0}

    def body(deadline: float):
        state["n"] += 1
        n = state["n"]
        frame = capture.capture()
        (out / f"{n:03d}.png").write_bytes(frame.as_png())
        obs = detector.detect(frame)
        observations.append({"frame": n, **obs.as_dict()})
        (out / f"{n:03d}.json").write_text(json.dumps(obs.as_dict(), indent=2))
        print(f"   frame {n}: customers={len(obs.customers)} stations={len(obs.stations)} "
              f"orders={[c.item for c in obs.customers]} "
              f"left={deadline - time.monotonic():.1f}s", flush=True)

    def loop(deadline: float) -> None:
        guard.poll_until(deadline, body, poll=args.interval)

    result = guard.start_bounded(loop, max_seconds=args.seconds, await_lobby=args.await_lobby)
    result.body_result = {"frames": state["n"], "observations": observations}
    (out / "session.json").write_text(json.dumps(result.as_dict(), indent=2))
    after = result.ticket_after
    print(json.dumps(result.as_dict(), indent=2))
    if before.known and after is not None and after.known:
        print(f"TICKET before={before.count} after={after.count} "
              f"(saved: {before.count - after.count >= 0})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
