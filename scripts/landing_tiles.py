"""Regenerate the isometric illustration tiles on the landing page.

Usage: python3 scripts/landing_tiles.py docs/home/index.html
Replaces the content of every <div class="tile ..." data-tile="NAME"> with the art of that name (see TILES at the
bottom) and the shared <svg class="tile-defs"> grain/grid definitions. Inline SVG only, no dependencies.

Each tile is a stack of SVGs with the same viewBox: the base art, optional motion layers (the parts
home.css moves, such as the block above the stack) and the grain on top.
Motion layers are separate elements so the browser can move them without repainting the art or the grain.
"""
import math
import re
import sys

C = 0.866
class Tile:
    def __init__(s, key, w, h, bg, cx, cy, sc, grid_op=.17, fine=(), par=None, pattern="grid"):
        s.key, s.w, s.h, s.bg, s.cx, s.cy, s.sc = key, w, h, bg, cx, cy, sc
        s.par = par                                      # preserveAspectRatio, for tiles that anchor their art to an edge
        s.pattern = pattern                              # the background texture; every tile has its own (see ground())
        s.out, s.defs, s.pals = [], [], {}
        s.base = s.out
        s.grid_op, s.fine = grid_op, fine
        s.layers = []
    def layer(s, cls):
        # start a motion layer: everything drawn from here on goes into its own <svg class="art {cls}">
        s.out = []; s.layers.append((cls, s.out))
    def p(s, x, y, z):
        return (round(s.cx + (x - y) * C * s.sc, 1), round(s.cy + (x + y) * .5 * s.sc - z * s.sc, 1))
    def fill(s, col):
        # col: "#hex" or ("#a","#b") vertical gradient
        if isinstance(col, str): return col
        if col not in s.pals:
            i = f"{s.key}{len(s.pals)}"
            s.pals[col] = i
            s.defs.append(f'<linearGradient id="{i}" x1="0" y1="0" x2="0" y2="1"><stop stop-color="{col[0]}"/><stop offset="1" stop-color="{col[1]}"/></linearGradient>')
        return f"url(#{s.pals[col]})"
    def poly(s, pts3, col):
        d = " ".join(f"{a:g},{b:g}" for a, b in (s.p(*q) for q in pts3))
        s.out.append(f'<polygon points="{d}" fill="{s.fill(col)}"/>')
    def solid(s, verts, faces, pal):
        n = len(verts); cen = [sum(v[i] for v in verts) / n for i in range(3)]
        for f in faces:
            a, b, c = verts[f[0]], verts[f[1]], verts[f[2]]
            u = [b[i] - a[i] for i in range(3)]; v = [c[i] - a[i] for i in range(3)]
            nr = [u[1]*v[2]-u[2]*v[1], u[2]*v[0]-u[0]*v[2], u[0]*v[1]-u[1]*v[0]]
            fc = [sum(verts[j][i] for j in f) / len(f) for i in range(3)]
            if sum(nr[i] * (fc[i] - cen[i]) for i in range(3)) < 0: nr = [-q for q in nr]
            if nr[0] + nr[1] + nr[2] <= 1e-6: continue
            L = sum(q*q for q in nr) ** .5; nr = [q / L for q in nr]
            tone = 0 if nr[2] > .6 else (1 if nr[1] >= nr[0] else 2)
            s.poly([verts[j] for j in f], pal[tone])
    def box(s, x0, x1, y0, y1, z0, z1, pal):
        s.poly([(x1,y0,z1),(x1,y1,z1),(x1,y1,z0),(x1,y0,z0)], pal[2])
        s.poly([(x0,y1,z1),(x1,y1,z1),(x1,y1,z0),(x0,y1,z0)], pal[1])
        s.poly([(x0,y0,z1),(x1,y0,z1),(x1,y1,z1),(x0,y1,z1)], pal[0])
    def line(s, pts3, col, wd, extra=""):
        d = " ".join(f"{a:g},{b:g}" for a, b in (s.p(*q) for q in pts3))
        s.out.append(f'<polyline points="{d}" fill="none" stroke="{col}" stroke-width="{wd}"{extra}/>')
    def cyl(s, x, y, r, z0, z1, top, side, extra=""):
        # upright cylinder: a circle on a z plane projects to an axis-aligned ellipse. side: (left, right) tones
        cx, b = s.p(x, y, z0); _, a = s.p(x, y, z1)
        rx, ry = round(r * s.sc * C * 2 ** .5, 1), round(r * s.sc * .5 * 2 ** .5, 1)
        i = f"{s.key}h{len(s.defs)}"
        s.defs.append(f'<linearGradient id="{i}" x1="0" y1="0" x2="1" y2="0"><stop stop-color="{side[0]}"/><stop offset="1" stop-color="{side[1]}"/></linearGradient>')
        s.out.append(f'<path d="M{cx-rx:g} {a:g}V{b:g}A{rx:g} {ry:g} 0 0 0 {cx+rx:g} {b:g}V{a:g}Z" fill="url(#{i})"{extra}/>')
        s.out.append(f'<ellipse cx="{cx:g}" cy="{a:g}" rx="{rx:g}" ry="{ry:g}" fill="{top}"{extra}/>')
    def ball(s, x, y, z, r, col):
        # a sphere projects to a circle; col: (lit, shaded)
        cx, cy = s.p(x, y, z); i = f"{s.key}b{len(s.defs)}"
        s.defs.append(f'<radialGradient id="{i}" cx=".35" cy=".3" r=".8"><stop stop-color="{col[0]}"/><stop offset="1" stop-color="{col[1]}"/></radialGradient>')
        s.out.append(f'<circle cx="{cx:g}" cy="{cy:g}" r="{round(r * s.sc * 1.2, 1):g}" fill="url(#{i})"/>')
    def shadow(s, x0, x1, y0, y1, z, d, col):
        s.poly([(x0,y0,z),(x1,y0,z),(x1,y1,z),(x1+d,y1-d,z),(x1+d,y0-d,z),(x0+d,y0-d,z)], col)
    def ground(s, X0, Y0, W, H):
        # The background texture, in white at low opacity, covering the whole bleed. pattern is a name or (name, option).
        name, opt = s.pattern if isinstance(s.pattern, tuple) else (s.pattern, None)
        op, k, g = s.grid_op, s.key + "g", []
        full = f'x="{X0}" y="{Y0}" width="{W}" height="{H}"'
        def tiled(pw, ph, body, tr=""):
            s.defs.append(f'<pattern id="{k}" width="{pw}" height="{ph}" patternUnits="userSpaceOnUse"{tr}>{body}</pattern>')
            g.append(f'<rect {full} fill="url(#{k})"/>')
        if name == "grid":                               # wide grid with patches of fine grid
            step = opt or 60
            d = "".join(f"M{x} {Y0}V{Y0+H}" for x in range(X0 + step // 2, X0 + W, step)) + "".join(f"M{X0} {y}H{X0+W}" for y in range(Y0 + step // 2, Y0 + H, step))
            g.append(f'<path d="{d}" stroke="#fff" stroke-opacity="{op}"/>')
            for (x, y, fw, fh) in s.fine:
                g.append(f'<rect x="{x}" y="{y}" width="{fw}" height="{fh}" fill="url(#t-fine)" opacity="{round(op*1.2,2)}"/>')
        elif name == "dots":                             # halftone dots
            st = opt or 14
            tiled(st, st, f'<circle cx="{st/2:g}" cy="{st/2:g}" r="{st*.1:.2g}" fill="#fff" fill-opacity="{round(op*1.5,2)}"/>')
        elif name == "hatch":                            # diagonal hatching; opt is the angle
            tiled(11, 11, f'<path d="M0 5.5H11" stroke="#fff" stroke-opacity="{round(op*.9,2)}"/>', f' patternTransform="rotate({opt or -30})"')
        elif name == "iso":                              # isometric lines
            tiled(52, 30, f'<path d="M0 15L26 0L52 15M0 15L26 30L52 15" fill="none" stroke="#fff" stroke-opacity="{op}"/>')
        elif name == "plus":                             # scattered plus signs
            tiled(44, 44, f'<path d="M8 11h6M11 8v6M30 33h6M33 30v6" stroke="#fff" stroke-opacity="{round(op*1.5,2)}"/>')
        elif name == "bars":                             # vertical hairlines
            tiled(opt or 14, 14, f'<path d="M.5 0V14" stroke="#fff" stroke-opacity="{round(op*.9,2)}"/>')
        elif name == "checker":                          # faint checkerboard
            tiled(36, 36, f'<path d="M0 0H18V18H0ZM18 18H36V36H18Z" fill="#fff" fill-opacity="{round(op*.45,3)}"/>')
        elif name == "hex":                              # honeycomb
            tiled(28, 48, f'<path d="M14 0V8L0 16V32L14 40V48M14 8L28 16V32L14 40" fill="none" stroke="#fff" stroke-opacity="{op}"/>')
        elif name == "rays":                             # lines out of a point
            ox, oy = opt or (s.w * .5, s.h * .5)
            far = 2 * max(W, H)
            g.append('<path d="' + "".join(f"M{ox:g} {oy:g}l{far*math.cos(a):.0f} {far*math.sin(a):.0f}" for a in (math.radians(6 * k) for k in range(60))) + f'" stroke="#fff" stroke-opacity="{op}"/>')
        elif name == "contour":                          # concentric rings (as isometric ellipses) around a point
            ox, oy = opt or (s.w * .5, s.h * .5)
            g.append("".join(f'<ellipse cx="{ox:g}" cy="{oy:g}" rx="{r}" ry="{r*.577:.4g}" stroke="#fff" stroke-opacity="{op}"/>' for r in range(26, int(max(s.w, s.h) * 2.2), 26)))
        return g                                         # "none": grain only
    def svg(s):
        w, h = s.w, s.h
        ext = 60 * (2 * max(w, h) // 60 + 1)             # bleed far past the viewBox so a tile of any shape is covered;
        X0, Y0, W, H = -w // 2 - ext, -h // 2 - ext, 2 * w + 2 * ext, 2 * h + 2 * ext   # a multiple of the grid step, so the grid stays put
        g = s.ground(X0, Y0, W, H)
        defs = f'<defs>{"".join(s.defs)}</defs>' if s.defs else ""
        vb = f'viewBox="0 0 {w} {h}" fill="none"' + (f' preserveAspectRatio="{s.par}"' if s.par else "")
        return "\n".join(
            [f'<svg class="art" {vb}>{defs}<rect x="{X0}" y="{Y0}" width="{W}" height="{H}" fill="{s.bg}"/>' + "".join(g) + "\n" + "\n".join(s.base) + "</svg>"]
            + [f'<svg class="art {cls}" {vb}>' + "".join(items) + "</svg>" for cls, items in s.layers]
            + [f'<svg class="art grain" {vb}><rect x="{X0}" y="{Y0}" width="{W}" height="{H}" filter="url(#t-grain)"/></svg>'])

def stack():
    # The mark as an object: two slabs with a gap, and the small file that goes on top
    t = Tile("a", 400, 320, "#2F5BEA", 200, 214, 23, fine=((270, -30, 150, 120), (-30, 210, 120, 120)))
    low = ("#6C8FF4", ("#2A4FCB", "#1C3A9E"), ("#12287A", "#0B1850"))
    top = ("#CFDCFC", ("#7C9DF5", "#2748B6"), ("#11246E", "#070F38"))
    spark = ("#FFFFFF", ("#E6EDFF", "#C3D2FB"), "#8FA9F3")
    t.shadow(-3.2, 3.2, -3.2, 3.2, -.6, 1.6, "#2449C9")
    t.box(-3.2, 3.2, -3.2, 3.2, -.6, 1.1, low)
    t.box(-3.2, 3.2, -3.2, 3.2, 2.3, 4.0, top)
    t.shadow(-1.1, 1.1, -1.1, 1.1, 4.0, .5, "#9DB6F8")
    t.layer("float-a")
    t.box(-1.1, 1.1, -1.1, 1.1, 5.0, 6.1, spark)
    return t.svg()

def _mix(a, b, t):
    a, b = a.lstrip("#"), b.lstrip("#")
    return "#" + "".join(f"{round(int(a[i:i+2], 16) * (1 - t) + int(b[i:i+2], 16) * t):02X}" for i in (0, 2, 4))

def tones(c):
    W, K = "#FFFFFF", "#000000"
    return {"bg": c, "shadow": _mix(c, K, .14), "ink": _mix(c, K, .58), "soft": _mix(c, W, .5), "pale": _mix(c, W, .72),
                "lo": (_mix(c, W, .2), (_mix(c, K, .28), _mix(c, K, .4)), (_mix(c, K, .55), _mix(c, K, .68))),
                "mid": (_mix(c, W, .42), (_mix(c, W, .1), _mix(c, K, .16)), (_mix(c, K, .46), _mix(c, K, .62))),
                "hi": (_mix(c, W, .7), (_mix(c, W, .38), _mix(c, W, .12)), (_mix(c, K, .4), _mix(c, K, .6))),
                "sh": ("#FFFFFF", ("#FFFFFF", _mix(c, W, .68)), (_mix(c, K, .24), _mix(c, K, .46))),
                "coin": (_mix(c, W, .82), (_mix(c, W, .66), _mix(c, K, .3)))}

EMBER_BG = "#E0412A"
VIOLET, TEAL, MUSTARD, GREEN, EMBER, PLUM, INK = "#4B48D8", "#0F766E", "#9C6508", "#2E7D5B", "#C93A22", "#5B3FD1", "#111111"
INK_P = {"bg": INK, "shadow": "#080808", "ink": "#000000", "soft": "#777777", "pale": "#BDBDBD",
             "lo": ("#343434", ("#252525", "#1A1A1A"), ("#060606", "#000000")),
             "mid": ("#777777", ("#4C4C4C", "#3A3A3A"), "#202020"),
             "hi": ("#BDBDBD", ("#8C8C8C", "#6A6A6A"), ("#3A3A3A", "#262626")),
             "sh": ("#F6F6F6", ("#BDBDBD", "#8C8C8C"), ("#575757", "#3A3A3A")),
             "lime": ("#C8F250", ("#98BD30", "#7C9C22"), "#4E6413")}

def ground_shadow(t, P, x0, x1, y0, y1, z=0):
    t.poly([(x0, y0, z), (x1, y0, z), (x1, y1, z), (x0, y1, z)], P["shadow"])

def coin_stack(t, P, n, r=2.05, h=.62, reach=4.2):
    # coins up to a bar on two posts; the next coin stays out
    sh = P["sh"]
    t.box(-.35, .35, -reach, -reach + .7, 0, n * h, sh)                       # far post
    for i in range(n):
        t.cyl(0, 0, r, i * h + .07, (i + 1) * h, "#FFFFFF" if i == n - 1 else P["coin"][0], P["coin"][1])
    t.box(-.35, .35, reach - .7, reach, 0, n * h, sh)                         # near post
    t.box(-.35, .35, -reach, reach, n * h, n * h + .7, sh)                    # the bar
    z = n * h + 2.4
    t.cyl(0, 0, r, z, z + h, "none", ("#FFFFFF", "#FFFFFF"), ' fill-opacity=".14" stroke="#FFFFFF" stroke-width="1.3" stroke-dasharray="3 3.5"')

def text_slab(t, P, mask, x=3.0, z0=0, z1=8.5):
    # a standing slab of text; the bars in the mask colour are personal data, hidden
    y1 = .45
    t.box(-x, x, -.45, y1, z0, z1, P["sh"])
    rows = [(7.2, [(-2.4, -.9, 0), (-.6, 1.9, 0)]), (6.1, [(-2.4, -1.5, 0), (-1.2, .9, 1), (1.2, 2.3, 0)]), (5.0, [(-2.4, .2, 0), (.5, 1.6, 0)]),
            (3.9, [(-2.4, -1.2, 0), (-.9, 1.5, 1)]), (2.8, [(-2.4, -.4, 0), (-.1, 2.3, 0)]), (1.7, [(-2.4, -.2, 1), (.1, 1.3, 0)])]
    for z, segs in rows:
        z += z0
        for a, b, masked in segs:
            if masked: t.poly([(a, y1, z - .12), (b, y1, z - .12), (b, y1, z + .62), (a, y1, z + .62)], mask)
            else: t.poly([(a, y1, z), (b, y1, z), (b, y1, z + .5), (a, y1, z + .5)], P["soft"])

# ---- The four cards ----
def inside():
    # The model runs inside: an open case with the engine in the middle of it
    P = INK_P
    t = Tile("in", 240, 150, P["bg"], 120, 82, 10, grid_op=.1, pattern=("dots", 12))
    shell = ("#5A5A5A", ("#3A3A3A", "#2A2A2A"), ("#1C1C1C", "#111111"))
    t.shadow(-4.6, 4.6, -4.6, 4.6, 0, 1.4, P["shadow"])
    t.box(-4.6, 4.6, -4.6, 4.6, 0, .5, P["lo"])
    t.box(-4.6, 4.6, -4.6, -4.0, .5, 3.0, shell)         # the two far walls
    t.poly([(-4.0, -4.0, .5), (4.6, -4.0, .5), (4.6, -4.0, 3.0), (-4.0, -4.0, 3.0)], ("#4C4C4C", "#303030"))
    t.box(-4.6, -4.0, -4.0, 4.6, .5, 3.0, shell)
    for x, y in ((-2.9, -2.9), (.9, -2.9), (-2.9, .9)):  # what a request passes
        t.box(x, x + 2.0, y, y + 2.0, .5, 1.3, P["mid"])
    t.box(-.6, 3.0, -.6, 3.0, .5, 3.0, P["lime"])        # the engine
    t.box(4.0, 4.6, -4.6, 4.6, .5, 1.2, shell)           # the two near walls, cut low
    t.box(-4.6, 4.0, 4.0, 4.6, .5, 1.2, shell)
    return t.svg()

def apart():
    # Customers stay apart: one tray, a wall between every two customers, each with their own data
    P = tones(TEAL)
    t = Tile("ap", 240, 150, P["bg"], 120, 78, 10, grid_op=.15, pattern=("bars", 16))
    t.shadow(-3.4, 3.4, -5.4, 5.4, 0, 1.4, P["shadow"])
    t.box(-3.4, 3.4, -5.4, 5.4, 0, .5, P["lo"])
    rooms = ((-5.0, ((-2.6, 2.4), (.2, 1.3))), (-1.5, ((-2.6, 1.2), (.2, 2.9))), (2.0, ((-2.6, 1.8), (.2, .8))))
    for k, (y, items) in enumerate(rooms):
        for x, h in items:
            t.box(x, x + 2.1, y + .5, y + 2.5, .5, .5 + h, P["sh"] if k == 1 else P["mid"])
        if k < 2: t.box(-3.4, 3.4, y + 3.05, y + 3.35, .5, 3.6, P["hi"])
    return t.svg()

def ceiling():
    # Budgets: calls stacked up to a limit; the space for the next one is held before it runs
    t = Tile("ce", 240, 150, EMBER_BG, 116, 106, 10, pattern=("hatch", -30))
    P = tones(EMBER)
    dark = ("#8E2011", ("#7A1A0D", "#64140A"), "#4A0E06")
    t.shadow(-2.6, 2.6, -4.6, 4.6, 0, 1.6, "#C7361F")
    t.box(-2.6, 2.6, -4.6, 4.6, 0, .5, dark)
    t.box(-.4, .4, -4.4, -3.6, .5, 6.9, P["sh"])         # far post
    for i in range(2):
        t.box(-1.7, 1.7, -2.4, 2.4, .6 + i * 1.65, 2.0 + i * 1.65, P["hi"] if i < 1 else P["sh"])
    t.layer("held")
    z0, z1, dash = 3.9, 5.3, ' stroke-dasharray="2.6 2.6" stroke-linejoin="round"'      # held, not spent yet
    t.line([(-1.7, 2.4, z0), (1.7, 2.4, z0), (1.7, -2.4, z0), (1.7, -2.4, z1), (-1.7, -2.4, z1), (-1.7, 2.4, z1), (-1.7, 2.4, z0)], "#FFFFFF", 1.3, dash)
    t.line([(-1.7, 2.4, z1), (1.7, 2.4, z1), (1.7, -2.4, z1)], "#FFFFFF", 1.3, dash)
    t.line([(1.7, 2.4, z0), (1.7, 2.4, z1)], "#FFFFFF", 1.3, dash)
    t.layer("front")
    t.box(-.4, .4, 3.6, 4.4, .5, 6.9, P["sh"])           # near post
    t.box(-.4, .4, -4.4, 4.4, 6.9, 7.5, P["sh"])         # the limit
    return t.svg()

def switches():
    # Shortcuts leave a trace: a board of switches; the one that is off stands out and has a note next to it
    t = Tile("sw", 240, 150, "#6B7A3A", 120, 72, 10, grid_op=.15, pattern=("contour", (150, 80)))
    board = ("#4F5C29", ("#3A441D", "#2C3415"), ("#1E240D", "#141807"))
    track = ("#8A965A", ("#6E7A42", "#5F6A38"), "#3A441D")
    on = ("#C9D1A0", ("#A9B47A", "#8A965A"), "#5F6A38")
    off = ("#FFFFFF", ("#F6F7E6", "#DADFBB"), "#97A265")
    t.shadow(-4.8, 4.8, -4.6, 4.6, 0, 1.4, "#5E6C31")
    t.box(-4.8, 4.8, -4.6, 4.6, 0, .6, board)
    for i, y in enumerate((-3.7, -1.0, 1.7)):
        t.box(-4.0, .2, y, y + 2, .6, .95, track)
        if i == 1:
            t.box(-3.9, -2.0, y + .1, y + 1.9, .95, 2.5, off)
            t.box(1.0, 4.0, y + .2, y + 1.8, .6, 1.0, off)
            t.line([(1.5, y + 1.0, 1.0), (3.5, y + 1.0, 1.0)], "#6B7A3A", 2.2, ' stroke-linecap="round"')
        else:
            t.box(-1.8, .1, y + .1, y + 1.9, .95, 1.7, on)
            t.poly([(1.0, y + .7, .6), (3.6, y + .7, .6), (3.6, y + 1.3, .6), (1.0, y + 1.3, .6)], "#6E7A42")
    return t.svg()

# ---- Main features: landscape, art to the right, the statement sits over the lower left ----
def feat_model():
    # Any model: a hosted slab (lifted) and a local slab (on the ground), with the backup route between them
    P = tones(VIOLET)
    t = Tile("fm", 420, 300, P["bg"], 292, 218, 15.5, grid_op=.15, pattern="iso", par="xMaxYMid meet")
    ground_shadow(t, P, -5.0, -.9, -2.4, 2.4)
    for (x, y) in [(-5.0, 2.4), (-.9, 2.4), (-.9, -2.4)]:
        t.line([(x, y, 0), (x, y, 5.6)], "#FFFFFF", 1, ' stroke-dasharray="2.4 3" stroke-opacity=".75"')
    t.box(-5.0, -.9, -2.4, 2.4, 5.6, 6.9, P["sh"])       # hosted
    t.box(.9, 5.0, -2.4, 2.4, 0, 1.3, P["hi"])           # local
    t.line([(-.9, 0, 6.25), (2.9, 0, 6.25), (2.9, 0, 2.2)], "#FFFFFF", 3, ' stroke-linejoin="round" stroke-linecap="round"')
    t.line([(2.1, 0, 3.0), (2.9, 0, 2.2), (3.7, 0, 3.0)], "#FFFFFF", 3, ' stroke-linejoin="round" stroke-linecap="round"')
    return t.svg()

def feat_private():
    # Private data: a message whose personal details are blacked out
    P = tones(GREEN)
    t = Tile("fp", 420, 300, P["bg"], 312, 244, 17, grid_op=.2, pattern="plus", par="xMaxYMid meet")
    ground_shadow(t, P, -3.0, 4.6, -.45, 2.2)
    text_slab(t, P, P["ink"], z0=.6, z1=9.4)
    return t.svg()

def feat_budget():
    # Budgets: a coin stack that ends at a bar; the next coin stays out
    P = tones(MUSTARD)
    t = Tile("fb", 420, 300, P["bg"], 306, 236, 17, grid_op=.15, pattern=("dots", 13), par="xMaxYMid meet")
    ground_shadow(t, P, -1.4, 3.6, -4.2, 4.2)
    coin_stack(t, P, 8)
    return t.svg()

def feat_evals():
    # Evals and canary: ten customers, one of them on the new version
    P = tones(EMBER)
    t = Tile("fe", 420, 300, P["bg"], 280, 136, 15.5, grid_op=.16, pattern=("contour", (300, 150)), par="xMaxYMid meet")
    t.box(-3.1, 3.1, -6.2, 6.2, -.6, 0, P["lo"])
    for i, j in sorted(((i, j) for i in range(2) for j in range(5)), key=lambda q: q[0] * 3 + q[1] * 2.4):
        x, y, new = -1.5 + i * 3, -4.8 + j * 2.4, (i, j) == (1, 3)
        z = 1.5 if new else 0
        if new: t.box(x - 1, x + 1, y - 1, y + 1, 0, z, P["sh"])
        a, b = ("#FFFFFF", P["pale"]) if new else (P["soft"], _mix(P["bg"], "#000000", .3))
        t.cyl(x, y, .5, z, z + 1.5, a, (a, b))
        t.ball(x, y, z + 2.15, .62, (a, b))
    return t.svg()

ORCHID, CYAN, SLATE, COCOA, RASPBERRY = "#8E2BA6", "#0A6E96", "#4A5872", "#74482F", "#A62456"

def feat_typed():
    # Typed answers: a JSON object, its two braces around three rows of key and value
    P = tones(ORCHID)
    t = Tile("ft", 420, 300, P["bg"], 304, 206, 16, grid_op=.16, pattern="checker", par="xMaxYMid meet")
    ground_shadow(t, P, -5.4, 5.4, -.35, 1.7)
    def bar(x0, x1, z0, z1, pal, d=.35): t.box(x0, x1, -d, d, z0, z1, pal)
    sh = P["sh"]
    bar(-5.4, -4.6, 3.6, 4.6, sh)                        # left brace: nose, spine, two arms
    bar(-4.6, -3.7, 0, 8.2, sh)
    bar(-3.7, -2.6, 0, .95, sh)
    bar(-3.7, -2.6, 7.25, 8.2, sh)
    for z, key, val in ((5.1, -.5, 2.4), (3.4, .2, 1.7), (1.7, -.9, 2.1)):   # key: value
        bar(-2.3, key, z, z + .95, P["mid"], .2)
        bar(key + .4, val, z, z + .95, P["sh"], .2)
    bar(2.6, 3.7, 0, .95, sh)                            # right brace
    bar(2.6, 3.7, 7.25, 8.2, sh)
    bar(3.7, 4.6, 0, 8.2, sh)
    bar(4.6, 5.4, 3.6, 4.6, sh)
    return t.svg()

def feat_jobs():
    # Background jobs: a progress ring of posts, tallest and brightest where the work is now
    P = tones(CYAN)
    t = Tile("fj", 420, 300, P["bg"], 300, 168, 15.5, grid_op=.13, pattern=("rays", (300, 160)), par="xMaxYMid meet")
    t.cyl(0, 0, 5.7, -.7, 0, P["lo"][0], P["lo"][1])
    n, posts = 12, []
    for k in range(n):
        a = math.radians(360 * k / n + 60)
        posts.append((4.3 * math.cos(a), 4.3 * math.sin(a), k / (n - 1)))
    for x, y, f in sorted(posts, key=lambda q: q[0] + q[1]):
        top = "#FFFFFF" if f == 1 else _mix(_mix(P["bg"], "#000000", .12), "#FFFFFF", f * .8)
        t.cyl(x, y, .72, 0, .5 + 4.0 * f ** 1.4, top, (_mix(top, P["bg"], .12), _mix(top, "#00202C", .5)))
    return t.svg()

def feat_traces():
    # Traces: one request as a waterfall, each step starting where the one above it got to; the slow step is white
    P = tones(SLATE)
    t = Tile("fs", 420, 300, P["bg"], 300, 212, 15.5, grid_op=.2, pattern=("bars", 26), par="xMaxYMid meet")
    ground_shadow(t, P, -5.2, 5.2, -.6, 1.6)
    rows = [(-5.2, 5.2, "mid"), (-5.2, -3.4, "hi"), (-3.4, -1.2, "hi"), (-1.2, 3.6, "sh"), (3.6, 5.2, "hi")]
    for k, (x0, x1, pal) in reversed(list(enumerate(rows))):   # lowest first, so each bar covers the one under it
        z = 8.2 - 1.75 * k
        t.box(x0, x1, -.6, .6, z, z + 1.15, P[pal])
    return t.svg()

def feat_onnx():
    # Your own models: a small network, one path through it lit up to the answer
    P = tones(COCOA)
    t = Tile("fo", 420, 300, P["bg"], 300, 226, 16, grid_op=.13, pattern="hex", par="xMaxYMid meet")
    ground_shadow(t, P, -5.0, 5.0, -.7, .9)
    layers = [(-4.2, (1.6, 4.2, 6.8)), (0, (.9, 3.1, 5.3, 7.5)), (4.2, (2.9, 5.5))]
    lit = [(0, 1), (1, 2), (2, 1)]
    for (i, a), (j, b) in zip(enumerate(layers), list(enumerate(layers))[1:]):
        for p, z0 in enumerate(a[1]):
            for q, z1 in enumerate(b[1]):
                if not ((i, p) in lit and (j, q) in lit): t.line([(a[0], 0, z0), (b[0], 0, z1)], P["soft"], 1.2, ' stroke-opacity=".7"')
    t.line([(layers[i][0], 0, layers[i][1][k]) for i, k in lit], "#FFFFFF", 3.4, ' stroke-linejoin="round"')
    for i, (x, zs) in enumerate(layers):
        for k, z in enumerate(zs):
            on = (i, k) in lit
            t.ball(x, 0, z, .92 if on else .74, ("#FFFFFF", P["pale"]) if on else (P["soft"], _mix(P["bg"], "#000000", .2)))
    return t.svg()

def feat_console():
    # Console: a standing terminal window, a prompt with what it answered, and the cursor on the next line
    P = tones(RASPBERRY)
    t = Tile("fc", 420, 300, P["bg"], 300, 226, 16.5, grid_op=.17, pattern=("grid", 48), par="xMaxYMid meet")
    ground_shadow(t, P, -4.8, 4.8, -.5, 2.4)
    y = .5
    t.box(-4.8, 4.8, -.5, y, 0, 8.2, P["sh"])
    def bar(x0, x1, z0, z1, col): t.poly([(x0, y, z0), (x1, y, z0), (x1, y, z1), (x0, y, z1)], col)
    bar(-4.8, 4.8, 7.1, 8.2, P["soft"])                  # title bar
    def prompt(z): t.line([(-4.0, y, z + .9), (-3.3, y, z + .45), (-4.0, y, z)], P["bg"], 3, ' stroke-linejoin="round" stroke-linecap="round"')
    prompt(5.5); bar(-2.6, 2.2, 5.65, 6.2, P["ink"])     # a call
    bar(-2.6, 3.6, 4.35, 4.9, P["soft"])                 # its answer
    bar(-2.6, 1.0, 3.35, 3.9, P["soft"])
    prompt(1.5)
    t.box(-2.6, -1.5, y, y + .5, 1.3, 2.7, P["mid"])     # the cursor stands out of the screen
    return t.svg()

def feat_tools():
    # Tools and agents: a call that changes data stands before a barrier; the dashed place behind it stays empty until a person opens it
    P = tones(CYAN)
    t = Tile("fa", 420, 300, P["bg"], 292, 168, 15.5, grid_op=.15, pattern=("hatch", 30), par="xMaxYMid meet")
    t.box(-2.2, 2.2, -6.4, 6.4, -.6, 0, P["lo"])         # the lane
    z, dash = 2.6, ' stroke-dasharray="3 3.5" stroke-linejoin="round"'
    y0, y1 = -5.2, -2.6                                  # where the call goes after the approval
    t.line([(-1.3, y1, 0), (1.3, y1, 0), (1.3, y0, 0), (1.3, y0, z), (-1.3, y0, z), (-1.3, y1, z), (-1.3, y1, 0)], "#FFFFFF", 1.3, dash)
    t.line([(-1.3, y1, z), (1.3, y1, z), (1.3, y0, z)], "#FFFFFF", 1.3, dash)
    t.line([(1.3, y1, 0), (1.3, y1, z)], "#FFFFFF", 1.3, dash)
    t.box(-2.9, -2.2, -.35, .35, -.6, 4.6, P["hi"])      # far post
    t.box(-2.2, 2.2, -.2, .2, 3.4, 4.2, P["hi"])         # the barrier
    t.box(2.2, 2.9, -.35, .35, -.6, 4.6, P["hi"])        # near post
    t.box(-1.3, 1.3, 2.2, 4.8, 0, z, P["sh"])            # the call that waits
    return t.svg()

# ---- Numbers: three tiles that leave their lower left corner free for the figure set over them ----
def num_streams():
    # 16 streams: sixteen columns decoding side by side
    P = tones(TEAL)
    t = Tile("n1", 320, 360, P["bg"], 196, 196, 13.5, grid_op=.17, pattern=("dots", 12))
    ground_shadow(t, P, -3.6, 6.2, -4.3, 4.3)
    hs = [3.4, 2.6, 3.9, 2.9, 2.4, 3.6, 2.8, 4.3, 3.8, 2.5, 3.3, 2.7, 2.9, 4.1, 2.6, 3.5]
    cs = (-3.45, -1.15, 1.15, 3.45)
    for i, j in sorted(((i, j) for i in range(4) for j in range(4)), key=lambda q: q[0] + q[1]):
        x, y = cs[i], cs[j]
        t.box(x - .8, x + .8, y - .8, y + .8, 0, hs[i * 4 + j] * 1.25, P["sh"] if (i * 4 + j) % 5 == 2 else P["hi"])
    return t.svg()

def num_prefix():
    # Repeated prompt: the second time, the long prefix is reused (lime) and only the end is new (white)
    P = INK_P
    t = Tile("n2", 320, 360, P["bg"], 176, 150, 13, grid_op=.1, pattern="none")
    for k in range(8):                                   # first time: every block is processed
        x = -5.4 + k * 1.36
        t.box(x, x + 1.1, -3.4, -1.2, 0, 1.2, P["mid"])
    for k in range(8):                                   # repeat: seven blocks reused, one new
        x = -5.4 + k * 1.36
        t.box(x, x + 1.1, 1.2, 3.4, 0, .6 if k < 7 else 2.4, P["lime"] if k < 7 else P["sh"])
    return t.svg()

def num_single():
    # One stream: one lane that runs off the tile, one token after another
    P = tones(PLUM)
    t = Tile("n3", 320, 360, P["bg"], 190, 150, 13.5, grid_op=.15, pattern=("hatch", 30))
    t.box(-1.1, 1.1, -14, 14, 0, .4, P["mid"])           # the lane
    for k in range(5):                                   # nothing after the newest token yet
        y = -8.6 + k * 2.3
        last = k == 4
        t.box(-.85, .85, y, y + 1.45, .4, 3.6 if last else 2.1, P["sh"] if last else P["hi"])
    return t.svg()

def start():
    # Start: three steps up, one per command (count the pips), and the two slabs of the mark waiting above the last
    t = Tile("go", 560, 520, "#2F5BEA", 318, 372, 21, fine=((430, -20, 150, 130), (150, 400, 130, 140)), par="xMaxYMax meet")
    plinth = ("#6C8FF4", ("#2A4FCB", "#1C3A9E"), ("#12287A", "#0B1850"))
    body = ("#CFDCFC", ("#7C9DF5", "#2748B6"), ("#11246E", "#070F38"))
    spark = ("#FFFFFF", ("#E6EDFF", "#C3D2FB"), "#8FA9F3")
    t.shadow(-3.6, 3.6, -6.2, 5.2, 0, 1.6, "#2449C9")
    t.box(-3.6, 3.6, -6.2, 5.2, 0, .5, plinth)
    for k in (2, 1, 0):                                  # far (high) step first
        ya = 1.6 - k * 3.4
        z = .5 + (k + 1) * 1.5
        t.box(-2.8, 2.8, ya, ya + 3.0, .5, z, body)
        for q in range(k + 1):
            x = -2.0 + q * 1.1
            t.box(x, x + .6, ya + 1.2, ya + 1.8, z, z + .3, spark)
    for (x, y) in [(-2.8, -2.2), (2.8, -2.2), (2.8, -5.2)]:
        t.line([(x, y, 5.0), (x, y, 7.6)], "#FFFFFF", 1.2, ' stroke-dasharray="3 3.6" stroke-opacity=".8"')
    t.layer("float-a")                                   # the mark: two slabs, one above the other
    t.box(-2.2, 2.2, -5.9, -1.5, 7.6, 8.5, spark)
    t.box(-2.2, 2.2, -5.9, -1.5, 9.4, 10.3, spark)
    return t.svg()

TILES = {"feat-model": feat_model, "feat-private": feat_private, "feat-budget": feat_budget, "feat-evals": feat_evals, "stack": stack, "inside": inside, "apart": apart, "ceiling": ceiling,
         "switches": switches,
         "num-streams": num_streams, "num-prefix": num_prefix, "num-single": num_single, "start": start,
         "feat-typed": feat_typed, "feat-jobs": feat_jobs, "feat-traces": feat_traces, "feat-onnx": feat_onnx,
         "feat-console": feat_console, "feat-tools": feat_tools}

path = sys.argv[1]
with open(path) as f:
    html = f.read()
seen = []
def place(m):
    seen.append(m.group(2))
    return m.group(1) + "\n" + TILES[m.group(2)]() + m.group(3)
html = re.sub(r'(<div class="tile[^>]*data-tile="([\w-]+)"[^>]*>).*?(\n\s*</div>)', place, html, flags=re.DOTALL)
assert len(seen) == len(set(seen)), sorted(seen)          # art that no tile uses at the moment may stay in TILES
shared = ('<svg class="tile-defs" width="0" height="0" aria-hidden="true" focusable="false"><defs>'
          '<filter id="t-grain" x="0" y="0" width="100%" height="100%" color-interpolation-filters="sRGB">'
          '<feTurbulence type="fractalNoise" baseFrequency="1.1" numOctaves="2" seed="7" stitchTiles="stitch"/>'
          '<feColorMatrix values="0.33 0.33 0.33 0 0  0.33 0.33 0.33 0 0  0.33 0.33 0.33 0 0  0 0 0 0 1"/></filter>'
          '<filter id="t-speck" x="0" y="0" width="100%" height="100%" color-interpolation-filters="sRGB">'   # hero card: grey specks with noisy alpha, reads on black and on white
          '<feTurbulence type="fractalNoise" baseFrequency="0.9" numOctaves="2" seed="11" stitchTiles="stitch"/>'
          '<feColorMatrix values="0 0 0 0 0.5  0 0 0 0 0.5  0 0 0 0 0.5  0.7 0 0 0 -0.14"/></filter>'
          '<pattern id="t-fine" width="12" height="12" patternUnits="userSpaceOnUse"><path d="M12 0H0V12" fill="none" stroke="#fff"/></pattern>'
          '</defs></svg>')
html = re.sub(r'\s*<svg class="tile-defs".*?</svg>', '', html, flags=re.DOTALL)
html = html.replace('  <div class="frame">', '  ' + shared + '\n\n  <div class="frame">', 1)
with open(path, "w") as f:
    f.write(html)
