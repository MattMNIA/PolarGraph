"""
engine.py - turns a photo into marker strokes for a whiteboard plotter.

    analyse()  once per photo, crop and board size: tones, face, subject outline
    layer()    one layer ("subject" or "background") in one style; quality "draft" or "final"

Everything works on a grid of PX pixels per marker width, so a drawing is always designed
for the real width of the marker.

Copied from marker-studio/engine.py. Two things differ here: the compiled functions release the
GIL (nogil=True), so a preview can't starve the thread that streams points to the plotter, and
pictures that can't be drawn raise PictureError.
"""
import importlib.util
import os
from collections import defaultdict
from functools import lru_cache
from types import SimpleNamespace

import cv2
import numpy as np
from numba import njit
from scipy.spatial import cKDTree
from skimage.measure import find_contours
from skimage.morphology import skeletonize

PX = 4                                              # working pixels per marker width
N8 = [(-1, 0), (0, 1), (1, 0), (0, -1), (-1, 1), (1, 1), (1, -1), (-1, -1)]
TONE = dict(ink=.42, local=.4, sharpen=.7, despeckle=5, skin=.26, invert=False,
            white=.05, black=1., gamma=.7, clahe=2.5, denoise=7.)


class PictureError(ValueError):
    """The picture itself can't be drawn; the message is meant for the person using the app."""


def G(m, s):
    return cv2.GaussianBlur(m.astype(np.float32), (0, 0), max(float(s), .3))


# ---------- small helpers ----------
def length(p):
    return float(np.hypot(*np.diff(p, axis=0).T).sum())


def runs(on, seg, gap, short):
    """Boolean samples -> (start, end) runs; close gaps, then drop short runs."""
    d = np.flatnonzero(np.diff(np.r_[0, on.astype(np.int8), 0]))
    r = [list(t) for t in zip(d[::2], d[1::2])]
    out = []
    for s, e in r:
        if out and (s - out[-1][1]) * seg < gap:
            out[-1][1] = e
        else:
            out.append([s, e])
    return [(s, e) for s, e in out if (e - s) * seg >= short]


def simplify(p, tol=.12):
    return cv2.approxPolyDP(np.asarray(p, np.float32)[:, None], tol, False)[:, 0].astype(np.float64)


def sample(M, q):
    q = np.asarray(q, np.float32)
    out = np.empty(len(q), np.float32)
    for i in range(0, len(q), 30000):               # cv2.remap has a size limit
        out[i:i+30000] = cv2.remap(M, q[None, i:i+30000, 0], q[None, i:i+30000, 1],
                                   cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)[0]
    return out


def spline(p, n=12):
    p = np.asarray(p, float)
    q = np.vstack([2*p[0] - p[1], p, 2*p[-1] - p[-2]])
    t = np.linspace(0, 1, n, endpoint=False)[:, None]
    c = [.5*(2*b + (d-a)*t + (2*a - 5*b + 4*d - e)*t**2 + (3*b - a - 3*d + e)*t**3)
         for a, b, d, e in zip(q, q[1:], q[2:], q[3:])]
    return np.vstack(c + [p[-1:]])


def round_corners(p, times=2):
    for _ in range(times):
        q = np.empty((2 * len(p) - 2, 2))
        q[::2], q[1::2] = .75 * p[:-1] + .25 * p[1:], .25 * p[:-1] + .75 * p[1:]
        p = np.vstack([p[:1], q, p[-1:]])
    return p


def drop_small(m, area):
    n, lab, st, _ = cv2.connectedComponentsWithStats(m.astype(np.uint8))
    k = st[:, cv2.CC_STAT_AREA] >= area
    k[0] = False
    return k[lab]


def fill_lines(mask, spacing, slope):
    """Straight parallel lines clipped to a mask."""
    H, W = mask.shape
    d = np.array([1., slope]) / np.hypot(1, slope)
    nrm = np.array([-d[1], d[0]])
    M, out = mask.astype(np.float32), []
    far = np.hypot(H, W)
    c = np.array([W / 2, H / 2])
    t = np.arange(-far / 2, far / 2, .5)
    for i, o in enumerate(np.arange(-far / 2, far / 2, spacing)):
        q = c + nrm * o + d * t[:, None]
        q = q[(q[:, 0] > 0) & (q[:, 1] > 0) & (q[:, 0] < W - 1) & (q[:, 1] < H - 1)]
        if len(q) < 4:
            continue
        for b, e in runs(sample(M, q) > .5, .5, 0, 1.5 * PX):
            out.append(np.array([q[b], q[e - 1]])[::-1 if i % 2 else 1])
    return out


@njit(nogil=True, cache=True)
def sort_strokes(S, E):
    """Always go to the nearest unfinished stroke end."""
    n = len(S)
    left, seq, flip = np.ones(n, np.bool_), np.empty(n, np.int64), np.zeros(n, np.bool_)
    x, y = 0., 0.
    for k in range(n):
        b, bi, bf = 1e18, 0, False
        for i in range(n):
            if left[i]:
                d = (S[i, 0] - x) ** 2 + (S[i, 1] - y) ** 2
                e = (E[i, 0] - x) ** 2 + (E[i, 1] - y) ** 2
                if d < b: b, bi, bf = d, i, False
                if e < b: b, bi, bf = e, i, True
        seq[k], flip[k], left[bi] = bi, bf, False
        x, y = (S[bi] if bf else E[bi])
    return seq, flip


def smooth(p, k):
    k = min(k, (len(p) - 1) // 2)
    if k < 1: return p
    q = np.vstack([2*p[0] - p[k:0:-1], p, 2*p[-1] - p[-2:-k-2:-1]])
    w = np.hanning(2*k + 3)[1:-1]; w /= w.sum()
    return np.stack([np.convolve(q[:, i], w, 'valid') for i in (0, 1)], 1)


def near(lines, shape, r):
    m = np.ones(shape, np.uint8)
    for q in lines: cv2.polylines(m, [np.int32(np.asarray(q) * 16)], False, 0, 1, 8, 4)
    return cv2.distanceTransform(m, cv2.DIST_L2, 5) < r * PX if len(lines) else np.zeros(shape, bool)


def chain(strokes, jump):
    """Join loose strokes end to end where the gap is short; returns fewer, longer ones."""
    S = [np.asarray(s, float) for s in strokes]
    while len(S) > 1:
        best = (jump, None)
        for i in range(len(S)):
            for j in range(i + 1, len(S)):
                for u in (0, 1):
                    for v in (0, 1):
                        d = np.hypot(*(S[i][-u] - S[j][-v]))
                        if d < best[0]: best = (d, (i, j, u, v))
        if best[1] is None: break
        i, j, u, v = best[1]
        A = S[i] if u else S[i][::-1]; B = S[j][::-1] if v else S[j]
        S = [s for k, s in enumerate(S) if k not in (i, j)] + [np.vstack([A, B])]
    return S


def trace(skel):
    """Skeleton -> (edges, node positions). Edge = (nodeA, nodeB, Nx2 xy points).
    Closed loops with no junction come back with nodeA = nodeB = None."""
    px = set(zip(*np.nonzero(skel)))
    nb = {p: [(p[0] + d[0], p[1] + d[1]) for d in N8 if (p[0] + d[0], p[1] + d[1]) in px]
          for p in px}
    is_node = np.zeros(skel.shape, np.uint8)
    for p, q in nb.items():
        if len(q) != 2:
            is_node[p] = 1
    # touching junction pixels are really one junction, so cluster them
    n, lab, _, cent = cv2.connectedComponentsWithStats(is_node, connectivity=8)
    nodes = {i: cent[i] for i in range(1, n)}
    edges, used = [], set()
    for p in zip(*np.nonzero(is_node)):
        for q in nb[p]:
            if is_node[q] or (p, q) in used:
                continue
            path, prev, cur = [p], p, q
            while True:
                path.append(cur)
                if is_node[cur]:
                    break
                nxt = [r for r in nb[cur] if r != prev]
                # step onto a node when one is adjacent (but not straight back)
                prev, cur = cur, nxt[0]
            used.add((p, q))
            used.add((path[-1], path[-2]))
            pts = np.array(path, float)[:, ::-1]
            a, b = lab[path[0]], lab[path[-1]]
            pts[0], pts[-1] = nodes[a], nodes[b]
            edges.append((a, b, pts))
    seen = {(int(r), int(c)) for _, _, e in edges for c, r in e}
    for p in px:                                   # pure loops
        if p in seen or is_node[p]:
            continue
        path, prev, cur = [p], p, nb[p][0]
        seen.add(p)
        while cur != p:
            path.append(cur); seen.add(cur)
            prev, cur = cur, next(r for r in nb[cur] if r != prev)
        path.append(p)
        edges.append((None, None, np.array(path, float)[:, ::-1]))
    return edges, nodes


def join(edges, max_turn=50, look=12, only_degree2=False):
    """Pair edge-ends at each node by smallest turning angle, then chain the pairs."""
    ends = defaultdict(list)
    for i, (a, b, p) in enumerate(edges):
        if a is None:
            continue
        for node, q, side in ((a, p, 0), (b, p[::-1], 1)):
            v = q[min(look, len(q) - 1)] - q[0]
            ends[node].append((i, side, v / (np.hypot(*v) + 1e-9)))
    link = {}
    for node, es in ends.items():
        if only_degree2 and len(es) != 2:
            continue
        cand = sorted((np.degrees(np.arccos(np.clip(-es[x][2] @ es[y][2], -1, 1))), x, y)
                      for x in range(len(es)) for y in range(x + 1, len(es)))
        taken = set()
        for turn, x, y in cand:
            if turn <= max_turn and x not in taken and y not in taken:
                taken |= {x, y}
                link[es[x][:2]] = es[y][:2]
                link[es[y][:2]] = es[x][:2]
    out, done = [], set()

    def walk(i, side):
        a, b, p = edges[i]
        start = (a, b)[side]
        pts = [p if side == 0 else p[::-1]]
        done.add(i)
        end = (b, a)[side]
        cur = (i, 1 - side)
        while cur in link and link[cur][0] not in done:
            j, s = link[cur]
            a, b, p = edges[j]
            pts.append((p if s == 0 else p[::-1])[1:])
            done.add(j)
            end = (b, a)[s]
            cur = (j, 1 - s)
        return start, end, np.vstack(pts)

    for i, (a, b, p) in enumerate(edges):
        if a is None:
            out.append((a, b, p)); done.add(i)
    for i in range(len(edges)):                    # chains with a free end first
        for side in (0, 1):
            if i not in done and (i, side) not in link:
                out.append(walk(i, side))
    for i in range(len(edges)):                    # what is left is closed
        if i not in done:
            out.append(walk(i, 0))
    return out


# ---------- tones ----------
def tone_map(img, w, h, a):
    L = cv2.cvtColor(img, cv2.COLOR_BGR2LAB)[:, :, 0]
    if a.despeckle:
        L = cv2.medianBlur(L, a.despeckle | 1)
    L = cv2.fastNlMeansDenoising(L, None, a.denoise, 5, 15)
    L = cv2.resize(L, (w, h), interpolation=cv2.INTER_AREA if w < L.shape[1] else cv2.INTER_CUBIC)
    L = cv2.bilateralFilter(L, 9, 18, 5)
    g = L.astype(np.float32) / 255
    loc = cv2.createCLAHE(a.clahe, (6, 5)).apply(L).astype(np.float32) / 255
    stretch = lambda v: np.clip((v - np.percentile(v, 1)) / (np.ptp(np.percentile(v, [1, 99.3])) + 1e-6), 0, 1)
    v = (1 - a.local) * stretch(g) ** a.gamma + a.local * stretch(loc)
    for s, amt in ((1.2 * PX, 1.), (4 * PX, .5)):   # make features survive a fat marker
        v = v + a.sharpen * amt * (v - cv2.GaussianBlur(v, (0, 0), s))
    ink = 1 - np.clip(v, 0, 1)
    ink = np.clip((ink - a.white) / (a.black - a.white), 0, 1)
    return ink.astype(np.float32), g


def auto_tone(img, W, H, a):
    """Ink map (0 = bare board, 1 = black), auto-balanced so every picture lands on the same
    average darkness. This is what makes a style behave the same on a new image."""
    T, g = tone_map(img, W, H, a)
    if a.invert:
        T, g = 1 - T, 1 - g
    lo, hi = .35, 3.
    for _ in range(30):
        mid = (lo * hi) ** .5
        if (T ** mid).mean() > a.ink:
            lo = mid
        else:
            hi = mid
    return (T ** lo).astype(np.float32), g


# ---------- faces ----------
@lru_cache(maxsize=1)
def face_models():
    try:
        import dlib
        spec = importlib.util.find_spec("face_recognition_models")
        model = os.path.join(list(spec.submodule_search_locations)[0], "models",
                             "shape_predictor_68_face_landmarks.dat")
        return dlib.get_frontal_face_detector(), dlib.shape_predictor(model)
    except Exception:
        return None


def find_faces(img):
    """68 landmarks per face, as fractions of the picture, biggest face first."""
    models = face_models()
    if models is None:
        return []
    h, w = img.shape[:2]
    k = min(1., 800 / max(h, w))
    small = cv2.cvtColor(cv2.resize(img, None, fx=k, fy=k, interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2RGB)
    small = np.ascontiguousarray(small)
    out = []
    for box in models[0](small, 1):
        m = models[1](small, box)
        out.append(np.array([(m.part(i).x, m.part(i).y) for i in range(68)], float) / (small.shape[1], small.shape[0]))
    return sorted(out, key=lambda p: -np.ptp(p[:, 0]))


def snap(curve, dark, up, reach, stiff=9):
    """Slide a guessed curve up or down onto the darkest line in the picture itself."""
    off = np.linspace(-reach, reach, 41)
    v = np.stack([sample(dark, curve + up * o) for o in off], 1) - .04 * (off / reach) ** 2
    n, m = v.shape                                  # best smooth path through the offsets
    best, back = v[0].copy(), np.zeros((n, m), int)
    pen = .012 * (np.arange(m)[:, None] - np.arange(m)[None]) ** 2
    for i in range(1, n):
        t = best[None] - pen
        back[i] = t.argmax(1)
        best = v[i] + t.max(1)
    k = np.empty(n, int)
    k[-1] = best.argmax()
    for i in range(n - 1, 0, -1):
        k[i-1] = back[i, k[i]]
    d = np.convolve(np.pad(off[k], stiff // 2, mode="edge"), np.ones(stiff) / stiff, "valid")
    return curve + np.outer(d, up)


def smile(curve, extend=.07):
    """Even out a snapped mouth line and let the corners taper off naturally."""
    a, b = curve[0], curve[-1]
    L = np.hypot(*(b - a))
    x = (b - a) / L
    y = np.array([-x[1], x[0]])
    u, v = (curve - a) @ x / L, (curve - a) @ y
    c = np.polyfit(u, v, 3)
    t = np.linspace(-extend, 1 + extend, 40)
    return a + np.outer(t * L, x) + np.outer(np.polyval(c, t), y)


def find_glasses(f, raw):
    """Look for a dark frame around both eyes and across the nose. Returns the rims or None."""
    p, up, right, w = f["p"], f["up"], f["right"], f["eye_w"]
    k = max(.035 * w, .6)
    line = cv2.GaussianBlur(raw, (0, 0), 3.5 * k) - cv2.GaussianBlur(raw, (0, 0), k)    # + on thin dark lines
    rims, score = [], []
    n, m = 72, 40
    a = np.linspace(0, 2 * np.pi, n, endpoint=False)
    for e, out in zip((p[36:42], p[42:48]), (-1, 1)):
        c = e.mean(0) - up * .1 * w
        d = np.outer(np.cos(a) * out, right) + np.outer(np.sin(a), up)      # a = 0 points to the temple
        r = np.linspace(.58, 1.4, m) * w
        v = np.stack([sample(line, c + d * np.stack([x * (1 - .18 * np.sin(a) ** 2)] * 2, 1)) for x in r], 1)
        q = np.clip(v / .10, -.5, 3)              # the frame is far darker than lashes or creases
        q = np.vstack([q, q, q])                    # go round three times, keep the middle lap
        cost = .03 * (np.arange(m)[:, None] - np.arange(m)[None]) ** 2
        best, back = q[0].copy(), np.zeros((3 * n, m), int)
        for i in range(1, 3 * n):
            t = best[None] - cost
            back[i] = t.argmax(1)
            best = q[i] + t.max(1)
        j = np.empty(3 * n, int)
        j[-1] = best.argmax()
        for i in range(3 * n - 1, 0, -1):
            j[i-1] = back[i, j[i]]
        j = j[n:2*n]
        rr = r[j] * (1 - .18 * np.sin(a) ** 2)
        rr = np.convolve(np.r_[rr[-3:], rr, rr[:3]], np.ones(7) / 7, "valid")
        rims.append(c + d * rr[:, None])
        hit = v[np.arange(n), j]
        score += [np.mean(hit > .025), np.mean(hit[np.r_[0:9, 28:44, 63:72]] > .025)]     # all round, sides only
    mid = (p[39] + p[42]) / 2 + np.outer(np.linspace(-.15, .45, 40) * w, up)
    bridge = np.mean([sample(line, mid + right * x * w).max() for x in (-.12, 0, .12)])
    return rims if min(score[0], score[2]) > .5 and bridge > .1 else None        # the bridge is the giveaway


def read_face(p, T, dark, raw):
    """Landmarks -> curves for eyelids, irises, brows, nose and mouth. None if too small to draw."""
    eye_w = np.hypot(*(p[39] - p[36])) / 2 + np.hypot(*(p[45] - p[42])) / 2
    if eye_w < 6 * PX:
        return None
    up = p[27] - p[8]
    up /= np.hypot(*up)
    right = np.array([-up[1], up[0]])
    f = dict(p=p, eye_w=eye_w, up=up, right=right, eyes=[], brows=[])
    for e in (p[36:42], p[42:48]):
        w, c = np.hypot(*(e[3] - e[0])), e.mean(0)
        line = snap(spline([e[0], e[1] + up*.03*w, e[2] + up*.03*w, e[3]]), dark, up, .12 * w)
        t = np.linspace(-.28, .28, 41)              # iris: darkest spot along the eye opening
        v = sample(dark, c + np.outer(t * w, right)) - .15 * np.abs(t)
        x = t[int(np.argmax(np.convolve(np.pad(v, 5, mode="edge"), np.ones(11) / 11, "valid")))] * w
        r = max(.21 * w, .9 * PX)
        k = int(np.argmin(np.abs((line - c) @ right - x)))
        m = line[k] - up * .75 * r
        rise = max(.2 * w, 1.8 * PX)
        crease = (line - c) * .9 + c + up * rise if .2 * w > 1.6 * PX else None
        f["eyes"].append(dict(w=w, c=c, lash=line, crease=crease, m=m, r=r,
                              low=spline([e[0], e[5], e[4], e[3]])))
    f["rims"] = find_glasses(f, raw)
    seen = []
    for b in (p[17:22], p[22:27]):
        b = snap(spline(b), dark, up, .15 * eye_w)
        d = sample(dark, b)                         # a brow is darker than the skin above AND below it
        seen.append((np.mean(d - sample(dark, b + up * .3 * eye_w)), np.mean(d - sample(dark, b - up * .2 * eye_w))))
        f["brows"].append(b)
    f["real_brows"] = min(x[0] for x in seen) > .11         # else only a shadow
    f["nose"] = spline(np.vstack([p[31] + up * .12 * eye_w, p[31:36], p[35] + up * .12 * eye_w]))
    f["gap"] = np.hypot(*(p[62] - p[66]))
    mid = np.vstack([p[48], (p[61]+p[67]) / 2, (p[62]+p[66]) / 2, (p[63]+p[65]) / 2, p[54]])
    f["mouth"] = smile(snap(spline(mid), dark, up, .16 * eye_w))
    q = lambda i: sample(T, p[i:i+3]).mean()
    f["shade"] = 1 if q(12) >= q(2) else -1         # which side of the face is in shadow
    return f


def calm_faces(T, g, faces, no, a):
    """Inside a face keep only the broad light and shadow. The features are drawn separately,
    so small creases (which turn into grins and wrinkles) are not needed."""
    H, W = T.shape
    T, g = T.copy(), g.copy()
    a.face = np.zeros((H, W), bool)
    for p in faces:
        eye_w = np.hypot(*(p[39] - p[36])) / 2 + np.hypot(*(p[45] - p[42])) / 2
        up = p[27] - p[8]
        up /= np.hypot(*up)
        c = p[:17].mean(0)
        hull = cv2.convexHull(np.vstack([(p[:17] - c) * .93 + c, p[17:27] + up * .5 * eye_w]).astype(np.float32))
        m = np.zeros((H, W), np.float32)
        cv2.fillPoly(m, [np.int32(hull)], 1.)
        a.face |= m > 0
        ok = m * (1 - no)                           # do not let feature darkness leak into the skin
        s = max(.28 * eye_w, PX)
        w = cv2.GaussianBlur(ok, (0, 0), s) + 1e-4
        soft = cv2.GaussianBlur(m, (0, 0), .12 * eye_w) * m
        t = cv2.GaussianBlur(T * ok, (0, 0), s) / w
        T = T * (1 - soft) + soft * np.clip((t - a.skin) / (1 - a.skin), 0, 1)
        if a.style == "flow":                       # no loose strokes on skin; beards still count
            a.no = np.maximum(a.no, ((soft > .5) & (t < .5)).astype(np.float32))
            top = np.zeros((H, W), np.uint8)
            cv2.fillPoly(top, [np.int32(cv2.convexHull(np.vstack([p[17:27], p[17:27] + up * 1.7 * eye_w]).astype(np.float32)))], 1)
            a.no = np.maximum(a.no, ((top > 0) & (cv2.GaussianBlur(T, (0, 0), PX) < .4)).astype(np.float32))
        g = g * (1 - soft) + soft * cv2.GaussianBlur(g * ok, (0, 0), s) / w
    return T.astype(np.float32), g.astype(np.float32)


def mask_strokes(mask, minlen, fill=True):
    """Dark shapes -> marker strokes: centre lines for thin parts, tight fill for fat parts."""
    mask = mask.astype(np.uint8)
    d = cv2.distanceTransform(np.pad(mask, 1), cv2.DIST_L2, 5)[1:-1, 1:-1]
    e, _ = trace(skeletonize(mask > 0))
    e = [t for t in e if not (length(t[2]) < 1.1 * PX and len(e) > 1)]
    out = [smooth(p, int(1.2 * PX)) for _, _, p in join(e, 60) if length(p) > minlen * PX]
    if fill:
        canvas = np.ones(mask.shape, np.uint8)
        for p in out: cv2.polylines(canvas, [np.int32(p * 16)], False, 0, 1, 8, 4)
        far = cv2.distanceTransform(canvas, cv2.DIST_L2, 5)
        out += [q for q in fill_lines((d > .45 * PX) & (far > .85 * PX), .9 * PX, 0) if length(q) > .6 * PX]
    return out


def real_features(f, raw):
    """Clean strokes whose size, tilt, openness and thickness are measured on this person."""
    H, W = raw.shape
    p, up, right, w = f['p'], f['up'], f['right'], f['eye_w']
    lum = G(raw, max(.3 * PX, .03 * w))
    base = G(raw, .5 * w)
    dark = np.clip(np.log(base + .05) - np.log(lum + .05), -.3, 1.2)       # darker than its surroundings
    out, whites = [], np.zeros((H, W), np.uint8)
    along = lambda q: (q - q[0]) @ right
    # eyes ------------------------------------------------------------
    for e, eye in zip((p[36:42], p[42:48]), f['eyes']):
        c, ew = e.mean(0), np.hypot(*(e[3] - e[0]))
        lash = snap(spline([e[0], e[1], e[2], e[3]], 10), dark, up, .07 * ew)
        low = spline([e[0], e[5], e[4], e[3]], 10)
        opening = max(((e[1] + e[2] - e[4] - e[5]) / 2) @ up, .12 * ew)
        t = np.linspace(-.3, .3, 41)                 # iris: darkest column through the opening
        col = np.mean([sample(dark, c + np.outer(t * ew, right) + up * h * opening) for h in (-.25, 0, .25)], 0) - .25 * np.abs(t)
        x = t[int(np.argmax(np.convolve(np.pad(col, 4, mode='edge'), np.ones(9) / 9, 'valid')))] * ew
        r = .22 * ew
        k = int(np.argmin(np.abs((lash - c) @ right - x)))
        top = (lash[k] - c) @ up
        ctr = c + right * x + up * (top - min(.8 * r, .55 * max(opening, r * .8)))
        out.append(lash)
        # iris: rows of a disc, clipped by both lids, so narrow eyes stay narrow
        lid = min(opening, 2 * r)
        rows = np.arange(top - .8 * PX, top - max(lid, 1.5 * PX) + .2 * PX, -.85 * PX)
        for h in rows:
            half = r * r - (h - (ctr - c) @ up) ** 2
            half = np.sqrt(half) - .4 * PX if half > 0 else 0
            half = max(half, .25 * PX)
            out.append(np.array([c + right * (x - half) + up * h, c + right * (x + half) + up * h]))
        if opening > 2.6 * PX:                       # lower lid only if there is room under the iris
            q = low - up * .35 * PX
            m = np.abs(along(q) / along(q)[-1] - .5) < .33
            if sample(dark, q[m]).mean() > .02: out.append(q[m])
        if not f['rims'] and .2 * ew > 1.6 * PX:     # crease where it really is
            cr = snap((lash - c) * .92 + c + up * .2 * ew, dark, up, .09 * ew)
            if ((cr - lash) @ up).min() > 1.5 * PX: out.append(cr)
        cv2.fillPoly(whites, [np.int32((e - c) * 1.3 + c)], 1)
    # brows: real thickness, tapering outwards --------------------------
    brows = []
    for b, outw in zip(f['brows'], (-1, 1)):
        d = sample(dark, b)
        if f['rims']:                       # behind a frame only if clearly above it
            r = f['rims'][0 if outw < 0 else 1]
            gap = np.array([min(np.hypot(*(r - q).T)) for q in b])
            if np.median(gap) < 1.6 * PX or np.mean((b - r.mean(0)) @ up) < 0: continue
        if d.mean() < .10 and not f['real_brows']: continue
        off = np.linspace(-.22, .22, 23) * w
        prof = np.stack([sample(dark, b + up * o) for o in off], 1)
        thick = float(np.mean((prof > .5 * max(d.mean(), .12)).sum(1)) * (off[1] - off[0]))
        n = int(np.clip(round(thick / (.9 * PX)), 1, 3))
        b = b if (b[-1] - b[0]) @ right * outw > 0 else b[::-1]             # inner end first
        brows.append((b, n))
    if len(brows) == 2:                              # both or neither
        n = round(np.mean([k for _, k in brows]))
        for b, _ in brows:
            for i in range(n):
                q = b + up * (i - (n - 1) / 2) * .9 * PX
                out.append(q[:int(len(q) * (1 - .22 * abs(i - (n - 1) / 2)))])
    if f['rims']:
        for r, end in zip(f['rims'], (p[0], p[16])):
            out.append(np.vstack([r, r[:1]]))
            t = end + up * ((r[0] - end) @ up)
            out.append(np.array([r[0] + (t - r[0]) * .12, t]))
        a, b = f['rims'][0][36], f['rims'][1][36]
        out.append(spline([a, (a + b) / 2 + up * .08 * w, b]))
    # nose: two nostrils and the wings, not one line --------------------
    mid = (p[31] + p[35]) / 2
    nw = np.hypot(*(p[35] - p[31]))
    for i, j, sg in ((31, 32, -1), (35, 34, 1)):
        q = p[i] * .25 + p[j] * .75
        g = np.stack(np.meshgrid(np.linspace(-.16, .16, 13), np.linspace(-.16, .16, 13)), -1).reshape(-1, 2) * nw
        cand = q + g[:, :1] * right + g[:, 1:] * up
        q = cand[int(np.argmax(sample(dark, cand) - 1.2 * np.hypot(*g.T) / nw))]
        half = max(.13 * nw, .5 * PX)
        out.append(np.array([q - right * half, q + right * half]))
        wing = p[i] + right * sg * .1 * nw
        out.append(spline([wing + up * .24 * nw, wing + right * sg * .05 * nw + up * .1 * nw, wing - right * sg * .03 * nw - up * .02 * nw], 8))
    # mouth --------------------------------------------------------------
    mw = np.hypot(*(p[54] - p[48]))
    if f['gap'] > 1.3 * PX:
        up_l = snap(spline(p[[48, 61, 62, 63, 54]], 10), dark, up, .04 * mw)
        up_l = smooth(up_l, 6); dn = smooth(spline(p[[48, 67, 66, 65, 54]], 10), 4)
        if ((up_l - dn) @ up)[len(dn) // 2] < 1.5 * PX: dn = dn - up * (1.5 * PX - ((up_l - dn) @ up)[len(dn) // 2]) * np.sin(np.linspace(0, np.pi, len(dn)))[:, None]
        out += [up_l, dn]
        cv2.fillPoly(whites, [np.int32(np.vstack([up_l, dn[::-1]]))], 1)
        lip = spline(p[[59, 58, 57, 56, 55]], 8) - up * .02 * mw
        if ((dn[len(dn) // 2] - lip[len(lip) // 2]) @ up) > 1.5 * PX: out.append(lip[3:-3])
    else:
        out.append(f['mouth'])
        lip = spline(p[[58, 57, 56]], 8)
        if ((f['mouth'][20] - lip[len(lip) // 2]) @ up) > 2 * PX and sample(dark, lip).mean() > .0: out.append((lip - lip.mean(0)) * .8 + lip.mean(0))
    # smile lines, only where the photo has them -------------------------
    folds = []
    for i, m, sg in ((31, 48, -1), (35, 54, 1)):
        a, b = p[i] + right * sg * .22 * nw + up * .04 * nw, p[m] + right * sg * .12 * mw + up * .04 * mw
        q = spline([a, (a + b) / 2 + right * sg * .035 * mw, b], 12)
        best = max(np.linspace(-.07, .09, 17) * mw * sg, key=lambda o: sample(dark, q + right * o).mean()
                   - .5 * (sample(dark, q + right * (o + .07 * mw)).mean() + sample(dark, q + right * (o - .07 * mw)).mean()))
        z = q + right * best
        rel = sample(dark, z).mean() - .5 * (sample(dark, z + right * .07 * mw).mean() + sample(dark, z - right * .07 * mw).mean())
        folds.append((rel, z[4:-4]))
    if f['gap'] > 1.3 * PX and min(r for r, _ in folds) > .012: out += [z for _, z in folds]
    return [np.asarray(q, float) for q in out if len(q) > 1], whites > 0


def face_hull(f, shape, grow=.97, top=.55):
    p, up, w = f['p'], f['up'], f['eye_w']
    c = p[:17].mean(0)
    m = np.zeros(shape, np.uint8)
    cv2.fillPoly(m, [np.int32(cv2.convexHull(np.vstack([(p[:17] - c) * grow + c, p[17:27] + up * top * w]).astype(np.float32)))], 1)
    return m > 0


# ---------- subject and outlines ----------
def subject_mask(img, faces, box=None, marks=()):
    """Cut the subject out (GrabCut), seeded by the faces or by a box. All in fractions of the picture.
    marks = (keep, radius, points) painted by hand; they always win.
    Returns a soft 0-1 mask on a small grid."""
    k = 420 / max(img.shape[:2])
    s = cv2.resize(img, None, fx=k, fy=k, interpolation=cv2.INTER_AREA)
    h, w = s.shape[:2]
    m = np.full((h, w), cv2.GC_PR_BGD, np.uint8)
    if box is None:
        big = np.ptp(faces[0][:, 0])
        faces = [p * (w, h) for p in faces if np.ptp(p[:, 0]) > .45 * big]          # everyone of similar size
        for p in faces:
            c, fw = p[:17].mean(0), np.ptp(p[:17, 0])
            chin, top = p[8, 1], p[17:27, 1].min()
            maybe, sure = np.zeros((h, w), np.uint8), np.zeros((h, w), np.uint8)
            cv2.ellipse(maybe, (int(c[0]), int((chin + top) / 2 - .15 * fw)), (int(.95 * fw), int(1.15 * fw)), 0, 0, 360, 1, -1)
            cv2.fillPoly(maybe, [np.int32([[c[0]-.6*fw, chin], [c[0]+.6*fw, chin], [min(w, c[0]+1.3*fw), h], [max(0, c[0]-1.3*fw), h]])], 1)
            cv2.fillPoly(sure, [np.int32(cv2.convexHull(p.astype(np.float32)))], 1)
            cv2.fillPoly(sure, [np.int32([[c[0]-.3*fw, chin], [c[0]+.3*fw, chin], [c[0]+.8*fw, h], [c[0]-.8*fw, h]])], 1)
            m[(maybe > 0) & (m != cv2.GC_FGD)] = cv2.GC_PR_FGD
            m[sure > 0] = cv2.GC_FGD
        top, chin = min(p[17:27, 1].min() - 1.2 * np.ptp(p[:17, 0]) for p in faces), min(p[8, 1] for p in faces)
        m[:int(max(2, top))] = cv2.GC_BGD
        for x in (slice(0, 5), slice(w - 5, w)):
            m[:int(chin), x] = cv2.GC_BGD
        fall = int(min(h - 1, max(p[8, 1] + .35 * np.ptp(p[:17, 0]) for p in faces)))
    else:
        x0, y0, x1, y1 = (np.array(box) * (w, h, w, h)).astype(int)
        m[:] = cv2.GC_BGD
        m[y0:y1, x0:x1] = cv2.GC_PR_FGD
        dx, dy = (x1 - x0) // 4, (y1 - y0) // 5
        m[y0+dy:y1-dy//2, x0+dx:x1-dx] = cv2.GC_FGD
    painted = np.full((h, w), 255, np.uint8)
    for keep, radius, pts in marks:
        q = np.int32(np.array(pts).reshape(-1, 2) * (w, h))
        cv2.polylines(painted, [q], False, int(keep), max(2, int(2 * radius * max(w, h))))
        cv2.circle(painted, tuple(map(int, q[0])), max(1, int(radius * max(w, h))), int(keep), -1)
    m[painted == 1], m[painted == 0] = cv2.GC_FGD, cv2.GC_BGD
    cv2.setRNGSeed(1)
    cv2.grabCut(s, m, None, np.zeros((1, 65)), np.zeros((1, 65)), 6, cv2.GC_INIT_WITH_MASK)
    fg = ((m == 1) | (m == 3)).astype(np.uint8)
    fg = cv2.morphologyEx(fg, cv2.MORPH_OPEN, np.ones((5, 5), np.uint8))
    n, lab, st, _ = cv2.connectedComponentsWithStats(fg)
    if n > 1:
        fg = np.isin(lab, 1 + np.flatnonzero(st[1:, 4] > .3 * st[1:, 4].max())).astype(np.uint8)
    fg = cv2.morphologyEx(fg, cv2.MORPH_CLOSE, np.ones((9, 9), np.uint8))
    if box is None:                                  # a body continues down to the bottom of the picture
        fg[fall:] = np.maximum.accumulate(fg[fall:], 0)
    fg[painted == 1], fg[painted == 0] = 1, 0
    return G(fg, 1.)


def silhouette(subj, raw):
    """The cutout's outline as clean open curves, leaving out where it runs along the picture border."""
    H, W = subj.shape
    m = G(np.pad(subj.astype(np.float32), 8, mode='edge'), 1.1 * PX)
    out = []
    for c in find_contours(m, .5):
        c = c[:, ::-1] - 8
        if length(c) < 25 * PX: continue
        s = np.r_[0, np.cumsum(np.hypot(*np.diff(c, axis=0).T))]; u = np.arange(0, s[-1], 1.)
        c = np.stack([np.interp(u, s, c[:, i]) for i in (0, 1)], 1)
        b = 1.6 * PX
        ok = (c[:, 0] > b) & (c[:, 1] > b) & (c[:, 0] < W - b) & (c[:, 1] < H - b)
        if ok.all(): out.append(smooth(c, 2 * PX)); continue
        k = int(np.argmin(ok)); c, ok = np.roll(c, -k, 0), np.roll(ok, -k)      # start on the border
        out += [smooth(c[i:j], 2 * PX) for i, j in runs(ok, 1, 0, 6 * PX)]
    return out


def jawline(f, T, raw):
    """Chin and jaw where skin meets skin (or light clothes); a beard already draws its own edge."""
    q = spline(f['p'][1:16], 8)
    ok = G(T, .8 * PX)
    ok = sample(ok, q + (q.mean(0) - q) * .06) < .4
    return [smooth(q[i:j], PX) for i, j in runs(ok, float(length(q) / len(q)), 0, 5 * PX)]


def outlines(g, raw, keepout, subject, budget):
    """The strongest long edges, plus round details such as a clock face."""
    H, W = g.shape
    s = G(raw, .8 * PX)
    gx, gy = cv2.Sobel(s, cv2.CV_32F, 1, 0), cv2.Sobel(s, cv2.CV_32F, 0, 1)
    mag = np.hypot(gx, gy)
    e = cv2.Canny(np.int16(gx * 2000), np.int16(gy * 2000), float(np.percentile(mag, 86)) * 2000, float(np.percentile(mag, 95)) * 2000, L2gradient=True) > 0
    e &= ~keepout
    if subject is not None:
        e &= cv2.dilate(subject.astype(np.uint8), np.ones((2*PX+1,)*2)) > 0
    rounds = []
    small = np.uint8(np.clip(G(raw, .3 * PX) * 255, 0, 255))
    c = cv2.HoughCircles(small, cv2.HOUGH_GRADIENT, 1, 12 * PX, param1=120, param2=34, minRadius=int(3 * PX), maxRadius=int(12 * PX))
    if c is not None:
        yy, xx = np.mgrid[:H, :W]
        for x, y, r in c[0][:3]:
            if keepout[min(H-1, int(y)), min(W-1, int(x))] or (subject is not None and not subject[min(H-1, int(y)), min(W-1, int(x))]): continue
            d = np.hypot(xx - x, yy - y)
            inn, ring = raw[d < .75 * r].mean(), raw[(d > 1.25 * r) & (d < 1.7 * r)].mean()
            if inn - ring < .12: continue            # only light discs on a darker wall
            a = np.linspace(0, 2 * np.pi, 60)
            rounds.append((x, y, r))
            circ = [np.stack([x + r * np.cos(a), y + r * np.sin(a)], 1)]
            dark = (G(raw, .3 * PX) < inn - .1) & (d < .62 * r)
            lab_n, lab, st, _ = cv2.connectedComponentsWithStats(dark.astype(np.uint8))
            if lab_n > 1:
                h = lab == 1 + st[1:, 4].argmax()
                circ += mask_strokes(h, 1.2, fill=False)
            rounds[-1] = (x, y, r, circ)
            e &= d > 1.5 * r
    t, _ = trace(skeletonize(e))
    L = [smooth(p, 2 * PX) for _, _, p in join([q for q in t if length(q[2]) > PX], 40)]
    L = [p for p in L if length(p) > 10 * PX]
    L.sort(key=lambda p: -sample(mag, p).mean() * length(p) ** .5)
    out, used, taken = [], 0, np.zeros((H, W), bool)
    for p in L:                                      # strongest first, never two side by side
        ok = sample(taken.astype(np.float32), p) < .5
        for b, q in runs(ok, 1, 0, 5 * PX):
            z = p[b:q]
            if length(z) < 6 * PX: continue
            out.append(z); used += length(z)
        taken = taken | near([p], (H, W), 2.0)
        if used > budget * PX: break
    disc = np.zeros((H, W), bool)
    yy, xx = np.mgrid[:H, :W]
    for x, y, r, circ in rounds:
        out += circ
        disc |= np.hypot(xx - x, yy - y) < r
    return out, disc


# ---------- style: poster ----------
def poster(T, g, a):
    """Three flat tones: bare board, stripes, solid black."""
    S = cv2.GaussianBlur(T, (0, 0), .8 * PX)
    big = 6 * PX * PX
    R = S[a.region] if a.region.any() else S
    hi = max(.62, float(np.quantile(R, .74)))       # at most about a quarter solid black
    lo = max(.3, min(float(np.quantile(R, .42)), .5))
    dark = drop_small(S > hi, big)
    dark = ~drop_small(~dark, big)
    mid = drop_small(S > lo, 2 * big)
    dark, mid = dark & (a.no < .5), mid & (a.no < .5)
    out = []
    pad = np.pad(dark, 1).astype(np.uint8)
    ins = cv2.distanceTransform(pad, cv2.DIST_L2, 5)[1:-1, 1:-1]
    for c in find_contours(np.pad(cv2.GaussianBlur(ins, (0, 0), .3 * PX), 1), .5 * PX):   # crisp edge first
        if length(c) > 5 * PX:
            out.append(simplify(c[:, ::-1] - 1, .2))
    out += fill_lines(ins > 1.35 * PX, .95 * PX, -1)
    outd = cv2.distanceTransform((~dark).astype(np.uint8), cv2.DIST_L2, 5)
    e = cv2.erode(mid.astype(np.uint8), np.ones((3, 3), np.uint8)) > 0
    out += fill_lines(e & (outd > 1.2 * PX), 2.9 * PX, -1)
    return out


# ---------- style: flow ----------
def flow_field(g):
    """Direction along edges, from structure tensors at several scales."""
    g = cv2.GaussianBlur(g, (0, 0), .7 * PX)
    gx, gy = cv2.Scharr(g, cv2.CV_32F, 1, 0), cv2.Scharr(g, cv2.CV_32F, 0, 1)
    xx = yy = xy = 0
    for s, wt in ((1.2, 1.0), (4.0, 1.), (10., .8), (25., .5)):
        f = lambda m: cv2.GaussianBlur(m, (0, 0), s * PX)
        xx, yy, xy = xx + wt * f(gx * gx), yy + wt * f(gy * gy), xy + wt * f(gx * gy)
    yy = yy + 3e-3 * np.percentile(xx + yy, 90)     # weak pull to horizontal in flat areas
    th = .5 * np.arctan2(2 * xy, xx - yy) + np.pi / 2
    c, s = np.cos(2 * th), np.sin(2 * th)           # smooth as a line field, not vectors
    m = np.sqrt((xx - yy) ** 2 + 4 * xy ** 2) / (xx + yy + 1e-12) + .05
    c, s = (cv2.GaussianBlur((q * m).astype(np.float32), (0, 0), 1.2 * PX) for q in (c, s))
    th = .5 * np.arctan2(s, c)
    return np.cos(th).astype(np.float32), np.sin(th).astype(np.float32)


def kernel(fine, coarse, mix):
    r = int(3 * coarse) + 1
    y, x = np.mgrid[-r:r + 1, -r:r + 1].astype(np.float32)
    g = lambda s: np.exp(-(x * x + y * y) / (2 * s * s)) / (2 * np.pi * s * s)
    k = mix * g(fine) + (1 - mix) * g(coarse)
    return (k / k.sum()).astype(np.float32)


@njit(nogil=True, cache=True, fastmath=True)
def draw(D, F, M, room, fx, fy, K, pen, step, gap, stop, minlen, minfocus, maxlen, seed):
    """D is the running 'ink still missing' map, blurred the way an eye blurs it."""
    h, w = D.shape
    r = K.shape[0] // 2
    near = np.full((h, w), 1e6, np.float32)         # distance to the closest stroke so far
    rg = int(room.max()) + 1
    np.random.seed(seed)
    order = np.random.permutation(h * w)
    out = []
    m = int(pen)
    buf = np.empty((2, maxlen + 2, 2), np.float32)
    for level in (.85, .7, .58, .48, .4, .33, .27, .22, .18, .15, .12, .1, .08, .06, .045):
        if level < stop:
            break
        for idx in order:
            y0, x0 = idx // w, idx % w
            if M[y0, x0] > .5 or D[y0, x0] < level or near[y0, x0] < room[y0, x0] or not (m <= x0 < w - m and m <= y0 < h - m):
                continue
            n = [0, 0]
            total = 0
            for side in range(2):
                x, y = float(x0), float(y0)
                sx, sy = fx[y0, x0], fy[y0, x0]
                if side:
                    sx, sy = -sx, -sy
                while total < maxlen:
                    iy, ix = int(y + .5), int(x + .5)
                    vx, vy = fx[iy, ix], fy[iy, ix]
                    if vx * sx + vy * sy < 0:
                        vx, vy = -vx, -vy
                    vx, vy = .65 * sx + .35 * vx, .65 * sy + .35 * vy
                    q = (vx * vx + vy * vy) ** .5 + 1e-9
                    vx, vy = vx / q, vy / q
                    # try small steering changes, prefer where ink is missing
                    best, bx, by = -1e9, vx, vy
                    for t in (-.3, -.15, 0., .15, .3):
                        ux, uy = vx - t * vy, vy + t * vx
                        px, py = int(x + 2.5 * step * ux + .5), int(y + 2.5 * step * uy + .5)
                        if 0 <= px < w and 0 <= py < h and near[py, px] >= .85 * room[py, px]:
                            s = D[py, px] - .25 * abs(t)
                            if s > best:
                                best, bx, by = s, ux, uy
                    q = (bx * bx + by * by) ** .5
                    sx, sy = bx / q, by / q
                    x, y = x + step * sx, y + step * sy
                    ix, iy = int(x + .5), int(y + .5)
                    if not (m <= ix < w - m and m <= iy < h - m):
                        break
                    if M[iy, ix] > .5 or near[iy, ix] < .8 * room[iy, ix] or near[iy, ix] < gap \
                            or D[iy, ix] < max(stop * .6, level * (.3 + .25 * F[iy, ix])):
                        break
                    # do not curl back onto ourselves
                    hit = False
                    for sd in range(side + 1):
                        lim = n[sd] - (int(3 * gap / step) if sd == side else 0)
                        beg = int(3 * gap / step) - n[side] if sd != side else 0
                        for i in range(max(0, beg), lim, 2):
                            if (buf[sd, i, 0] - x) ** 2 + (buf[sd, i, 1] - y) ** 2 < gap * gap:
                                hit = True
                                break
                        if hit:
                            break
                    if hit:
                        break
                    buf[side, n[side], 0], buf[side, n[side], 1] = x, y
                    n[side] += 1
                    total += 1
            if total * step < minlen + (minfocus - minlen) * F[y0, x0]:
                continue
            pts = np.empty((total + 1, 2), np.float32)
            for i in range(n[1]):
                pts[i] = buf[1, n[1] - 1 - i]
            pts[n[1], 0], pts[n[1], 1] = x0, y0
            for i in range(n[0]):
                pts[n[1] + 1 + i] = buf[0, i]
            amt = pen * step
            for i in range(total + 1):
                cx, cy = int(pts[i, 0] + .5), int(pts[i, 1] + .5)
                for yy in range(max(0, cy - r), min(h, cy + r + 1)):
                    for xx in range(max(0, cx - r), min(w, cx + r + 1)):
                        D[yy, xx] -= amt * K[yy - cy + r, xx - cx + r]
                for yy in range(max(0, cy - rg), min(h, cy + rg + 1)):
                    for xx in range(max(0, cx - rg), min(w, cx + rg + 1)):
                        d = ((yy - cy) ** 2 + (xx - cx) ** 2) ** .5
                        if d < near[yy, xx]:
                            near[yy, xx] = d
            out.append(pts)
    return out


def tidy(p):
    p = p.astype(np.float64)
    if len(p) > 6:                                  # light smoothing, ends stay put
        q = np.vstack([2 * p[0] - p[3:0:-1], p, 2 * p[-1] - p[-2:-5:-1]])
        k = np.array([1, 6, 15, 20, 15, 6, 1]) / 64
        p = np.stack([np.convolve(q[:, i], k, "valid") for i in (0, 1)], 1)
    return cv2.approxPolyDP(p.astype(np.float32)[:, None], .18, False)[:, 0].astype(np.float64)


def flow(T, g, a):
    """Long strokes that follow the shapes, like hair or van Gogh's skies."""
    fx, fy = flow_field(g)
    K = kernel(.7 * PX, 2.2 * PX, .6)
    D = cv2.filter2D(T * .85, -1, K, borderType=cv2.BORDER_REFLECT)
    room = np.clip(PX / np.maximum(cv2.GaussianBlur(T, (0, 0), .5 * PX), .02) * .85, 1.25 * PX, 9 * PX)
    zero = np.zeros_like(T)
    s = draw(D, zero, a.no, room.astype(np.float32), fx, fy, K, float(PX), 1.5, 1.25 * PX, .07, 6. * PX, 6. * PX, 4000, 1)
    return [tidy(p) for p in s]


# ---------- style: one line ----------
@njit(nogil=True, cache=True)
def edge_cost(P, sid, i, j, C):
    """Length of a hop, made expensive where it would show up on bright areas."""
    if sid[i] >= 0 and sid[i] == sid[j] and abs(i - j) == 1:
        return -1e4                                 # consecutive points of an eye or mouth stay joined
    dx, dy = P[j, 0] - P[i, 0], P[j, 1] - P[i, 1]
    d = (dx * dx + dy * dy) ** .5
    n = min(24, int(d / PX) + 1)
    t = 0.
    for k in range(n):
        f = (k + .5) / n
        t += C[int(P[i, 1] + f * dy), int(P[i, 0] + f * dx)]
    return d * t / n


@njit(nogil=True, cache=True)
def improve(P, sid, tour, nb, C, sweeps):
    """2-opt plus moving short runs of points, on the brightness-aware cost."""
    n, K = nb.shape
    pos = np.empty(n, np.int64)
    for i in range(n):
        pos[tour[i]] = i
    cn = np.empty((n, K))
    for i in range(n):
        for k in range(K):
            cn[i, k] = edge_cost(P, sid, i, nb[i, k], C)

    def flip(lo, hi):
        while lo < hi:
            a, b = tour[lo], tour[hi]
            tour[lo], tour[hi] = b, a
            pos[b], pos[a] = lo, hi
            lo += 1
            hi -= 1

    for _ in range(sweeps):
        gain = 0.
        for c in range(n):
            for side in (1, -1):
                i = pos[c]
                k = i + side
                if k < 0 or k >= n:
                    continue
                nx = tour[k]
                dc = edge_cost(P, sid, c, nx, C)
                for q in range(K):
                    if cn[c, q] >= dc:
                        continue
                    m = nb[c, q]
                    j = pos[m]
                    l = j + side
                    if m == nx or l < 0 or l >= n:
                        continue
                    g = dc + edge_cost(P, sid, m, tour[l], C) - cn[c, q] - edge_cost(P, sid, nx, tour[l], C)
                    if g > 1e-6:
                        if side == 1:
                            flip(min(i, j) + 1, max(i, j))
                        else:
                            flip(min(i, j), max(i, j) - 1)
                        gain += g
                        break
            for ln in (1, 2, 3):                    # move a short run next to a neighbour
                i = pos[c]
                e = i + ln - 1
                if i < 1 or e >= n - 1:
                    continue
                a, z, b = tour[i-1], tour[e], tour[e+1]
                out = edge_cost(P, sid, a, c, C) + edge_cost(P, sid, z, b, C) - edge_cost(P, sid, a, b, C)
                done = False
                for q in range(K):
                    if cn[c, q] >= out:
                        continue
                    m = nb[c, q]
                    j = pos[m]
                    if i - 1 <= j <= e + 1:
                        continue
                    for l in (j - 1, j + 1):
                        if l < 0 or l >= n or i <= l <= e:
                            continue
                        o = tour[l]
                        g = out - cn[c, q] - edge_cost(P, sid, z, o, C) + edge_cost(P, sid, m, o, C)
                        if g > 1e-6:                # do it as three reversals
                            r = max(j, l)
                            if r > e:
                                keep = l > j        # c must end up touching m
                                flip(i, e); flip(e + 1, r - 1); flip(i, r - 1)
                                if tour[pos[m] - 1] != c and pos[m] + 1 < n and tour[pos[m] + 1] != c:
                                    lo = min(pos[c], pos[z])
                                    flip(lo, lo + ln - 1)
                            else:
                                lo = min(j, l) + 1
                                flip(lo, i - 1); flip(i, e); flip(lo, e)
                                if tour[pos[m] - 1] != c and pos[m] + 1 < n and tour[pos[m] + 1] != c:
                                    lo = min(pos[c], pos[z])
                                    flip(lo, lo + ln - 1)
                            gain += g
                            done = True
                            break
                    if done:
                        break
                if done:
                    break
        if gain < 1:
            break
    return tour


@njit(nogil=True, cache=True)
def uncross(P, sid, tour, cell):
    """Reverse stretches of the route until no two hops cross. Each hop is only compared with
    hops in the same grid cells, which is what makes this fast."""
    n=len(tour); W=int(P[:,0].max()/cell)+2; H=int(P[:,1].max()/cell)+2
    pos=np.empty(n,np.int64)
    for i in range(n): pos[tour[i]]=i
    o=lambda p,q,r:(P[q,0]-P[p,0])*(P[r,1]-P[p,1])-(P[q,1]-P[p,1])*(P[r,0]-P[p,0])
    fixed=lambda a,b: sid[a]>=0 and sid[a]==sid[b] and abs(a-b)==1
    for sweep in range(60):
        A=tour[:-1].copy(); B=tour[1:].copy(); cnt=np.zeros(W*H+1,np.int64)
        for turn in range(2):
            if turn==1:
                s=0
                for c in range(W*H+1): t=cnt[c]; cnt[c]=s; s+=t
                start=cnt.copy(); items=np.empty(s,np.int64)
            for i in range(n-1):
                a,b=A[i],B[i]
                for y in range(int(min(P[a,1],P[b,1])/cell),int(max(P[a,1],P[b,1])/cell)+1):
                    for x in range(int(min(P[a,0],P[b,0])/cell),int(max(P[a,0],P[b,0])/cell)+1):
                        if turn==0: cnt[y*W+x]+=1
                        else: items[cnt[y*W+x]]=i; cnt[y*W+x]+=1
        found=0
        for c in range(W*H):
            for u in range(start[c],cnt[c]):
                for v in range(u+1,cnt[c]):
                    a,b,p,q=A[items[u]],B[items[u]],A[items[v]],B[items[v]]
                    if a==p or a==q or b==p or b==q: continue
                    if o(a,b,p)*o(a,b,q)<0 and o(p,q,a)*o(p,q,b)<0:
                        i,j=min(pos[a],pos[b]),min(pos[p],pos[q])
                        if abs(pos[a]-pos[b])!=1 or abs(pos[p]-pos[q])!=1: continue   # already changed this sweep
                        if i>j: i,j=j,i
                        if fixed(tour[i],tour[i+1]) or fixed(tour[j],tour[j+1]): continue
                        lo,hi=i+1,j
                        while lo<hi:
                            x,y=tour[lo],tour[hi]; tour[lo],tour[hi]=y,x; pos[y],pos[x]=lo,hi; lo+=1; hi-=1
                        found+=1
        if not found: break
    return tour


@njit(nogil=True, cache=True)
def spread(pts, D, turns):
    """Lloyd relaxation: move every dot to the middle of the ink it is responsible for."""
    h, w = D.shape
    n = len(pts)
    cell = max(2., (h * w / max(n, 1)) ** .5)
    gw, gh = int(w / cell) + 1, int(h / cell) + 1
    for _ in range(turns):
        start = np.zeros(gw * gh + 1, np.int64)
        key = np.empty(n, np.int64)
        for i in range(n):
            key[i] = min(gh - 1, max(0, int(pts[i, 1] / cell))) * gw + min(gw - 1, max(0, int(pts[i, 0] / cell)))
            start[key[i] + 1] += 1
        for c in range(gw * gh):
            start[c + 1] += start[c]
        fill, item = start.copy(), np.empty(n, np.int64)
        for i in range(n):
            item[fill[key[i]]] = i
            fill[key[i]] += 1
        sx, sy, sw = np.zeros(n), np.zeros(n), np.zeros(n)
        for y in range(h):
            for x in range(w):
                v = D[y, x]
                if v <= 0:
                    continue
                cx, cy = int(x / cell), int(y / cell)
                best, bi, ring = 1e18, -1, 0
                while ring < gw + gh:               # look in wider and wider rings of cells
                    if bi >= 0 and ((ring - 1) * cell) ** 2 > best:
                        break
                    for gy in range(max(0, cy - ring), min(gh, cy + ring + 1)):
                        edge = abs(gy - cy) == ring
                        for gx in range(max(0, cx - ring), min(gw, cx + ring + 1)):
                            if not edge and abs(gx - cx) != ring:
                                continue
                            c = gy * gw + gx
                            for k in range(start[c], start[c + 1]):
                                i = item[k]
                                d = (pts[i, 0] - x) ** 2 + (pts[i, 1] - y) ** 2
                                if d < best:
                                    best, bi = d, i
                    ring += 1
                sx[bi] += v * x; sy[bi] += v * y; sw[bi] += v
        for i in range(n):
            if sw[i] > 0:
                pts[i, 0], pts[i, 1] = sx[i] / sw[i], sy[i] / sw[i]
    return pts


@njit(nogil=True, cache=True)
def find(root, i):
    while root[i] != i:
        root[i] = root[root[i]]
        i = root[i]
    return i


@njit(nogil=True, cache=True)
def add_links(root, deg, link, I, J):
    for k in range(len(I)):
        i, j = I[k], J[k]
        if i != j and deg[i] < 2 and deg[j] < 2:
            a, b = find(root, i), find(root, j)
            if a != b:
                root[a] = b
                link[i, deg[i]], link[j, deg[j]] = j, i
                deg[i] += 1
                deg[j] += 1


@njit(nogil=True, cache=True)
def hop_costs(P, sid, I, J, C):
    out = np.empty(len(I))
    for k in range(len(I)):
        out[k] = edge_cost(P, sid, I[k], J[k], C)
    return out


@njit(nogil=True, cache=True)
def walk(link, deg):
    n = len(deg)
    i = 0
    while deg[i] > 1:
        i += 1
    tour, prev = np.empty(n, np.int64), -1
    for k in range(n):
        tour[k] = i
        nx = link[i, 0] if link[i, 0] != prev else link[i, 1]
        prev, i = i, nx
    return tour


def first_route(P, sid, nb, C):
    """Join the cheapest hops first, then link the loose ends."""
    n = len(P)
    root, deg, link = np.arange(n), np.zeros(n, np.int64), np.full((n, 2), -1, np.int64)
    k = np.flatnonzero((sid[:-1] >= 0) & (sid[:-1] == sid[1:]))
    add_links(root, deg, link, k, k + 1)
    I, J = np.repeat(np.arange(n), nb.shape[1]), nb.ravel()
    while True:
        c = hop_costs(P, sid, I, J, C)
        o = np.argsort(c, kind="stable")
        add_links(root, deg, link, I[o], J[o])
        loose = np.flatnonzero(deg < 2)
        comp = np.array([find(root, i) for i in loose])
        if len(np.unique(comp)) == 1:
            return walk(link, deg)
        m = min(12, len(loose))
        q = cKDTree(P[loose]).query(P[loose], m)[1].reshape(len(loose), m)
        a, b = np.repeat(np.arange(len(loose)), m), q.ravel()
        ok = comp[a] != comp[b]
        if not ok.any():                            # neighbours all in the same piece: take the nearest other end
            other = np.flatnonzero(comp != comp[0])
            d = np.hypot(*(P[loose[other]] - P[loose[0]]).T)
            a, b, ok = np.array([0]), other[[d.argmin()]], np.array([True])
        I, J = loose[a[ok]], loose[b[ok]]


def one_line(T, pieces, loose, no, skin, brow, face, passes):
    """Scatter dots (denser = darker), join them into one route, compare with the picture, correct.
    The marker lifts only where the line would show on white. `pieces` are woven into the route."""
    H, W = T.shape
    s = 2                                           # place dots at half size for speed
    want = np.clip((T - .05) / .9, 0, 1)
    want[no] = 0
    n, lab, st, _ = cv2.connectedComponentsWithStats((G(want, .7 * PX) > .07).astype(np.uint8))
    small = st[:, 4] < 45 * PX * PX                 # islands of tone not worth the trip
    small[0] = False
    want[small[lab]] = 0
    if want.max() <= 0 and not pieces:
        return loose
    empty = (G(want, .6 * PX) < .05) | no
    C = (1 + 6 * (1 - np.clip(G(T, .6 * PX), 0, 1)) ** 2 + 30 * empty + 30 * skin
         + 60 * near(pieces + loose, (H, W), .9)).astype(np.float64)
    guard = (empty * 1. + skin * 1.).astype(np.float64)
    fixed, sid = [np.zeros((0, 2))], []
    for k, f in enumerate(pieces):
        L = np.r_[0, np.cumsum(np.hypot(*np.diff(f, axis=0).T))]
        m = max(2, int(L[-1] / (.9 * PX)) + 1)
        u = np.linspace(0, L[-1], m)
        fixed.append(np.stack([np.interp(u, L, f[:, i]) for i in (0, 1)], 1))
        sid += [k] * m
    fixed = np.vstack(fixed)
    level, goal, best = np.clip(want, 0, .9).astype(np.float32), G(want, 1.8 * PX), None
    for turn in range(passes):
        rng = np.random.default_rng(1)
        D = cv2.resize(level, (W // s, H // s), interpolation=cv2.INTER_AREA)
        m = int(PX / s) + 1
        D[:m] = D[-m:] = 0
        D[:, :m] = D[:, -m:] = 0
        D = np.where(D < .05, 0, D).astype(np.float64) ** 2        # line length grows with sqrt(dot density)
        ys, xs = np.nonzero(D)
        w = D[ys, xs]
        n = min(int(D.sum() * (s / PX) ** 2 / .85), len(w))
        pts = np.stack([xs, ys], 1)[rng.choice(len(w), n, False, w / w.sum())] + rng.random((n, 2)) - .5 if n else np.zeros((0, 2))
        if n:
            pts = spread(pts, D, 14)
        P = np.clip(np.vstack([fixed, pts * s]), PX, [W - PX - 1, H - PX - 1])
        if len(P) < 4:
            return pieces + loose
        ids = np.r_[np.array(sid, int), np.full(len(pts), -1)].astype(np.int64)
        # only free dots and the two ends of each piece may be linked to, never the middle of a line
        tips = np.flatnonzero((ids < 0) | (ids != np.r_[-2, ids[:-1]]) | (ids != np.r_[ids[1:], -2]))
        q = tips[cKDTree(P[tips]).query(P, min(11, len(tips)))[1]]
        own = q == np.arange(len(P))[:, None]       # drop each point itself (or its last neighbour)
        own[~own.any(1), -1] = True
        nb = q[~own].reshape(len(P), -1).astype(np.int64)
        tour = uncross(P, ids, improve(P, ids, first_route(P, ids, nb, C), nb, C, 80), 2. * PX)
        ink = np.zeros((H, W), np.uint8)
        cv2.polylines(ink, [np.int32(round_corners(P[tour]) * 16)], False, 1, PX, 8, 4)
        got = G(ink, 1.8 * PX)
        miss = float(np.abs(got - goal).mean())
        if best is None or miss < best[0]:
            best = (miss, P, ids, tour)
        level = np.clip(level + .8 * (goal - got) * (want > .02), 0, .98).astype(np.float32)
    _, P, ids, tour = best
    shows = hop_costs(P, ids, tour[:-1], tour[1:], guard) / PX
    out = []
    for t in np.split(tour, np.flatnonzero(shows > 2.5) + 1):
        if len(t) < 2:
            continue
        q = round_corners(P[t])
        c = tuple(np.int32(q.mean(0)))[::-1]
        stray = length(q) < (80 if brow[c] else 45 if face[c] or skin[c] else 9) * PX         # no lone marks on bare skin
        if (ids[t] >= 0).any() or not stray:
            out.append(q)
    return out + loose


# ---------- putting it together ----------
def analyse(img, faces, mask, crop, size, pen):
    """Everything that does not depend on style or switches.
    faces, crop (x0, y0, x1, y1) and mask are in fractions of the full photo."""
    h, w = img.shape[:2]
    x0, y0, x1, y1 = crop
    a, b, c, d = int(round(x0 * w)), int(round(y0 * h)), int(round(x1 * w)), int(round(y1 * h))
    part = img[b:d, a:c]
    if np.ptp(np.percentile(cv2.cvtColor(part, cv2.COLOR_BGR2GRAY), [1, 99])) < 8:
        raise PictureError("This picture is almost one flat color, so there is nothing to draw.")
    W, H = int(round(size[0] / pen * PX)), int(round(size[1] / pen * PX))
    o = SimpleNamespace(**TONE)
    T, g = auto_tone(part, W, H, o)
    raw = cv2.cvtColor(cv2.resize(part, (W, H), interpolation=cv2.INTER_AREA if W < part.shape[1] else cv2.INTER_CUBIC),
                       cv2.COLOR_BGR2GRAY).astype(np.float32) / 255
    dark = G(1 - g, .8 * PX)
    found, tiny = [], 0
    for p in faces:
        q = (p - (x0, y0)) / (x1 - x0, y1 - y0) * (W, H)
        if not ((q[:, 0] > 0) & (q[:, 1] > 0) & (q[:, 0] < W) & (q[:, 1] < H)).mean() > .95:
            continue
        f = read_face(q, T, dark, raw)
        tiny += f is None
        if f:
            f["real_brows"] = f["real_brows"] and not f["rims"]
            found.append(f)
    subj = None
    if mask is not None:
        mh, mw = mask.shape
        A = np.float32([[mw * (x1 - x0) / W, 0, x0 * mw], [0, mh * (y1 - y0) / H, y0 * mh]])
        m = cv2.warpAffine(np.float32(mask), A, (W, H), flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP, borderMode=cv2.BORDER_REPLICATE)
        subj = G(m, 1.2 * PX) > .5
        if not subj.any():
            subj = None
    return dict(T=T, g=g, raw=raw, found=found, subj=subj, size=size, pen=pen, tiny=tiny)


def layer(A, style, outlined, which, quality="final"):
    """Strokes for one layer, in millimetres."""
    T, g, raw, found, subj = A["T"], A["g"], A["raw"], A["found"], A["subj"]
    H, W = T.shape
    o = SimpleNamespace(**TONE, style=style, face=np.zeros((H, W), bool))
    edge = silhouette(subj, raw) if subj is not None else []
    region = subj if subj is not None else np.ones((H, W), bool)
    if which == "background":
        if subj is None:
            return []
        region = ~subj
        found = []
    feats, no = [], np.zeros((H, W), bool)
    for f in found:                                  # eyes, brows, nose and mouth, measured on the photo
        s, whites = real_features(f, raw)
        feats += s
        q = np.vstack([f["p"][31:36], f["p"][48:60]])
        c = q.mean(0)
        lip = np.zeros((H, W), np.uint8)
        cv2.fillPoly(lip, [np.int32(cv2.convexHull(((q - c) * 1.15 + c).astype(np.float32)))], 1)
        no |= whites | ((lip > 0) & (G(T, 2 * PX) < .5))           # clean skin there, unless there is a beard
    no |= near(feats, (H, W), 1.35)
    o.no = no.astype(np.float32)
    T, g = calm_faces(T, g, [f["p"] for f in found], o.no, o)
    T = np.where(region, T, 0).astype(np.float32)
    lines, disc = [], np.zeros((H, W), bool)
    if which == "subject" and outlined:
        keep = near(edge, (H, W), 2.4)
        for f in found:
            keep |= face_hull(f, (H, W), 1., 1.)
        lines, disc = outlines(g, raw, keep, subj, 7 * W / PX)
        lines = [q for f in found for q in jawline(f, T, raw)] + lines
    if which == "subject":
        lines = lines + edge
    o.no = np.maximum(o.no, (near(lines if which == "subject" else edge, (H, W), 1.35) | disc | near(feats, (H, W), 1.)).astype(np.float32))
    skin, brow = o.face & (T < .2), np.zeros((H, W), bool)
    for f in found:                                  # bare foreheads stay bare
        p, m = f["p"], np.zeros((H, W), np.uint8)
        cv2.fillPoly(m, [np.int32(cv2.convexHull(np.vstack([p[[0, 1, 15, 16]], p[17:27], p[18:26] + f["up"] * .95 * f["eye_w"]]).astype(np.float32)))], 1)
        bare = (m > 0) & (G(T, 1.2 * PX) < .55)
        o.no[bare] = 1
        skin |= bare
        high = np.zeros((H, W), np.uint8)
        cv2.fillPoly(high, [np.int32(cv2.convexHull(np.vstack([p[17:27], p[18:26] + f["up"] * 2.1 * f["eye_w"]]).astype(np.float32)))], 1)
        brow |= high > 0
    o.region = region
    if style == "oneline":
        s = one_line(T, chain(lines, 2 * PX), chain(feats, 1.6 * PX), o.no > .5, skin, brow, o.face, 1 if quality == "draft" else 3)
    else:
        s = dict(flow=flow, poster=poster)[style](T, g, o) + feats + lines
    s = [np.asarray(p, float) for p in s if len(p) > 1]
    if not s:
        return []
    seq, flip = sort_strokes(np.array([p[0] for p in s]), np.array([p[-1] for p in s]))
    k = A["pen"] / PX
    return [np.clip(simplify(s[i][::-1] if f else s[i], .2), PX / 2, [W - PX / 2, H - PX / 2]) * k for i, f in zip(seq, flip)]


def warm_up():
    """Compile the fast parts once (about a minute the very first time, then a second or two)."""
    y, x = np.mgrid[:120, :100].astype(np.float32)
    img = np.uint8(np.clip(255 - 200 * np.exp(-((x - 50) ** 2 + (y - 60) ** 2) / 900), 0, 255))
    A = analyse(cv2.cvtColor(img, cv2.COLOR_GRAY2BGR), [], None, (0, 0, 1, 1), (250, 300), 5)
    for s in ("oneline", "flow", "poster"):
        layer(A, s, True, "subject", "draft")
