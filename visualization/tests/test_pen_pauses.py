"""The pauses around pen-down, checked against a model of how the firmware runs each point."""
import math

import numpy as np
import pytest

from polargraph.path_sender import PathSender, PathSendJob, add_pen_pauses, estimate_path_duration

FIRMWARE_STEPS_PER_MM = float(np.float32(200 * 32 / (12.0 * math.pi)))
SERVO_S = 0.4

# Two separate lines and a dot, spread across the board
DRAWING = [
    {"x": 200.0, "y": 150.0, "penDown": False},
    {"x": 200.0, "y": 150.0, "penDown": True},
    {"x": 260.0, "y": 170.0, "penDown": True},
    {"x": 940.0, "y": 560.0, "penDown": False},
    {"x": 940.0, "y": 560.0, "penDown": True},
    {"x": 900.0, "y": 500.0, "penDown": True},
    {"x": 575.3, "y": 333.3, "penDown": False},
    {"x": 575.3, "y": 333.3, "penDown": True},
]
PEN_DOWNS = 3


def _job(points, speed):
    return PathSendJob(
        job_id="test", controller_url="http://controller/api/path", status_url=None, cancel_url=None,
        start_position=None, speed=speed, reset=False, points=points, batch_size=200,
    )


def _run(points, speed=9000):
    """What moveToLengths does with the payload: a list of (seconds, left steps, right steps, pen down)."""
    payload = PathSender()._build_payload(_job(points, speed), points, first_batch=False, last_batch=True)
    moves, at, pen = [], None, False
    for entry in payload["points"]:
        target = [round(float(np.float32(entry[key])) * FIRMWARE_STEPS_PER_MM) for key in ("l1", "l2")]
        seconds = SERVO_S if entry["penDown"] != pen else 0.0
        pen = entry["penDown"]
        rate = min(entry.get("speed", payload["speed"]), 6000) if pen else 6000
        if at is not None:
            seconds += max(abs(target[0] - at[0]), abs(target[1] - at[1])) / rate
        at = target
        moves.append((seconds, *target, pen))
    return moves


def _total(moves):
    return sum(move[0] for move in moves)


@pytest.mark.parametrize("before, after", [(0.3, 0.0), (0.0, 0.2), (0.3, 0.2), (2.0, 2.0), (0.1, 0.1)])
def test_controller_waits_as_long_as_asked_at_every_pen_down(before, after):
    added = _total(_run(add_pen_pauses(DRAWING, before, after))) - _total(_run(DRAWING))
    # Each pause is made of whole back-and-forth moves of about 10 ms, so it can be a little off
    assert added == pytest.approx(PEN_DOWNS * (before + after), abs=PEN_DOWNS * 0.015)


def test_pauses_leave_the_drawing_where_it_was():
    paused = add_pen_pauses(DRAWING, 0.3, 0.2)
    moves = _run(paused)
    assert [move[1:] for move, point in zip(moves, paused) if "leftSteps" not in point] == [
        move[1:] for move in _run(DRAWING)
    ]

    # Around each pen-down the pen stays put: a few hundredths of a millimetre once it is touching.
    anchor = None
    for move, point in zip(moves, paused):
        if "leftSteps" in point:
            assert move[2] == anchor[2]
            assert abs(move[1] - anchor[1]) <= (4 if point["penDown"] else 32)
        else:
            anchor = move


def test_pen_is_up_for_the_first_pause_and_down_for_the_second():
    paused = add_pen_pauses(DRAWING, 0.3, 0.2)
    first_down = next(i for i, point in enumerate(paused) if point["penDown"])
    assert all("leftSteps" in point for point in paused[1:first_down])
    assert paused[first_down - 1]["leftSteps"] == 0  # back in place before the pen lands
    assert paused[first_down]["leftSteps"] > 0
    assert "leftSteps" not in paused[first_down + 1]


def test_no_pause_asked_for_sends_the_path_as_it_was():
    assert add_pen_pauses(DRAWING) == DRAWING


def test_estimate_includes_the_pauses():
    paused = add_pen_pauses(DRAWING, 0.3, 0.2)
    assert estimate_path_duration(paused, 9000) == pytest.approx(_total(_run(paused)), abs=0.02)


def test_api_rejects_unusable_pauses():
    from app import _pen_pauses

    assert _pen_pauses({}) == (0, 0)
    assert _pen_pauses({"penPauseBefore": 0.3, "penPauseAfter": "0.2"}) == (0.3, 0.2)
    for bad in (-0.1, 5, "soon", None, float("nan")):
        with pytest.raises(ValueError):
            _pen_pauses({"penPauseBefore": bad})
