"""Marker styles: photo -> pen strokes designed for the real width of the marker.

Thin layer between the app and marker_engine: loads the picture, remembers finished work, and
places the strokes on the board. The engine needs numba, so it is only imported when a marker
style is actually used and the other drawing methods work without it.
"""
from functools import lru_cache
import io
import math
import threading
from typing import List, Sequence, Tuple

import cv2
import numpy as np
from PIL import Image, ImageOps

from .path_planner import plan_pen_aware_path

Point = Tuple[float, float]
PathPoint = Tuple[float, float, bool]

STYLES = ("oneline", "flow", "poster")
DEFAULT_PEN_MM = 1.5

MIN_PENS = 30       # shorter side of a picture, in marker widths: below this nothing is recognisable
MAX_PENS = 800      # longer side: above this one drawing takes minutes to compute and hours to draw
STEP_MM = 0.5       # belts bend a straight line by less than a micron over this distance
RENDER_SCALE = 2    # preview pixels per mm

_lock = threading.Lock()    # one drawing at a time; a repeated request then finds the first one's result


class MarkerStyleError(Exception):
    """The drawing can't be made as asked. The message is meant for the person using the app."""


def _engine():
    try:
        from . import marker_engine
    except ImportError as exc:
        raise MarkerStyleError(
            f"The marker styles need a package that is not installed ({exc.name}). "
            "Run `pip install -r requirements.txt` in visualization/ and restart the server.") from exc
    return marker_engine


def warm_up() -> None:
    """Compile the engine ahead of the first request. Slow only the first time on a machine."""
    with _lock:
        _engine().warm_up()


@lru_cache(maxsize=4)
def _photo(data: bytes):
    """Picture as BGR on white, the faces in it, and a mask of the people they belong to."""
    im = ImageOps.exif_transpose(Image.open(io.BytesIO(data))).convert("RGBA")
    white = Image.new("RGBA", im.size, "white")
    white.alpha_composite(im)
    img = np.array(white.convert("RGB"))[:, :, ::-1].copy()
    k = 2000 / max(img.shape[:2])
    if k < 1:
        img = cv2.resize(img, None, fx=k, fy=k, interpolation=cv2.INTER_AREA)
    engine = _engine()
    faces = engine.find_faces(img)
    return img, faces, engine.subject_mask(img, faces) if faces else None


@lru_cache(maxsize=3)
def _analysis(data: bytes, width: float, height: float, pen_mm: float, redraw_faces: bool):
    img, faces, mask = _photo(data)     # the mask stays, so a person is still told apart from the background
    return _engine().analyse(img, faces if redraw_faces else [], mask, (0, 0, 1, 1), (width, height), pen_mm)


@lru_cache(maxsize=32)
def _layer(data: bytes, width: float, height: float, pen_mm: float, redraw_faces: bool,
           style: str, outlines: bool, which: str):
    return _engine().layer(_analysis(data, width, height, pen_mm, redraw_faces), style, outlines, which)


def image_to_marker_strokes(image_path: str, style: str, x: float, y: float, width: float, height: float,
                            pen_mm: float = DEFAULT_PEN_MM, outlines: bool = True,
                            background: bool = False,
                            redraw_faces: bool = True) -> Tuple[List[List[Point]], List[str]]:
    """Return (strokes, notes): strokes in board mm, already in drawing order, and remarks for the user.

    - style: one of STYLES
    - pen_mm: width of the line the marker really leaves; detail and shading are designed around it
    - outlines: also draw the strongest edges (collars, hands, windows)
    - background: also draw what is behind a person. Without a face the whole picture is always drawn.
    - redraw_faces: replace faces with simple, clean features. Otherwise they are drawn like the rest of
      the picture, which keeps the look of a face that is art itself, such as a painting.
    """
    if style not in STYLES:
        raise ValueError(f"unknown marker style {style!r}")
    if min(width, height) < MIN_PENS * pen_mm:
        raise MarkerStyleError(
            f"A picture of {width:.0f} x {height:.0f} mm is too small for a {pen_mm:g} mm marker. "
            f"Make its shorter side at least {math.ceil(MIN_PENS * pen_mm)} mm, or use a finer marker.")
    if max(width, height) > MAX_PENS * pen_mm:
        finest = math.ceil(max(width, height) / MAX_PENS * 10) / 10
        raise MarkerStyleError(
            f"A {pen_mm:g} mm marker is too fine for a picture of {width:.0f} x {height:.0f} mm. "
            f"Set the marker width to at least {finest:g} mm, or make the picture smaller.")

    with open(image_path, "rb") as f:
        data = f.read()
    engine = _engine()
    try:
        with _lock:
            size = (data, float(width), float(height), float(pen_mm), bool(redraw_faces))
            strokes = list(_layer(*size, style, bool(outlines), "subject"))
            if background:
                strokes += _layer(*size, style, False, "background")
            too_small = _analysis(*size)["tiny"]
    except engine.PictureError as exc:
        raise MarkerStyleError(str(exc)) from exc

    notes = []
    if too_small:
        notes.append("A face is too small for clean features. Make the picture larger, crop it closer, "
                     "or use a finer marker.")
    if redraw_faces and engine.face_models() is None:
        notes.append("The face finder is not installed, so faces are drawn without clean features.")
    return [[(px + x, py + y) for px, py in stroke.tolist()] for stroke in strokes], notes


def plan_marker_path(strokes: Sequence[Sequence[Point]], pen_mm: float = DEFAULT_PEN_MM) -> List[PathPoint]:
    """Strokes -> (x, y, pen_down) points, in the order the engine chose.

    The pen stays down only for hops shorter than its own line width, which can't show. The 3 mm that
    combine_image_paths allows would bridge gaps these styles leave on purpose.
    """
    return plan_pen_aware_path(list(strokes), pen_up_threshold_mm=pen_mm, step_mm=STEP_MM)


def _drawing_board(board_width: int, board_height: int, pen_mm: float):
    """Blank canvas plus the scale and thickness that make lines come out as wide as the marker's.

    OpenCV draws lines wider than asked, and by a different amount per thickness. An unsmoothed line of
    even thickness t is exactly t + 1 pixels, so work at a scale where the marker is an odd number of them.
    """
    pixels = math.ceil(4 * pen_mm) | 1
    scale = pixels / pen_mm
    canvas = np.full((round(board_height * scale), round(board_width * scale)), 255, np.uint8)
    return canvas, scale, pixels - 1


def _draw(canvas: np.ndarray, path: Sequence[PathPoint], scale: float, thickness: int) -> None:
    run: List[Point] = []
    for px, py, down in [*path, (0, 0, False)]:
        if down:
            run.append((px, py))
        elif run:
            pts = np.round(np.array(run, float) * scale * 16).astype(np.int32)
            cv2.polylines(canvas, [pts.reshape(-1, 1, 2)], False, 0, thickness, cv2.LINE_8, 4)
            run = []


def render_path(path: Sequence[PathPoint], board_width: int, board_height: int, pen_mm: float) -> np.ndarray:
    """The finished drawing at the marker's real width: grayscale, RENDER_SCALE pixels per mm."""
    canvas, scale, thickness = _drawing_board(board_width, board_height, pen_mm)
    _draw(canvas, path, scale, thickness)
    return cv2.resize(canvas, (board_width * RENDER_SCALE, board_height * RENDER_SCALE), interpolation=cv2.INTER_AREA)


def animation_frames(path: Sequence[PathPoint], board_width: int, board_height: int, pen_mm: float,
                     max_frames: int = 60) -> List[Image.Image]:
    """Pictures of the board at evenly spaced moments of the drawing."""
    canvas, scale, thickness = _drawing_board(board_width, board_height, pen_mm)
    step = max(1, math.ceil(len(path) / max_frames))
    frames = []
    for i in range(0, len(path), step):
        _draw(canvas, path[max(0, i - 1):i + step], scale, thickness)      # from the last point, so lines stay joined
        frames.append(Image.fromarray(cv2.resize(canvas, (board_width, board_height), interpolation=cv2.INTER_AREA)))
    return frames
