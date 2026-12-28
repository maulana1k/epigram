"""Regenerate the animated hero illustration of the landing page.

Usage: python3 scripts/landing_hero.py docs/home
Rewrites the element between the "hero-art" comments in index.html and the block between the "hero-art" comments in
home.css. No dependencies.

The scene uses the projection of landing_tiles.py, but its faces take their tones from CSS classes (light and dark mode)
and it is cut into small sprites, one SVG each, so the browser moves them on the compositor without painting. A sprite's
place without animation is the still picture shown under prefers-reduced-motion.

One request takes 2 * PERIOD seconds: gate, filter, core, down to the model on the lower slab, back up as an answer
(blue). A new one starts every PERIOD. Once per loop a request is stopped at the filter (ember) and set aside.
"""
import math
import re
import sys
from itertools import pairwise
from pathlib import Path

C, S, OX, OY = .866, 13, 400, 236                       # as in landing_tiles.py; the top slab is 30 units square
VX, VY, VW, VH = 60, 36, 680, 558                       # the stage
PERIOD = 6
LIGHT, MID, DARK, SLAB = "abc", "def", "ghi", "jkl"      # face classes: top, left, right (home.css gives the colours)
BLUE, EMBER = "mno", "pqr"
LANE_Y, OUT_X, OUT_Y = 8, 8.3, -3.5                      # the way in, and the shaft down to the model
RING_X = -4.7
HAND_X, HAND = -9.5, 1.3                               # where and when the stopped request is past the gate
STOP_X = -8.6                                            # far enough from the filter to be seen beside its near leg
LOW = -14                                               # height of the lower slab


def pt(x, y, z=0):
    return OX + (x - y) * C * S, OY + (x + y) * .5 * S - z * S


def num(v):
    return f"{round(v, 1):g}"


class Art:
    def __init__(self):
        self.out, self.xs, self.ys = [], [], []

    def _xy(self, pts):
        q = [pt(*p) for p in pts]
        self.xs += [a for a, _ in q]
        self.ys += [b for _, b in q]
        return " ".join(f"{num(a)},{num(b)}" for a, b in q)

    def poly(self, pts, cls, extra=""):
        self.out.append(f'<polygon class="{cls}" points="{self._xy(pts)}"{extra}/>')

    def line(self, pts, cls):
        self.out.append(f'<polyline class="{cls}" points="{self._xy(pts)}"/>')

    def flat(self, x0, x1, y0, y1, z, cls):
        self.poly([(x0, y0, z), (x1, y0, z), (x1, y1, z), (x0, y1, z)], cls)

    def box(self, x0, x1, y0, y1, z0, z1, pal):
        self.poly([(x1, y0, z1), (x1, y1, z1), (x1, y1, z0), (x1, y0, z0)], pal[2])
        self.poly([(x0, y1, z1), (x1, y1, z1), (x1, y1, z0), (x0, y1, z0)], pal[1])
        self.flat(x0, x1, y0, y1, z1, pal[0])

    def coin(self, x, y, r, z0, z1):
        cx, b = pt(x, y, z0)
        a = pt(x, y, z1)[1]
        rx, ry = r * S * C * 2 ** .5, r * S * .5 * 2 ** .5
        self.xs += [cx - rx, cx + rx]
        self.ys += [a - ry, b + ry]
        rx, ry, x0, x1 = num(rx), num(ry), num(cx - rx), num(cx + rx)
        self.out.append(f'<path class="s" d="M{x0} {num(a)}V{num(b)}A{rx} {ry} 0 0 0 {x1} {num(b)}V{num(a)}Z"/>'
                        f'<ellipse class="a" cx="{num(cx)}" cy="{num(a)}" rx="{rx}" ry="{ry}"/>'
                        f'<ellipse class="u" cx="{num(cx)}" cy="{num(a)}" rx="{num(float(rx) * .66)}" ry="{num(float(ry) * .66)}"/>')

    def sprite(self, cls, style="", child=""):
        x0, y0, x1, y1 = min(self.xs) - 1, min(self.ys) - 1, max(self.xs) + 1, max(self.ys) + 1
        self.w, self.h = x1 - x0, y1 - y0
        pos = f"left:{(x0 - VX) / VW * 100:.3f}%;top:{(y0 - VY) / VH * 100:.3f}%;width:{self.w / VW * 100:.3f}%"
        box = f'viewBox="{x0:.1f} {y0:.1f} {self.w:.1f} {self.h:.1f}"'
        svg = "".join(self.out)
        if child:                                        # a second drawing over the first, moving with it
            return (f'<div class="{cls}" style="{pos};aspect-ratio:{self.w:.1f}/{self.h:.1f};{style}"><svg {box}>{svg}</svg><svg class="h-hot" {box}>{child}</svg></div>')
        return f'<svg class="{cls}" {box} style="{pos}{";" + style if style else ""}">{svg}</svg>'


def full(cls, art):
    return f'<svg class="{cls}" viewBox="{VX} {VY} {VW} {VH}" style="left:0;top:0;width:100%">{"".join(art.out)}</svg>'


def settle(art, cls, order, lift=3.4):
    """A piece that starts lifted off the slab and is set down once, in order."""
    art.sprite("")
    return art.sprite(f"h-set {cls}".strip(), f"--lift:{-lift * S / art.h * 100:.1f}%;--n:{order}")


def slab(art, half, z, thick):
    art.poly([(-half, half, z), (half, half, z), (half, half, z - thick), (-half, half, z - thick)], "k")
    art.poly([(half, -half, z), (half, half, z), (half, half, z - thick), (half, -half, z - thick)], "l")
    art.flat(-half, half, -half, half, z, "j")


def lane(art, x0, x1, y0, y1):
    art.flat(x0, x1, y0, y1, 0, "t")


def arc(y, zc, r, n=36):
    return [(y + r * math.cos(math.pi * i / n), zc + r * math.sin(math.pi * i / n)) for i in range(n + 1)]


def scene():
    parts = []
    # floor and lower slab, with the model on it
    a = Art()
    slab(a, 11.2, LOW, 2)
    a.flat(5.6, 11.0, -6.2, -.8, LOW, "z")
    a.box(5.7, 10.9, -6.1, -.9, LOW, LOW + .9, MID)
    for k in range(5):                                   # its pins, along the two near edges
        q = 6.15 + k * .98
        a.box(q, q + .4, -.9, -.45, LOW, LOW + .45, LIGHT)
    a.box(6.7, 9.9, -5.1, -1.9, LOW + .9, LOW + 1.5, LIGHT)
    for x, y in ((OUT_X - .8, OUT_Y + .8), (OUT_X + .8, OUT_Y + .8), (OUT_X + .8, OUT_Y - .8)):
        a.line([(x, y, -2), (x, y, LOW + 1.5)], "v")
    parts.append(full("", a))
    a = Art()
    a.box(6.7, 9.9, -5.1, -1.9, LOW + .9, LOW + 1.5, BLUE)
    parts.append(a.sprite("h-think"))
    parts += [packet("h-down", LIGHT, (OUT_X, OUT_Y, -11.4), 0), packet("h-up", BLUE, (OUT_X, OUT_Y, -11.4), 0)]

    # top slab: lanes, the shaft, the tray for stopped requests, shadows
    a = Art()
    slab(a, 15, 0, 2)
    lane(a, -15, 1.3, LANE_Y - .8, LANE_Y + .8)
    lane(a, -.3, 1.3, 1, LANE_Y + .8)
    a.flat(-.26, 1.26, LANE_Y - .9, LANE_Y - .7, 0, "t0")
    lane(a, 5, 7.2, OUT_Y - .8, OUT_Y + .8)
    lane(a, OUT_X - .8, OUT_X + .8, -15, OUT_Y - 1.1)
    a.flat(STOP_X - 1.1, STOP_X + 1.1, LANE_Y + 3, LANE_Y + 5.2, 0, "t")
    for x, y in ((-11, LANE_Y), (RING_X, LANE_Y)):
        for s in (-3, 1.7):
            a.flat(x - .3, x + 2.2, y + s - .9, y + s + .5, 0, "z")
    a.poly([(-4, -8, 0), (6.6, -9.6, 0), (6.6, -.6, 0), (5, 1, 0), (-4, 1, 0)], "z")
    x0, x1, y0, y1 = OUT_X - 1.1, OUT_X + 1.1, OUT_Y - 1.1, OUT_Y + 1.1
    a.flat(x0, x1, y0, y1, 0, "w")
    parts.append(full("", a))

    # far halves of the gate and the filter: requests pass in front of these
    gx, y = -11, LANE_Y
    a = Art()
    a.box(gx - .7, gx + .7, y - 2.9, y - 1.6, 0, 5, LIGHT)
    parts.append(settle(a, "", 0))
    ring = [arc(y, 2.5, 3.4), arc(y, 2.5, 1.7)]
    rx0, rx1 = RING_X - .75, RING_X + .75
    mid = 30                                             # the split is low on the far leg, where nothing passes in front of the seam
    a = Art()
    inner = ring[1][mid - 2:] + [(y - 1.7, 0)]
    for p, q in pairwise(inner):
        a.poly([(rx0, *p), (rx1, *p), (rx1, *q), (rx0, *q)], "e")
    a.poly([(rx1, *p) for p in ring[0][mid - 2:] + [(y - 3.4, 0), (y - 1.7, 0)] + ring[1][mid - 2:][::-1]], "f")
    parts.append(settle(a, "", 1))

    # the core: a block with a port on each lane, and a plate over it
    a = Art()
    a.box(-4, 5, -8, 1, 0, 2.9, LIGHT)
    a.poly([(-.3, 1, 0), (1.3, 1, 0), (1.3, 1, 1.6), (-.3, 1, 1.6)], "w")
    a.poly([(5, OUT_Y - .8, 0), (5, OUT_Y + .8, 0), (5, OUT_Y + .8, 1.6), (5, OUT_Y - .8, 1.6)], "w")
    a.box(-3.5, 4.5, -7.5, .5, 2.9, 3.8, DARK)
    parts.append(settle(a, "", 2))
    a = Art()
    a.box(-4, 5, -8, 1, 3.8, 5, LIGHT)
    a.flat(-2.7, 3.7, -6.7, -.3, 5, "g")
    a.box(-1.3, 2.3, -5.3, -1.7, 5, 5.7, LIGHT)
    parts.append(f'<div class="h-breathe">{settle(a, "", 3, 5.4)}</div>')

    # requests and answers on the top slab
    parts.append(packet("h-in", LIGHT, (-1.7, LANE_Y, 0), 1))
    parts.append(packet("h-core", LIGHT, (OUT_X, OUT_Y, 0), 0))
    parts.append(packet("h-out", BLUE, (OUT_X, -10, 0), 1))
    parts.append(packet("h-lead", LIGHT, (HAND_X, LANE_Y, 0), 0))

    # the slab in front of the shaft hides what is inside it
    a = Art()
    a.poly([(x0, y1, 0), (x1, y1, 0), (x1, y0, 0), (x1, y0, -3), (x1, y1, -3), (x0, y1, -3)], "j0")
    a.line([(x0, y1, 0), (x1, y1, 0), (x1, y0, 0)], "y")
    parts.append(a.sprite(""))

    # near halves of the gate and the filter
    a = Art()
    a.box(gx - .7, gx + .7, y + 1.6, y + 2.9, 0, 5, LIGHT)
    a.box(gx - .7, gx + .7, y - 2.9, y + 2.9, 5, 6.1, LIGHT)
    parts.append(settle(a, "", 0))
    # the request that is stopped changes sprite here: under the near leg of the gate before, over it after
    parts.append(packet("h-stop", LIGHT, (STOP_X, LANE_Y + 4.1, 0), 1, EMBER))
    a = Art()
    outer = [(y + 3.4, 0)] + ring[0][:mid + 1]
    for p, q in pairwise(outer[:28]):            # beyond 135 degrees the curved side faces away
        a.poly([(rx0, *p), (rx1, *p), (rx1, *q), (rx0, *q)], "d", shade(p, q, y))
    a.poly([(rx1, *p) for p in outer + ring[1][:mid + 1][::-1] + [(y + 1.7, 0)]], "f")
    parts.append(settle(a, "", 1))

    # the meter: every answer adds a coin, and the stack sinks by one
    cx, cy, r, h = 10.2, 7.6, 2.15, .66
    a = Art()
    for i in range(5):
        a.coin(cx, cy, r, i * h + .06, (i + 1) * h)
    a.sprite("")
    stack = a.sprite("h-stack", f"--sink:{h * S / a.h * 100:.2f}%")
    a = Art()
    a.coin(cx, cy, r, 5 * h + .06, 6 * h)
    a.sprite("")
    drop = a.sprite("h-coin", f"--sink:{h * S / a.h * 100:.2f}%;--fall:{-4 * S / a.h * 100:.1f}%")
    ex, ey = pt(cx, cy)
    erx, ery = r * S * C * 2 ** .5 + 1.5, r * S * .5 * 2 ** .5 + 1
    a = Art()
    a.xs, a.ys = [ex - erx, ex + erx], [ey, ey + ery + h * S + 2]
    half = f"M{num(ex - erx)} {num(ey)}A{num(erx)} {num(ery)} 0 0 0 {num(ex + erx)} {num(ey)}"
    a.out.append(f'<path class="j0" d="{half}v{num(h * S + 2)}A{num(erx)} {num(ery)} 0 0 1 {num(ex - erx)} {num(ey + h * S + 2)}Z"/><path class="y" d="{half}"/>')
    lift = f"--lift:{-3.4 * S / VH * 100:.1f}%;--n:4"
    parts.append(f'<div class="h-set h-meter" style="{lift}">{stack}{drop}</div>{a.sprite("")}')
    return parts


def shade(p, q, y):
    """The curved side of the filter: from the top tone to the left tone."""
    ang = math.atan2((p[1] + q[1]) / 2 - 2.5, (p[0] + q[0]) / 2 - y)
    t = max(0, min(100, round(100 - math.degrees(ang) / 90 * 100)))
    return f' style="fill:color-mix(in srgb,var(--h-e) {t}%,var(--h-d))"' if t else ""


CUBE = .75


def cube(pal):
    a = Art()
    a.box(-CUBE, CUBE, -CUBE, CUBE, .1, 1.4, pal)
    a.sprite("")
    return a


def move(x, y, z=0):
    """translate() that puts a packet at (x, y, z), in percent of its own size."""
    a = cube(LIGHT)
    return f"translate({(x - y) * C * S / a.w * 100:.1f}%,{((x + y) * .5 - z) * S / a.h * 100:.1f}%)"


def packet(cls, pal, still, shown, hot=None):
    a = cube(pal)
    style = f"transform:{move(*still)}" + ("" if shown else ";opacity:0")
    return a.sprite(f"h-p {cls}", style, "".join(cube(hot).out) if hot else "")


def frames(name, total, steps):
    """steps: (seconds, (x, y, z) or None, opacity, easing to the next step)."""
    out = []
    for t, at, op, ease in steps:
        body = [f"transform:{move(*at)}"] if at else []
        body.append(f"opacity:{op}")
        if ease:
            body.append(f"animation-timing-function:{ease}")
        out.append(f"{t / total * 100:.2f}%{{{';'.join(body)}}}")
    return f"@keyframes {name}{{{''.join(out)}}}"


def css():
    soft, gone = "cubic-bezier(.45,0,.35,1)", "step-end"
    ly, ox, oy = LANE_Y, OUT_X, OUT_Y
    rows = [
        frames("h-in", PERIOD, [(0, (-14.2, ly), 0, "linear"), (.35, (-12.6, ly), 1, "linear"), (1.7, (-6.6, ly), 1, "cubic-bezier(.2,.6,.4,1)"),
                                (2.3, (RING_X, ly), 1, "cubic-bezier(.6,0,.8,.4)"), (2.9, (-2.6, ly), 1, "linear"), (3.6, (.5, ly), 1, "linear"),
                                (5, (.5, 1.9), 1, "linear"), (5.12, (.5, 1.6), 0, gone), (PERIOD, (.5, 1.6), 0, "")]),
        frames("h-core", PERIOD, [(0, (5.6, oy), 0, "linear"), (.12, (6, oy), 1, "cubic-bezier(.2,.5,.4,1)"), (.8, (ox, oy), 1, "cubic-bezier(.6,0,.9,.6)"),
                                  (1.3, (ox, oy, -1.7), 1, gone), (1.35, (ox, oy, -1.7), 0, gone), (PERIOD, (ox, oy, -1.7), 0, "")]),
        frames("h-down", PERIOD, [(0, (ox, oy, -3), 1, "cubic-bezier(.3,.3,.4,1)"), (1, (ox, oy, LOW + 1.5), 1, "linear"),
                                  (1.25, (ox, oy, LOW + 1.5), 0, gone), (PERIOD, (ox, oy, LOW + 1.5), 0, "")]),
        frames("h-up", PERIOD, [(0, (ox, oy, LOW + 1.5), 0, "linear"), (.25, (ox, oy, LOW + 1.5), 1, "cubic-bezier(.5,0,.7,.7)"),
                                (1.25, (ox, oy, -3), 1, gone), (1.3, (ox, oy, -3), 0, gone), (PERIOD, (ox, oy, -3), 0, "")]),
        frames("h-out", PERIOD, [(0, (ox, oy, -1.7), 0, "step-start"), (.02, (ox, oy, -1.7), 1, "cubic-bezier(.2,.5,.4,1)"), (.55, (ox, oy), 1, "cubic-bezier(.5,0,.7,.7)"),
                                 (1.2, (ox, oy - 2.2), 1, "linear"), (3, (ox, -12.6), 1, "linear"), (3.4, (ox, -14.2), 0, gone), (PERIOD, (ox, -14.2), 0, "")]),
        frames("h-lead", 2 * PERIOD, [(0, (-14.2, ly), 0, "linear"), (.35, (-12.6, ly), 1, "linear"), (HAND, (HAND_X, ly), 1, gone),
                                      (HAND + .05, (HAND_X, ly), 0, gone), (2 * PERIOD, (HAND_X, ly), 0, "")]),
        frames("h-stop", 2 * PERIOD, [(0, (HAND_X, ly), 0, gone), (HAND, (HAND_X, ly), 1, "ease-out"), (1.72, (STOP_X + .1, ly), 1, "ease-out"),
                                      (1.95, (STOP_X, ly), 1, "linear"), (2.6, (STOP_X, ly), 1, soft), (3.6, (STOP_X, ly + 4.1), 1, "linear"),
                                      (5.4, (STOP_X, ly + 4.1), 1, "linear"), (6.2, (STOP_X, ly + 4.1), 0, gone), (2 * PERIOD, (STOP_X, ly + 4.1), 0, "")]),
        frames("h-hot", 2 * PERIOD, [(0, None, 0, gone), (1.72, None, 0, "linear"), (1.95, None, 1, gone), (2 * PERIOD, None, 1, "")]),
        frames("h-think", PERIOD, [(0, None, 0, "ease-out"), (.5, None, 1, "ease-in-out"), (.95, None, .55, "ease-in-out"),
                                   (1.4, None, 1, "ease-in"), (2.3, None, 0, gone), (PERIOD, None, 0, "")]),
    ]
    # start of each leg, in seconds after the request enters
    core, down = 5.5, 5.5 + 1.2
    think = down + 1
    up = think + 1.3
    out = up + 1.2
    starts = {"h-core": core, "h-down": down, "h-think": think, "h-up": up, "h-out": out, "h-coin": up, "h-stack": up}
    rows += [f".{k}{{animation:{k} {PERIOD}s linear {v:g}s infinite both}}" for k, v in {"h-in": .6, **{k: v + .6 for k, v in starts.items()}}.items()]
    rows += [f".h-stop{{animation:h-stop {2 * PERIOD}s linear {3 + .6:g}s infinite both}}", f".h-lead{{animation:h-lead {2 * PERIOD}s linear {3 + .6:g}s infinite both}}",
             f".h-hot{{animation:h-hot {2 * PERIOD}s linear {3 + .6:g}s infinite both}}"]
    return "\n".join(rows)


def put(path, start, end, body):
    text = path.read_text()
    new, n = re.subn(re.escape(start) + ".*?" + re.escape(end), lambda _: f"{start}\n{body}\n{end}", text, flags=re.DOTALL)
    assert n == 1, f"{path}: markers not found"
    path.write_text(new)


if __name__ == "__main__":
    home = Path(sys.argv[1])
    floor = ('<svg class="h-floor" viewBox="0 0 1300 1300" preserveAspectRatio="xMidYMid slice"><defs><pattern id="bg-iso" width="52" height="30" '
             'patternUnits="userSpaceOnUse"><path d="M0 15L26 0L52 15M0 15L26 30L52 15"/></pattern></defs><rect x="-1300" y="-1300" width="3900" height="3900" fill="url(#bg-iso)"/></svg>')
    art = ('<div class="bg bg-hero" id="hero-art" aria-hidden="true"><div class="h-stage">\n' + "\n".join([floor, *scene()]) + "\n</div></div>")
    put(home / "index.html", "<!-- hero-art: scripts/landing_hero.py -->", "<!-- /hero-art -->", art)
    put(home / "home.css", "/* hero-art: scripts/landing_hero.py */", "/* /hero-art */", css())
