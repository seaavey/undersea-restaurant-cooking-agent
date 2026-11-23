from types import SimpleNamespace

from core.action_executor import ExecutionResult
from core.cooking_scheduler import Action
from core.order_detector import GameObservation, StationSlot
from core.state_machine import CookingAgent, State
from core.types import Box, FrameRecord, Point


class Capture:
    def __init__(self):
        self.i = 0

    def capture(self):
        self.i += 1
        return FrameRecord(png=b"synthetic", timestamp=float(self.i), width=100, height=100)


class Detector:
    def __init__(self, observations):
        self.observations = list(observations)
        self.i = 0

    def detect(self, frame):
        result = self.observations[min(self.i, len(self.observations) - 1)]
        self.i += 1
        return result


class Gate:
    def __init__(self, statuses):
        self.statuses = list(statuses)
        self.calls = 0

    def enter(self, dry_run=False):
        status = self.statuses[min(self.calls, len(self.statuses) - 1)]
        self.calls += 1
        return SimpleNamespace(status=status, as_dict=lambda: {"status": status})


class Scheduler:
    def __init__(self):
        self.calls = 0

    def decide(self, *args, **kwargs):
        self.calls += 1
        return Action("START_COOKING", station="grill", item="burger")

    def note_result(self, *args, **kwargs):
        pass


class Executor:
    def __init__(self):
        self.calls = []

    def execute(self, action, *args, **kwargs):
        self.calls.append(action)
        return ExecutionResult(action=action, ok=False, changed=False, duration=0.0,
                               error="fixture executor")


def gameplay_observation():
    station = StationSlot(id="grill", open_point=Point(20, 20), box=Box(10, 10, 20, 20),
                          state="idle", progress=0.0, progress_confidence=0.9,
                          product=None, confidence=0.99)
    return GameObservation(customers=[], stations=[station])


def agent_for(gate, observations):
    scheduler = Scheduler()
    executor = Executor()
    detector = Detector(observations)
    agent = CookingAgent(Capture(), detector, scheduler, executor,
                         {"dry_run": False}, entry_gate=gate)
    agent.start()
    return agent, scheduler, executor


def test_no_entry_without_gameplay_evidence_never_reaches_live_action():
    obs = GameObservation(customers=[], stations=[])
    agent, scheduler, executor = agent_for(Gate(["no_entry_visible"]), [obs])

    result = agent.step()

    assert result.action is None
    assert scheduler.calls == 0
    assert executor.calls == []
    assert agent.entry_status == "pending"
    assert result.state == State.OBSERVE


def test_no_entry_with_positive_gameplay_evidence_allows_action():
    obs = gameplay_observation()
    agent, scheduler, executor = agent_for(Gate(["no_entry_visible"]), [obs, obs])

    result = agent.step()

    assert agent.entry_status == "already_inside"
    assert scheduler.calls == 1
    assert len(executor.calls) == 1
    assert result.action is not None and result.action.type == "START_COOKING"


def test_gameplay_entry_evidence_loss_blocks_future_actions():
    gameplay = gameplay_observation()
    unknown = GameObservation(customers=[], stations=[])
    agent, scheduler, executor = agent_for(Gate(["no_entry_visible"]), [gameplay, unknown])

    first = agent.step()
    assert first.action is not None
    assert agent.entry_status == "already_inside"
    executor.calls.clear()
    scheduler.calls = 0

    second = agent.step()
    assert second.action is None
    assert scheduler.calls == 0
    assert executor.calls == []
    assert agent.entry_status == "pending"
    assert second.state == State.OBSERVE


def test_entry_failed_blocks_live_action_on_current_and_later_ticks():
    obs = gameplay_observation()
    agent, scheduler, executor = agent_for(Gate(["entry_failed"]), [obs])

    first = agent.step()
    second = agent.step()

    assert first.action is None and second.action is None
    assert scheduler.calls == 0
    assert executor.calls == []
    assert agent.entry_status == "entry_failed"
    assert second.state == State.RECOVER
