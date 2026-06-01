"""
Unit tests for the line-crossing state machine.
Pure-logic tests, no video / no DB / no GPU.
"""
import sys
sys.path.insert(0, "/app")

from shared.line_crossing import LineCrossingDetector


def make_detector(**overrides):
    defaults = dict(
        line_p1=(900, 100),
        line_p2=(700, 1000),
        in_direction="negative_x",
        hysteresis_frames=3,
        min_track_age_frames=5,
        cooldown_seconds=2.0,
        line_id="entry-main-door",
    )
    defaults.update(overrides)
    return LineCrossingDetector(**defaults)


def test_simple_entry_fires_exactly_once():
    det = make_detector()
    events = []
    positions = [
        (1200, 500), (1150, 500), (1100, 500), (1050, 500),
        (1000, 500), (950, 500), (900, 500),
        (850, 500), (800, 500), (750, 500),
        (700, 500), (650, 500),
    ]
    for i, (x, y) in enumerate(positions):
        ev = det.update(track_id=42, footpoint=(x, y), frame_idx=i, t_seconds=i / 30.0)
        if ev:
            events.append(ev)
    assert len(events) == 1, "Expected 1 entry, got " + str(len(events))
    assert events[0]["type"] == "entered"
    assert events[0]["track_id"] == 42
    assert events[0]["line_id"] == "entry-main-door"


def test_track_stays_outside_no_event():
    det = make_detector()
    events = []
    for i in range(30):
        x = 1200 - (i % 5)
        ev = det.update(track_id=7, footpoint=(x, 500), frame_idx=i, t_seconds=i / 30.0)
        if ev:
            events.append(ev)
    assert events == [], "Expected no events, got " + str(events)


def test_bounce_does_not_trigger_event():
    det = make_detector()
    events = []
    positions = [
        (1200, 500), (1200, 500), (1200, 500), (1200, 500), (1200, 500), (1200, 500),
        (500, 500),
        (1200, 500), (1200, 500), (1200, 500),
    ]
    for i, (x, y) in enumerate(positions):
        ev = det.update(track_id=11, footpoint=(x, y), frame_idx=i, t_seconds=i / 30.0)
        if ev:
            events.append(ev)
    assert events == [], "Expected no events from a bounce, got " + str(events)


def test_young_track_does_not_trigger():
    det = make_detector(min_track_age_frames=10)
    events = []
    det.update(track_id=99, footpoint=(1200, 500), frame_idx=0, t_seconds=0.0)
    for i in range(1, 6):
        ev = det.update(track_id=99, footpoint=(500, 500), frame_idx=i, t_seconds=i / 30.0)
        if ev:
            events.append(ev)
    assert events == [], "Track younger than min_age must not fire"


def test_cooldown_suppresses_rapid_second_event():
    det = make_detector(cooldown_seconds=2.0)
    events = []
    for i in range(10):
        ev = det.update(track_id=5, footpoint=(1200, 500), frame_idx=i, t_seconds=i / 30.0)
        if ev:
            events.append(ev)
    for i in range(10, 16):
        ev = det.update(track_id=5, footpoint=(500, 500), frame_idx=i, t_seconds=i / 30.0)
        if ev:
            events.append(ev)
    for i in range(16, 22):
        ev = det.update(track_id=5, footpoint=(1200, 500), frame_idx=i, t_seconds=i / 30.0)
        if ev:
            events.append(ev)
    assert len(events) == 1, "Expected 1 event, got " + str(len(events))
    assert events[0]["type"] == "entered"


def test_moving_the_line_changes_outcome():
    positions = [(x, 500) for x in range(1200, 400, -50)]

    det_a = make_detector(line_p1=(900, 100), line_p2=(700, 1000))
    events_a = []
    for i, p in enumerate(positions):
        ev = det_a.update(track_id=1, footpoint=p, frame_idx=i, t_seconds=i / 30.0)
        if ev:
            events_a.append(ev)

    det_b = make_detector(line_p1=(1500, 100), line_p2=(1500, 1000))
    events_b = []
    for i, p in enumerate(positions):
        ev = det_b.update(track_id=1, footpoint=p, frame_idx=i, t_seconds=i / 30.0)
        if ev:
            events_b.append(ev)

    assert len(events_a) == 1, "Detector A should fire 1 entry, got " + str(events_a)
    assert events_b == [], "Detector B should fire 0 events, got " + str(events_b)


def test_none_direction_is_noop():
    det = make_detector(in_direction="none")
    assert not det.is_active()
    for i in range(20):
        ev = det.update(track_id=1, footpoint=(i * 100, 500), frame_idx=i, t_seconds=i / 30.0)
        assert ev is None


if __name__ == "__main__":
    import traceback
    tests = [v for k, v in dict(globals()).items() if k.startswith("test_")]
    passed = 0
    failed = []
    for t in tests:
        try:
            t()
            print("  PASS " + t.__name__)
            passed += 1
        except AssertionError as e:
            failed.append((t.__name__, str(e)))
            print("  FAIL " + t.__name__ + ": " + str(e))
        except Exception:
            failed.append((t.__name__, traceback.format_exc()))
            print("  ERROR " + t.__name__ + ":")
            print(traceback.format_exc())
    print("")
    print("=== " + str(passed) + " passed, " + str(len(failed)) + " failed ===")
    if failed:
        raise SystemExit(1)