import numpy as np
import pytest
from PIL import Image

from polargraph import marker_styles
from polargraph.marker_styles import MarkerStyleError, image_to_marker_strokes, plan_marker_path

pytest.importorskip("numba")

BOX = (100, 50, 120, 90)      # x, y, width, height on the board, mm


@pytest.fixture(scope="module")
def picture(tmp_path_factory):
    """A dark ball on a light wall."""
    y, x = np.mgrid[:180, :240]
    ball = 235 - 200 * np.exp(-((x - 120) ** 2 + (y - 90) ** 2) / 2500.0)
    path = tmp_path_factory.mktemp("pictures") / "ball.png"
    Image.fromarray(ball.astype(np.uint8)).save(path)
    return str(path)


@pytest.mark.parametrize("style", marker_styles.STYLES)
def test_strokes_stay_inside_the_placement(picture, style):
    strokes, _ = image_to_marker_strokes(picture, style, *BOX, pen_mm=1.5)
    points = np.array([p for stroke in strokes for p in stroke])
    x, y, w, h = BOX
    assert len(points) > 20
    # half a line width of margin, so the ink itself ends at the edge
    assert points.min(axis=0)[0] >= x + 0.7 and points.min(axis=0)[1] >= y + 0.7
    assert points.max(axis=0)[0] <= x + w - 0.7 and points.max(axis=0)[1] <= y + h - 0.7
    # the ball is in the middle, so that is where the ink goes
    assert np.allclose(np.median(points, axis=0), (x + w / 2, y + h / 2), atol=15)


def test_sending_draws_exactly_what_was_previewed(picture):
    first, _ = image_to_marker_strokes(picture, "oneline", *BOX)
    marker_styles._layer.cache_clear()
    marker_styles._analysis.cache_clear()
    again, _ = image_to_marker_strokes(picture, "oneline", *BOX)
    assert first == again


def test_transparent_parts_are_bare_board(tmp_path):
    rgba = np.zeros((200, 200, 4), np.uint8)      # black, but see-through except for a square
    rgba[70:130, 70:130, 3] = 255
    path = tmp_path / "logo.png"
    Image.fromarray(rgba).save(path)
    strokes, _ = image_to_marker_strokes(str(path), "poster", 0, 0, 100, 100, pen_mm=1.5)
    points = np.array([p for stroke in strokes for p in stroke])
    assert points.min() > 30 and points.max() < 70


@pytest.mark.parametrize("size, pen, message", [((60, 20), 1.5, "too small"), ((1150, 730), 1.0, "too fine")])
def test_impossible_sizes_are_explained(picture, size, pen, message):
    with pytest.raises(MarkerStyleError, match=message):
        image_to_marker_strokes(picture, "flow", 0, 0, *size, pen_mm=pen)


def test_flat_picture_is_explained(tmp_path):
    path = tmp_path / "flat.png"
    Image.new("L", (200, 200), 128).save(path)
    with pytest.raises(MarkerStyleError, match="flat color"):
        image_to_marker_strokes(str(path), "flow", 0, 0, 100, 100)


def test_pen_lifts_unless_the_hop_is_hidden_by_the_line():
    strokes = [[(0, 0), (10, 0)], [(11, 0), (20, 0)], [(22, 0), (30, 0)]]      # gaps of 1 and 2 mm
    path = plan_marker_path(strokes, pen_mm=1.5)
    assert [(x, y) for x, y, down in path if not down] == [(0, 0), (22, 0)]
    drawn = [p for p in path if p[2]]
    assert max(b[0] - a[0] for a, b in zip(drawn, drawn[1:]) if b[0] != 22) <= 0.5 + 1e-9


@pytest.mark.parametrize("pen", [0.5, 1, 1.5, 2, 2.5, 4, 6])
def test_preview_shows_the_real_line_width(pen):
    path = plan_marker_path([[(20, 20), (180, 80)]], pen_mm=pen)
    length = np.hypot(160, 60)
    expected = length * pen + np.pi * pen ** 2 / 4                              # a line with round ends
    image = marker_styles.render_path(path, 200, 100, pen)
    ink = (255.0 - image).sum() / 255 / marker_styles.RENDER_SCALE ** 2
    assert ink == pytest.approx(expected, rel=0.05)
    last = np.asarray(marker_styles.animation_frames(path, 200, 100, pen)[-1])
    assert (255.0 - last).sum() / 255 == pytest.approx(expected, rel=0.05)
