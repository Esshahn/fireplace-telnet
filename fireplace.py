#!/usr/bin/env python3
"""
Telnet Fireplace – ein Feuer fürs Terminal.

  python3 fireplace.py                 # lokal im eigenen Terminal abspielen
  python3 fireplace.py --serve 2323    # als Telnet-Server (telnet localhost 2323)

Umgebungsvariablen (Server):
  FIREPLACE_PORT          Port, falls --serve ohne Angabe (Standard 2323)
  FIREPLACE_MAX_CLIENTS   maximale gleichzeitige Verbindungen (Standard 10)
  FIREPLACE_MAX_MINUTES   nach so vielen Minuten brennt das Feuer herunter (Standard 180, 0 = nie)

Tasten während der Wiedergabe:
  q   beenden (auch Ctrl-C)

Farben: höchstens 32 aus der xterm-256-Palette, Übergänge per Bayer-Dithering.
"""
import argparse
import asyncio
import math
import os
import random
import sys
import time

FPS = 15

# ---------------------------------------------------------------------------
# Farben
# ---------------------------------------------------------------------------

# Farbverlauf des Feuers: Hitze 0..1 -> RGB
FIRE_STOPS = [
    (0.00, (0, 0, 0)),
    (0.08, (20, 2, 0)),
    (0.18, (90, 10, 2)),
    (0.30, (170, 32, 4)),
    (0.44, (225, 75, 8)),
    (0.58, (250, 125, 20)),
    (0.72, (255, 175, 50)),
    (0.86, (255, 222, 120)),
    (1.00, (255, 248, 215)),
]


def lerp(a, b, t):
    return a + (b - a) * t


def fire_rgb(h):
    if h <= 0:
        return (0, 0, 0)
    if h >= 1:
        return FIRE_STOPS[-1][1]
    for (p0, c0), (p1, c1) in zip(FIRE_STOPS, FIRE_STOPS[1:]):
        if h <= p1:
            t = (h - p0) / (p1 - p0)
            return tuple(int(lerp(c0[i], c1[i], t)) for i in range(3))
    return FIRE_STOPS[-1][1]


# xterm-256 Quantisierung
_CUBE = [0, 95, 135, 175, 215, 255]


def _nearest_cube(v):
    return min(range(6), key=lambda i: abs(_CUBE[i] - v))


def rgb_to_256(r, g, b):
    ri, gi, bi = _nearest_cube(r), _nearest_cube(g), _nearest_cube(b)
    cube_idx = 16 + 36 * ri + 6 * gi + bi
    cr, cg, cb = _CUBE[ri], _CUBE[gi], _CUBE[bi]
    cube_err = (cr - r) ** 2 + (cg - g) ** 2 + (cb - b) ** 2
    grey = int(round((r + g + b) / 3))
    gi_ = max(0, min(23, int(round((grey - 8) / 10))))
    gv = 8 + 10 * gi_
    grey_err = (gv - r) ** 2 + (gv - g) ** 2 + (gv - b) ** 2
    return 232 + gi_ if grey_err < cube_err else cube_idx


HEAT_LEVELS = 64
FIRE_PAL_RGB = [fire_rgb(i / (HEAT_LEVELS - 1)) for i in range(HEAT_LEVELS)]

# ---------------------------------------------------------------------------
# Begrenzte Palette: höchstens 32 Farben aus dem xterm-256-Satz.
# Alle Übergänge entstehen per Bayer-Dithering zwischen benachbarten Rampenfarben.
# ---------------------------------------------------------------------------

def xterm_rgb(n):
    if n >= 232:
        v = 8 + 10 * (n - 232)
        return (v, v, v)
    n -= 16
    return (_CUBE[n // 36], _CUBE[(n // 6) % 6], _CUBE[n % 6])


# Feuer: schwarz -> Rauchgrau -> Dunkelrot -> Rot -> Orange -> Gelb -> Hellgelb
FIRE_RAMP = [16, 232, 233, 52, 88, 124, 130, 166, 202, 208, 214, 215, 221, 222, 223, 229, 230]
# Rückwand: schwarz, Grautöne, dunkles Weinrot nah am Feuer
WALL_RAMP = [16, 232, 233, 234, 235, 52]
WALL_GAIN = 2.3                 # Helligkeit der Wand (größer = heller)
# verkohltes Holz
CHAR_RAMP = [16, 232, 233, 234]
PALETTE = sorted(set(FIRE_RAMP) | set(WALL_RAMP) | set(CHAR_RAMP))
assert len(PALETTE) <= 32, len(PALETTE)
BLACK = 16

# Jeder Rampenfarbe die Hitze zuordnen, bei der der Farbverlauf ihr am nächsten kommt
_N = 1024
_ramp_h = []
_start = 0
for idx in FIRE_RAMP:
    target = xterm_rgb(idx)
    best_i, best_d = _start, 1e9
    for i in range(_start, _N):
        c = fire_rgb(i / (_N - 1))
        d = (c[0] - target[0]) ** 2 + (c[1] - target[1]) ** 2 + (c[2] - target[2]) ** 2
        if d < best_d:
            best_i, best_d = i, d
    _ramp_h.append(best_i / (_N - 1))
    _start = best_i
FIRE_DITHER = []          # pro Hitze-Quant: (Farbe unten, Farbe oben, Anteil oben)
for q in range(256):
    hq = q / 255
    k = 0
    while k + 1 < len(FIRE_RAMP) and _ramp_h[k + 1] <= hq:
        k += 1
    if k + 1 < len(FIRE_RAMP) and _ramp_h[k + 1] > _ramp_h[k]:
        frac = (hq - _ramp_h[k]) / (_ramp_h[k + 1] - _ramp_h[k])
        FIRE_DITHER.append((FIRE_RAMP[k], FIRE_RAMP[k + 1], frac))
    else:
        FIRE_DITHER.append((FIRE_RAMP[k], FIRE_RAMP[k], 0.0))


def sgr(fg, bg):
    """fg/bg sind xterm-256-Farbindizes."""
    return f"\x1b[38;5;{fg};48;5;{bg}m"


_cache256 = {}


def rgb_to_256_cached(c):
    v = _cache256.get(c)
    if v is None:
        v = _cache256[c] = rgb_to_256(*c)
    return v


# ---------------------------------------------------------------------------
# Feuer-Simulation (Pixelraster, 2 Pixel pro Textzeile dank Halbblöcken)
# ---------------------------------------------------------------------------

class Noise:
    """Glattes 2D-Value-Noise mit mehreren Oktaven."""

    def __init__(self, seed=None):
        rnd = random.Random(seed)
        p = list(range(256))
        rnd.shuffle(p)
        self.p = p + p
        self.v = [rnd.random() for _ in range(256)]

    def _n(self, x, y):
        xi, yi = int(math.floor(x)), int(math.floor(y))
        xf, yf = x - xi, y - yi
        xi &= 255
        yi &= 255
        p, v = self.p, self.v
        a = v[p[p[xi] + yi]]
        b = v[p[p[xi + 1] + yi]]
        c = v[p[p[xi] + yi + 1]]
        d = v[p[p[xi + 1] + yi + 1]]
        u = xf * xf * (3 - 2 * xf)
        w = yf * yf * (3 - 2 * yf)
        return (a + (b - a) * u) + ((c + (d - c) * u) - (a + (b - a) * u)) * w

    def fbm(self, x, y):
        return (self._n(x, y) * 0.55 + self._n(x * 2.1, y * 2.1) * 0.3
                + self._n(x * 4.3, y * 4.3) * 0.15)


class Fire:
    """Flammen aus nach oben strömendem Rauschen, geformt durch eine Hülle."""

    def __init__(self, w, h):
        self.w, self.h = w, h
        self.t = 0.0
        self.noise = Noise()
        self.heat = [[0.0] * w for _ in range(h)]
        self.sparks = []  # [x, y, vx, vy, life, max_life, phase]
        self.next_burst = 2.0
        self.spark_px = {}
        self.flamelets = []  # abgelöste Flammenspitzen: [x, y, rx, ry, heat, life, max_life, vy, id]
        # Pixel-Seitenverhältnis: Halbblöcke sind etwa quadratisch
        self.cx = (w - 1) / 2
        self.half = max(8.0, min(w * 0.25, h * 0.6))   # halbe Feuerbreite am Boden
        self.flame_h = h * 0.78                          # maximale Flammenhöhe
        # ein dauerhafter, kräftiger Herd in der Mitte + mehrere kleine drumherum
        self.sources = [{
            "id": 0.0, "x": self.cx, "w": self.half * 0.38, "hgt": 0.85, "s": 0.9,
            "target": 0.9, "retarget": 1.0, "life": float("inf"), "drift": 0.4, "core": True,
            "phase": 0.0, "freq": 1.3,
        }]
        for _ in range(4):
            self.sources.append(self._new_source(initial=True))

    def _new_source(self, initial=False):
        """Ein einzelner Brandherd irgendwo auf den Scheiten."""
        # Stelle wählen, an der gerade am wenigsten brennt
        existing = [q["x"] for q in getattr(self, "sources", [])]
        cands = [self.cx + random.uniform(-0.8, 0.8) * self.half for _ in range(10)]
        x = max(cands, key=lambda c: min([abs(c - e) for e in existing] or [99]))
        return {
            "id": random.uniform(0, 200),
            "x": x,
            "w": self.half * random.uniform(0.18, 0.32),       # halbe Breite am Fuß
            "hgt": random.uniform(0.3, 0.75),                 # Höhe relativ zur max. Flammenhöhe
            "s": random.uniform(0.3, 0.9) if initial else 0.0, # aktuelle Stärke
            "target": random.uniform(0.4, 1.0),
            "retarget": random.uniform(1.0, 4.0),
            "life": random.uniform(6.0, 18.0),
            "drift": random.uniform(-0.6, 0.6),
            "phase": random.random(),
            "freq": random.uniform(1.0, 1.8),      # Puls-Frequenz (Hz), vgl. f = 0,48·sqrt(g/d)
        }

    def _update_sources(self, dt):
        for src in self.sources:
            src["retarget"] -= dt
            src["life"] -= dt
            if src["retarget"] <= 0:
                src["retarget"] = random.uniform(1.2, 3.5)
                if src.get("core"):
                    src["target"] = random.choice((0.75, 0.85, 0.95, 1.0, 1.0))
                    src["hgt_t"] = random.uniform(0.7, 1.0)
                else:
                    # meist mittelstark, ab und zu ein kräftiges Aufflackern
                    src["target"] = random.choice((0.4, 0.55, 0.7, 0.8, 0.9, 1.0))
                    src["hgt_t"] = min(0.85, max(0.25, src["hgt"] + random.uniform(-0.2, 0.2)))
            if src["life"] <= 0:
                src["target"] = 0.0
            # Pulsieren: Flamme wächst, schnürt sich ein, Spitze reißt ab
            old = src["phase"]
            src["phase"] += dt * src["freq"] * (0.8 + 0.4 * random.random())
            if src["phase"] >= 1.0:
                src["phase"] -= 1.0
                src["freq"] = min(1.9, max(0.9, src["freq"] + random.uniform(-0.15, 0.15)))
            if old < 0.25 <= src["phase"]:
                if src["s"] > 0.3 and random.random() < 0.6:
                    top = self.h - 1 - self.flame_h * src["hgt"] * (0.6 + 0.4 * src["s"]) * 0.82
                    life = random.uniform(0.10, 0.25)
                    self.flamelets.append([
                        src["x"] + random.uniform(-1.5, 1.5), top,
                        src["w"] * random.uniform(0.18, 0.35), self.flame_h * src["hgt"] * random.uniform(0.07, 0.13),
                        src["s"] * random.uniform(0.55, 0.85), life, life,
                        -self.flame_h * random.uniform(1.2, 2.0), src["id"],
                    ])
            # Höhe wächst/schrumpft weich zur Zielhöhe
            ht = src.get("hgt_t", src["hgt"])
            src["hgt"] += (ht - src["hgt"]) * min(1.0, dt * (0.9 if ht > src["hgt"] else 0.4))
            # sanft auf das Ziel zulaufen
            # aufflammen geht schneller als abklingen
            rate = 1.4 if src["target"] > src["s"] else 0.5
            src["s"] += (src["target"] - src["s"]) * min(1.0, dt * rate)
            # langsam auf dem Holz wandern
            src["x"] += src["drift"] * dt
            lim = 0.15 if src.get("core") else 0.85
            lo, hi = self.cx - self.half * lim, self.cx + self.half * lim
            if src["x"] < lo or src["x"] > hi:
                src["drift"] = -src["drift"]
        # erloschene Herde ersetzen; Anzahl schwankt zwischen 3 und 6
        self.sources = [s for s in self.sources if not (s["life"] <= 0 and s["s"] < 0.03)]
        while len(self.sources) < 3 or (len(self.sources) < 6 and random.random() < dt * 0.15):
            self.sources.append(self._new_source())

    def step(self, dt):
        w, h = self.w, self.h
        self.t += dt
        self._update_sources(dt)
        t = self.t
        n = self.noise
        wind = math.sin(t * 0.45) * 0.5 + math.sin(t * 1.3) * 0.25
        flicker = 1.0 + 0.025 * math.sin(t * 5.3) + 0.015 * math.sin(t * 8.9)
        half, fh, cx = self.half, self.flame_h, self.cx
        rise = t * 2.6          # Geschwindigkeit, mit der die Struktur nach oben wandert
        srcs = self.sources
        # abgelöste Flammenstücke bewegen
        alive = []
        for fl in self.flamelets:
            fl[5] -= dt
            fl[1] += fl[7] * dt
            fl[0] += wind * dt * 3
            if fl[5] > 0:
                alive.append(fl)
        self.flamelets = alive

        for y in range(h):
            row = self.heat[y]
            yb = (h - 1 - y) / fh                       # 0 = Boden, 1 = max. Flammenhöhe
            if yb > 1.2:
                for x in range(w):
                    row[x] = 0.0
                continue
            bend = wind * yb * yb * half * 0.18
            amp = 0.35 + 0.8 * yb                       # oben zerfasern die Flammen
            ny = y * 0.075 + rise
            # pro Brandherd: Breite und Hitze in dieser Höhe vorberechnen
            rowsrc = []
            for src in srcs:
                if src["s"] < 0.02:
                    continue
                ph = src["phase"]
                # Höhe pulsiert weich (Sinus statt Sägezahn): kein Zurückspringen
                grow = 0.88 + 0.12 * math.sin(ph * 2.0 * math.pi)
                hgt = src["hgt"] * (0.6 + 0.4 * src["s"]) * grow
                ys = yb / hgt
                if ys >= 1.0:
                    continue
                # bauchig unten, spitz oben
                width = src["w"] * (1.0 - ys) ** 0.55 * (1.0 + 0.35 * math.sin(ys * math.pi)) * (0.7 + 0.3 * src["s"])
                # Einschnürung kurz vor dem Abreißen
                k = max(0.0, math.sin(ph * 2.0 * math.pi))   # stärkste Einschnürung auf dem Höhepunkt
                width *= 1.0 - 0.55 * k * k * math.exp(-((ys - 0.74) / 0.1) ** 2)
                if width < 0.4:
                    continue
                flick = 0.88 + 0.12 * n._n(src["x"] * 0.7, t * 3.5)
                heat = min(1.0, (1.0 - ys) ** 0.7 * src["s"] * flick)
                rowsrc.append((src["x"] + bend, width, heat, src["id"]))
            # abgelöste Stücke in dieser Zeile
            for fl in self.flamelets:
                dy = (y - fl[1]) / fl[3]
                if -1.0 < dy < 1.0:
                    rx = fl[2] * math.sqrt(1.0 - dy * dy)
                    if rx > 0.4:
                        life = fl[5] / fl[6]
                        rowsrc.append((fl[0], rx, fl[4] * life * (1.0 - dy * dy), fl[8]))
            if not rowsrc:
                for x in range(w):
                    row[x] = 0.0
                continue
            # kräftiges, schnelles seitliches Wabern (Domain Warping), nach oben stärker
            wob = [(n._n(r[3] * 3.1 + 11.0, ny * 1.1 + t * 1.0) - 0.5) * (1.5 + 6.0 * yb) for r in rowsrc]
            for x in range(w):
                # weiche Vereinigung der einzelnen Flammen
                keep = 1.0
                for i, (sx, width, heat, _sid) in enumerate(rowsrc):
                    dx = (x - sx - wob[i]) / width
                    e = 1.0 - dx * dx
                    if e > 0:
                        keep *= 1.0 - heat * e
                env = 1.0 - keep
                if env < 0.02:
                    row[x] = 0.0
                    continue
                turb = n.fbm(x * 0.15 + 7.0, ny * 1.25)
                v = env * 1.3 + (turb - 0.5) * amp * (0.8 + env) - 0.06
                v *= flicker
                row[x] = 0.0 if v < 0 else (1.0 if v > 1 else v)

        # Funken: selten, starten glutorange und verglühen
        self.next_burst -= dt
        if self.next_burst <= 0:
            self.next_burst = random.uniform(1.0, 3.5)
            for _ in range(random.choice((1, 1, 1, 2, 2, 3))):
                life = random.uniform(1.2, 2.6)
                src = max(self.sources, key=lambda q: q["s"] * random.random())
                self.sparks.append([
                    src["x"] + random.uniform(-1, 1), h - 1 - fh * src["hgt"] * src["s"] * random.uniform(0.5, 0.8),
                    random.uniform(-1.0, 1.0), -random.uniform(7, 13),
                    life, life, random.uniform(0, 6.28),
                ])
        alive = []
        for sp in self.sparks:
            sp[6] += dt * 4
            sp[0] += (sp[2] + wind * 2.0 + math.sin(sp[6]) * 1.0) * dt
            sp[1] += sp[3] * dt
            sp[3] *= 0.993
            sp[4] -= dt
            if sp[4] > 0 and 0 <= sp[1] < h and 0 <= sp[0] < w:
                alive.append(sp)
        self.sparks = alive
        self.spark_px = {}
        for sp in alive:
            k = (int(sp[0]), int(sp[1]))
            life = sp[4] / sp[5]
            self.spark_px[k] = max(self.spark_px.get(k, 0), 0.22 + 0.33 * life)

    def pixel(self, x, y):
        v = self.heat[y][x]
        sp = self.spark_px.get((x, y))
        return v if sp is None or sp < v else sp


# ---------------------------------------------------------------------------
# Szene: Feuer + Holzscheite
# ---------------------------------------------------------------------------

LOG_DARK = (48, 28, 16)
LOG_MID = (80, 48, 26)


BAYER4 = [
    [0, 8, 2, 10],
    [12, 4, 14, 6],
    [3, 11, 1, 9],
    [15, 7, 13, 5],
]



class Scene:
    def __init__(self, cols, rows):
        self.resize(cols, rows)

    def resize(self, cols, rows):
        self.cols = max(40, min(cols, 200))
        self.rows = max(16, min(rows, 80))
        # Feuer füllt das ganze Fenster (letzte Zeile = Statuszeile)
        self.ox, self.oy = 0, 0
        self.ow = self.cols
        self.oh = self.rows - 1
        self.fire = Fire(self.ow, self.oh * 2)
        self.static = self._build_static()
        self.brick = self._build_bricks()
        self.log_r = max(1.6, self.fire.half * 0.11)
        # Holzscheite bewegen sich nie: Geometrie einmal berechnen und zwischenspeichern
        fw, fh = self.fire.w, self.fire.h
        self.logmask = [[self._log_mask_calc(px, py) for px in range(fw)] for py in range(fh)]
        self.light = 0.0
        # angezeigte Wandfarbe pro Pixel; wird zeilenweise im Wechsel aktualisiert
        self.wall_shown = [[None] * fw for _ in range(fh)]
        self.wall_phase = 0
        for a in ("lx_s", "ly_s", "lx", "ly", "light_q"):
            if hasattr(self, a):
                delattr(self, a)
        self.prev_frame = None

    def _build_bricks(self):
        """Albedo der Kamin-Rückwand (Schamottsteine) pro Pixel, 0..1."""
        w, h = self.fire.w, self.fire.h
        bh, bw = 6, 14            # Steinhöhe/-breite in Pixeln
        rnd = random.Random(7)
        shade = {}
        grid = []
        for y in range(h):
            row = []
            course = y // bh
            off = (bw // 2) if course % 2 else 0
            for x in range(w):
                col = (x + off) // bw
                if y % bh == 0 or (x + off) % bw == 0:
                    row.append(0.25)                       # Fuge
                else:
                    k = (course, col)
                    if k not in shade:
                        shade[k] = rnd.uniform(0.75, 1.0)  # jeder Stein etwas anders
                    row.append(shade[k])
            grid.append(row)
        return grid

    def _build_static(self):
        """Kein Rahmen mehr: jede Zelle gehört zum Feuer."""
        return [[None] * self.cols for _ in range(self.rows - 1)]

    def _log_mask_calc(self, px, py):
        """Holzscheite unten in der Mitte (Pixelkoordinaten). Liefert (d, u) oder None."""
        f = self.fire
        base = f.h - 1
        half = f.half
        r = max(1.6, half * 0.11)
        cx = f.cx
        logs = (
            (cx - half * 0.75, base - r * 0.6, cx + half * 0.30, base - r * 2.4, r),
            (cx + half * 0.75, base - r * 0.6, cx - half * 0.30, base - r * 2.4, r),
            (cx - half * 0.60, base - r * 0.2, cx + half * 0.60, base - r * 0.2, r * 0.85),
        )
        for x0, y0, x1, y1, rr in logs:
            dx, dy = x1 - x0, y1 - y0
            L2 = dx * dx + dy * dy
            t = max(0.0, min(1.0, ((px - x0) * dx + (py - y0) * dy) / L2))
            cx_, cy_ = x0 + t * dx, y0 + t * dy
            d = math.hypot((px - cx_) * 0.3, py - cy_)
            if d < rr:
                return d / rr, t
        return None

    def _update_light(self):
        """Gesamthelligkeit und Schwerpunkt des Feuers -> Beleuchtung der Rückwand."""
        f = self.fire
        tot = sx = sy = 0.0
        for y in range(0, f.h, 2):
            row = f.heat[y]
            for x in range(0, f.w, 2):
                v = row[x]
                if v > 0.1:
                    tot += v
                    sx += v * x
                    sy += v * y
        tx, ty = (sx / tot, sy / tot) if tot > 0 else (f.cx, f.h * 0.8)
        # Schwerpunkt geglättet und auf ganze Pixel gerastert: der Lichtkegel wandert ruhig mit,
        # statt die Wand in jedem Bild neu zu dithern (spart viel Bandbreite)
        if not hasattr(self, "lx_s"):
            self.lx_s, self.ly_s = tx, ty
        self.lx_s += (tx - self.lx_s) * 0.12
        self.ly_s += (ty - self.ly_s) * 0.12
        # Hysterese: Lichtkegel springt erst nach 3 Pixeln Abweichung weiter
        if not hasattr(self, "lx") or abs(self.lx_s - self.lx) >= 3 or abs(self.ly_s - self.ly) >= 3:
            self.lx, self.ly = round(self.lx_s), round(self.ly_s)
        # normiert auf die Feuergröße, geglättet: reagiert, ohne zu zappeln
        target = min(1.3, tot / max(1.0, f.half * f.flame_h * 0.12))
        self.light += (target - self.light) * 0.18
        # Hysterese: Helligkeitsstufe wechselt erst bei deutlicher Änderung
        if not hasattr(self, "light_q") or abs(self.light - self.light_q) > 0.08:
            self.light_q = round(self.light * 12) / 12
        self.lr = max(f.half * 1.6, f.flame_h * 0.9)   # Reichweite des Lichts

    def _bg(self, px, py):
        lx, ly, lr = self.lx, self.ly, self.lr
        dx = (px - lx) / lr
        dy = (py - ly) / (lr * 0.9)
        L = self.light_q / (1.0 + 3.5 * (dx * dx + dy * dy))
        L -= 0.07                      # Licht läuft weich in Schwarz aus, ohne harte Kante
        if L <= 0:
            return BLACK
        v = self.brick[py][px] * L * WALL_GAIN * (len(WALL_RAMP) - 1)
        q = int(v + BAYER4[py & 3][px & 3] / 16.0)
        return WALL_RAMP[min(len(WALL_RAMP) - 1, q)]

    @staticmethod
    def _fire_idx(h, px, py):
        if h <= 0:
            return BLACK
        a, b, f = FIRE_DITHER[min(255, int(h * 255))]
        return b if f > BAYER4[py & 3][px & 3] / 16.0 else a

    def _log_mask(self, px, py):
        if 0 <= py < self.fire.h and 0 <= px < self.fire.w:
            return self.logmask[py][px]
        return None

    def cells(self):
        """Berechnet das aktuelle Bild als Liste von Zeilen mit (fg, bg, char)."""
        fire = self.fire
        self._update_light()
        logmask = self.logmask
        heat = fire.heat
        sparks = fire.spark_px
        wall = self.wall_shown
        self.wall_phase = (self.wall_phase + 1) & 3
        phase = self.wall_phase
        grid = []
        for y in range(self.rows - 1):
            row = []
            for x in range(self.cols):
                px = x - self.ox
                py_top = (y - self.oy) * 2
                cols = []
                for py in (py_top, py_top + 1):
                    lm = logmask[py][px]
                    h = heat[py][px]
                    if sparks:
                        sp = sparks.get((px, py))
                        if sp is not None and sp > h:
                            h = sp
                    if lm is not None:
                        d, u = lm
                        # verkohltes Holz mit glühenden Rissen; mittig unten liegt die Hauptglut
                        crack = fire.noise._n(px * 0.5 + 40, py * 0.9 + fire.t * 0.4)
                        cdx = (px - fire.cx) / (fire.half * 0.55)
                        core = max(0.0, 1.0 - cdx * cdx) * max(0.0, (py - (fire.h - 1 - self.log_r * 2.6)) / (self.log_r * 2.6))
                        pulse = 0.85 + 0.15 * fire.noise._n(px * 0.3 + 90, fire.t * 1.5)
                        glow = 0.0
                        thr = 0.72 - 0.25 * core
                        if crack > thr:
                            glow = (crack - thr) * 2.6
                        glow = max(glow, core * 0.62 * pulse, h * 0.45 * d)
                        if glow > 0.16:
                            c = self._fire_idx(min(0.82, glow), px, py)
                        else:
                            k = (1.0 - d) * 0.8 * (len(CHAR_RAMP) - 1)
                            c = CHAR_RAMP[min(len(CHAR_RAMP) - 1, int(k + BAYER4[py & 3][px & 3] / 16.0))]
                    elif h < 0.12:
                        # Rückwand, vom Feuer beleuchtet; schwache Flammenränder darüber
                        c = self._fire_idx(h, px, py) if h > 0.05 else BLACK
                        if c == BLACK:
                            # Licht ändert sich -> nur jede 4. Zeile pro Bild neu (sanftes Überblenden)
                            c = wall[py][px]
                            if c is None or (y & 3) == phase:
                                c = self._bg(px, py)
                                wall[py][px] = c
                    else:
                        c = self._fire_idx(h, px, py)
                    cols.append(c)
                if cols[0] == cols[1]:
                    row.append((cols[1], cols[1], " "))
                else:
                    row.append((cols[0], cols[1], "\u2580"))
            grid.append(row)
        return grid

    def frame(self, full=False):
        """ANSI-Ausgabe. Ohne full werden nur geänderte Zeichen gesendet."""
        grid = self.cells()
        out = encode(grid, None if full else self.prev_frame, self.cols, self.rows)
        self.prev_frame = grid
        return out


def encode(grid, prev, cols, rows):
    """Wandelt ein Bild in ANSI um; mit prev nur die Änderungen gegenüber prev."""
    out = []
    cur_fg = cur_bg = None
    for y, row in enumerate(grid):
        prow = prev[y] if prev else None
        n = len(row)
        x = 0
        cx = -1                       # Spalte, an der der Cursor gerade steht (-1 = unbekannt)
        while x < n:
            if prow is not None and row[x] == prow[x]:
                x += 1
                continue
            # kurze Lücken lieber überschreiben als den Cursor neu zu setzen
            if cx < 0 or x - cx > 3:
                out.append(f"\x1b[{y + 1};{x + 1}H")
                start = x
            else:
                start = cx
            for i in range(start, x + 1):
                fg, bg, ch = row[i]
                if ch == " ":
                    if bg != cur_bg:
                        out.append(f"\x1b[48;5;{bg}m")
                        cur_bg = bg
                else:
                    if fg != cur_fg and bg != cur_bg:
                        out.append(f"\x1b[38;5;{fg};48;5;{bg}m")
                    elif fg != cur_fg:
                        out.append(f"\x1b[38;5;{fg}m")
                    elif bg != cur_bg:
                        out.append(f"\x1b[48;5;{bg}m")
                    cur_fg, cur_bg = fg, bg
                out.append(ch)
            x += 1
            cx = x
    if prev is None:
        label = "telnet fireplace.awsm.de"
        col = max(1, (cols - len(label)) // 2 + 1)
        out.append(f"\x1b[{rows};1H\x1b[0m\x1b[2K\x1b[{rows};{col}H\x1b[2m{label}\x1b[0m")
    elif out:
        out.append("\x1b[0m")
    return "".join(out)


# ---------------------------------------------------------------------------
# Telnet
# ---------------------------------------------------------------------------

IAC, DONT, DO, WONT, WILL, SB, SE = 255, 254, 253, 252, 251, 250, 240
ECHO, SGA, NAWS = 1, 3, 31


class TelnetParser:
    """Entfernt Telnet-Steuersequenzen, liefert Nutzdaten und meldet NAWS."""

    def __init__(self):
        self.state = "data"
        self.sb = bytearray()
        self.size = None

    def feed(self, data):
        out = bytearray()
        for b in data:
            if self.state == "data":
                if b == IAC:
                    self.state = "iac"
                else:
                    out.append(b)
            elif self.state == "iac":
                if b == IAC:
                    out.append(IAC)
                    self.state = "data"
                elif b in (DO, DONT, WILL, WONT):
                    self.state = "opt"
                elif b == SB:
                    self.sb.clear()
                    self.state = "sb"
                else:
                    self.state = "data"
            elif self.state == "opt":
                self.state = "data"
            elif self.state == "sb":
                if b == IAC:
                    self.state = "sb_iac"
                else:
                    self.sb.append(b)
            elif self.state == "sb_iac":
                if b == SE:
                    if len(self.sb) >= 5 and self.sb[0] == NAWS:
                        w = (self.sb[1] << 8) | self.sb[2]
                        h = (self.sb[3] << 8) | self.sb[4]
                        if w and h:
                            self.size = (w, h)
                    self.state = "data"
                else:
                    self.sb.append(b)
                    self.state = "sb"
        return bytes(out)


MAX_CLIENTS = int(os.environ.get("FIREPLACE_MAX_CLIENTS", "10"))
STALL_TIMEOUT = 10.0      # Sekunden: so lange darf ein Client nichts abnehmen
HANDSHAKE_TIMEOUT = 10.0  # Sekunden: so lange warten wir auf eine Telnet-Antwort
_clients = 0


def _tune_socket(writer):
    """TCP-Keepalive, damit verschwundene Gegenstellen erkannt werden."""
    sock = writer.get_extra_info("socket")
    if sock is None:
        return
    try:
        import socket as _s
        sock.setsockopt(_s.SOL_SOCKET, _s.SO_KEEPALIVE, 1)
        for name, val in (("TCP_KEEPIDLE", 30), ("TCP_KEEPINTVL", 10), ("TCP_KEEPCNT", 3)):
            if hasattr(_s, name):
                sock.setsockopt(_s.IPPROTO_TCP, getattr(_s, name), val)
        if hasattr(_s, "TCP_USER_TIMEOUT"):
            sock.setsockopt(_s.IPPROTO_TCP, _s.TCP_USER_TIMEOUT, int(STALL_TIMEOUT * 1000))
    except OSError:
        pass


async def _drain(writer, timeout=STALL_TIMEOUT):
    """drain() mit Zeitlimit — ein Client, der nicht mehr liest, blockiert sonst ewig."""
    await asyncio.wait_for(writer.drain(), timeout)


async def handle_client(reader, writer):
    global _clients
    peer = writer.get_extra_info("peername")
    if _clients >= MAX_CLIENTS:
        print(f"reject {peer} (full: {_clients}/{MAX_CLIENTS})", flush=True)
        try:
            writer.write(b"\r\nThe fireplace is full right now. Please come back later.\r\n")
            await _drain(writer, 3)
            writer.close()
        except Exception:
            writer.transport.abort()
        return
    _clients += 1
    _tune_socket(writer)
    try:
        await _session(reader, writer, peer)
    except Exception as e:
        print(f"error {peer}: {e!r}", flush=True)
    finally:
        _clients -= 1
        if not writer.transport.is_closing():
            writer.transport.abort()


BUF_LIMIT = 48 * 1024     # Bytes im Sendepuffer, ab denen Bilder ausgelassen werden
MAX_MINUTES = float(os.environ.get("FIREPLACE_MAX_MINUTES", "180"))  # 0 = unbegrenzt


class Viewer:
    def __init__(self, writer):
        self.writer = writer
        self.needs_full = True     # nächstes Bild komplett senden
        self.stall_since = None
        self.dead = None           # Grund, falls die Verbindung aufgegeben wurde


class Hearth:
    """Ein Feuer pro Fenstergröße — alle Zuschauer mit dieser Größe sehen dasselbe.

    Simulation und Bildaufbau laufen nur einmal pro Bild, egal wie viele zuschauen.
    """
    hearths = {}

    def __init__(self, size):
        self.size = size
        self.scene = Scene(*size)
        self.viewers = set()
        self.task = None

    @classmethod
    def join(cls, size, viewer):
        h = cls.hearths.get(size)
        if h is None:
            h = cls.hearths[size] = Hearth(size)
        viewer.needs_full = True
        h.viewers.add(viewer)
        if h.task is None:
            h.task = asyncio.create_task(h._run())
        return h

    def leave(self, viewer):
        self.viewers.discard(viewer)

    async def _run(self):
        dt = 1.0 / FPS
        cols, rows = self.size
        prev = None
        try:
            while self.viewers:
                t0 = time.monotonic()
                self.scene.fire.step(dt)
                grid = self.scene.cells()
                delta = encode(grid, prev, cols, rows).encode("utf-8") if prev else None
                full = None
                now = time.monotonic()
                for v in list(self.viewers):
                    tr = v.writer.transport
                    if tr.is_closing():
                        v.dead = v.dead or "connection lost"
                        continue
                    if tr.get_write_buffer_size() >= BUF_LIMIT:
                        # Leitung zu langsam: Bild auslassen, danach neu synchronisieren
                        v.needs_full = True
                        if v.stall_since is None:
                            v.stall_since = now
                        elif now - v.stall_since > STALL_TIMEOUT:
                            v.dead = "stalled"
                        continue
                    v.stall_since = None
                    if v.needs_full or delta is None:
                        if full is None:
                            full = encode(grid, None, cols, rows).encode("utf-8")
                        v.writer.write(full)
                        v.needs_full = False
                    elif delta:
                        v.writer.write(delta)
                prev = grid
                await asyncio.sleep(max(0.0, dt - (time.monotonic() - t0)))
        finally:
            self.task = None
            if Hearth.hearths.get(self.size) is self:
                del Hearth.hearths[self.size]


async def _session(reader, writer, peer):
    print(f"connect {peer} ({_clients}/{MAX_CLIENTS})", flush=True)
    writer.write(bytes([IAC, WILL, ECHO, IAC, WILL, SGA, IAC, DO, NAWS]))
    await _drain(writer)

    parser = TelnetParser()
    state = {"quit": False, "size": (80, 24), "telnet": False}

    async def reader_task():
        try:
            while not state["quit"]:
                data = await reader.read(256)
                if not data:
                    state["quit"] = True
                    state["eof"] = True
                    break
                if IAC in data:
                    state["telnet"] = True
                payload = parser.feed(data)
                if parser.size:
                    state["size"] = parser.size
                for ch in payload:
                    if ch in (ord("q"), ord("Q"), 3, 4):
                        state["quit"] = True
        except Exception:
            state["quit"] = True

    rt = asyncio.create_task(reader_task())
    await asyncio.sleep(0.3)  # kurz auf NAWS warten

    viewer = Viewer(writer)
    size = state["size"]
    writer.write(b"\x1b[?25l\x1b[2J")
    hearth = Hearth.join(size, viewer)
    t_start = time.monotonic()
    reason = "bye"
    try:
        while not state["quit"]:
            await asyncio.sleep(0.2)
            elapsed = time.monotonic() - t_start
            # Kein Telnet-Client (Portscanner, Bots)? Dann Platz freigeben.
            if not state["telnet"] and elapsed > HANDSHAKE_TIMEOUT:
                reason = "no telnet negotiation"
                break
            if MAX_MINUTES and elapsed > MAX_MINUTES * 60:
                reason = "burned down"
                break
            if viewer.dead:
                reason = viewer.dead
                break
        if state.get("eof"):
            reason = "closed by client"
            if state["size"] != size:
                hearth.leave(viewer)
                size = state["size"]
                writer.write(b"\x1b[0m\x1b[2J")
                hearth = Hearth.join(size, viewer)
    finally:
        hearth.leave(viewer)
        rt.cancel()
        try:
            if reason == "burned down":
                writer.write(b"\x1b[0m\x1b[2J\x1b[H\x1b[?25hThe fire has burned down. Reconnect to rekindle it.\r\n")
                await _drain(writer, 2)
            elif reason in ("bye", "no telnet negotiation"):
                writer.write(b"\x1b[0m\x1b[2J\x1b[H\x1b[?25hStay warm. Bye!\r\n")
                await _drain(writer, 2)
            writer.close()
        except Exception:
            writer.transport.abort()
        print(f"disconnect {peer} ({reason})", flush=True)


async def serve(port):
    server = await asyncio.start_server(handle_client, "0.0.0.0", port)
    print(f"telnet fireplace listening on :{port}", flush=True)
    async with server:
        await server.serve_forever()


# ---------------------------------------------------------------------------
# Lokale Wiedergabe
# ---------------------------------------------------------------------------

def play_local():
    import select
    import termios
    import tty

    size = os.get_terminal_size()
    scene = Scene(size.columns, size.lines)
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    tty.setcbreak(fd)
    sys.stdout.write("\x1b[?25l\x1b[2J")
    try:
        while True:
            t0 = time.monotonic()
            if select.select([sys.stdin], [], [], 0)[0]:
                ch = sys.stdin.read(1)
                if ch in "qQ":
                    break
            s = os.get_terminal_size()
            if (s.columns, s.lines) != (scene.cols, scene.rows):
                scene.resize(s.columns, s.lines)
                sys.stdout.write("\x1b[0m\x1b[2J")
            scene.fire.step(1 / FPS)
            sys.stdout.write(scene.frame())
            sys.stdout.flush()
            time.sleep(max(0, 1 / FPS - (time.monotonic() - t0)))
    except KeyboardInterrupt:
        pass
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
        sys.stdout.write("\x1b[0m\x1b[2J\x1b[H\x1b[?25h")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Telnet Fireplace")
    ap.add_argument("--serve", type=int, metavar="PORT", nargs="?",
                    const=int(os.environ.get("FIREPLACE_PORT", "2323")),
                    help="als Telnet-Server starten (Standard-Port: $FIREPLACE_PORT oder 2323)")
    args = ap.parse_args()
    if args.serve:
        try:
            asyncio.run(serve(args.serve))
        except KeyboardInterrupt:
            pass
    else:
        play_local()
