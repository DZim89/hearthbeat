"""Finds the printed table on a photo of a wall calendar, and cuts out one picture per day.

Plain geometry, no model: the table has 7 columns and some rows of thin dark lines, seen from
an angle. ffmpeg opens the photo and cuts it, so no picture library is needed.
"""

from __future__ import annotations

import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

COLUMNS = 7
WIDTH = 1000                    # of the small grey copy that the lines are looked for in
CELL = (320, 240)               # of each picture of a day
Point = tuple[float, float]


class NoTable(RuntimeError):
    """The lines of the calendar were not found. Better no reading than one of the wrong day."""


def _ffmpeg(*args: str, program: str = "ffmpeg") -> bytes:
    try:
        run = subprocess.run([program, "-v", "error", *args], stdin=subprocess.DEVNULL, capture_output=True, timeout=120)
    except FileNotFoundError as e:
        raise RuntimeError("ffmpeg is not installed on this machine") from e
    if run.returncode:
        raise NoTable("the photo could not be opened")
    return run.stdout


@dataclass(frozen=True)
class Grey:
    width: int
    height: int
    pixels: bytes


def width_of(photo: Path, grey: Grey) -> int:
    """In pixels, the way the photo is seen: a phone writes down a turned one lying on its side."""
    out = _ffmpeg("-select_streams", "v:0", "-show_entries", "stream=width,height", "-of", "csv=p=0", str(photo), program="ffprobe")
    width, height = (int(n) for n in out.split()[0].strip(b",").split(b",")[:2])
    return width if (width > height) == (grey.width > grey.height) else height


def open_grey(photo: Path) -> Grey:
    """A PGM is a short text header and then one byte per pixel."""
    data = _ffmpeg("-i", str(photo), "-frames:v", "1", "-vf", f"scale={WIDTH}:-2", "-pix_fmt", "gray", "-f", "image2pipe", "-c:v", "pgm", "-")
    magic, size, _, pixels = data.split(b"\n", 3)
    width, height = (int(n) for n in size.split())
    if magic != b"P5" or len(pixels) != width * height:
        raise NoTable("the photo could not be opened")
    return Grey(width, height, pixels)


# ---- straight lines seen from an angle --------------------------------------

def _solve(rows: list[list[float]]) -> list[float]:
    """Gauss, for a small square system with its right side as the last column."""
    n = len(rows)
    for i in range(n):
        best = max(range(i, n), key=lambda r: abs(rows[r][i]))
        if abs(rows[best][i]) < 1e-12:
            raise NoTable("the lines do not form a table")
        rows[i], rows[best] = rows[best], rows[i]
        for r in range(n):
            if r != i and rows[r][i]:
                f = rows[r][i] / rows[i][i]
                rows[r] = [a - f * b for a, b in zip(rows[r], rows[i], strict=True)]
    return [row[n] / row[i] for i, row in enumerate(rows)]


def _fit(pairs: list[tuple[Point, Point]]) -> list[float]:
    """The view that takes (u, v) in the table, 0 to 1 each, to (x, y) in the photo. Least squares."""
    normal = [[0.0] * 9 for _ in range(8)]
    for (u, v), (x, y) in pairs:
        for row, right in (([u, v, 1, 0, 0, 0, -u * x, -v * x], x), ([0, 0, 0, u, v, 1, -u * y, -v * y], y)):
            for i in range(8):
                for j in range(8):
                    normal[i][j] += row[i] * row[j]
                normal[i][8] += row[i] * right
    return _solve(normal)


def see(view: list[float], u: float, v: float) -> Point:
    a, b, c, d, e, f, g, h = view
    w = g * u + h * v + 1
    return (a * u + b * v + c) / w, (d * u + e * v + f) / w


def _thin_lines(grey: Grey) -> tuple[bytearray, bytearray]:
    """How much darker each pixel is than both sides of it: across, for upright lines, and down, for level ones."""
    w, h, p = grey.width, grey.height, grey.pixels
    upright, level = bytearray(w * h), bytearray(w * h)
    for y in range(3, h - 3):
        for i in range(y * w + 3, y * w + w - 3):
            here = p[i]
            if (d := min(p[i - 3], p[i + 3]) - here) > 0:
                upright[i] = d
            if (d := min(p[i - 3 * w], p[i + 3 * w]) - here) > 0:
                level[i] = d
    return upright, level


PIECES = 24                     # each line of the table is looked for in this many places
DARKER = 5                      # of 255. Printed lines are pale


class _Search:
    def __init__(self, grey: Grey):
        self.grey = grey
        self.upright, self.level = _thin_lines(grey)

    def _shift(self, view: list[float], u: float, v: float, upright: bool, reach: int) -> int | None:
        """How far from where the view puts it this piece of a line really is."""
        w, h = self.grey.width, self.grey.height
        lines, step, half = (self.upright, 1, (0.0, 0.5 / PIECES)) if upright else (self.level, w, (0.5 / PIECES, 0.0))
        spots = []
        for k in range(-3, 4):
            x, y = see(view, u + half[0] * k / 3, v + half[1] * k / 3)
            x, y = round(x), round(y)
            if not (reach + 1 < x < w - reach - 2 and reach + 1 < y < h - reach - 2):
                return None
            spots.append(y * w + x)
        best, where = 0, None
        for d in range(-reach, reach + 1):
            dark = sorted(max(lines[s + (d - 1) * step], lines[s + d * step], lines[s + (d + 1) * step]) for s in spots)[2]
            if dark > best or dark == best and where is not None and abs(d) < abs(where):
                best, where = dark, d
        return where if best >= DARKER else None

    def line(self, view: list[float], at: float, upright: bool, reach: int) -> list[tuple[Point, Point]]:
        found = []
        for k in range(PIECES):
            along = (k + 0.5) / PIECES
            u, v = (at, along) if upright else (along, at)
            d = self._shift(view, u, v, upright, reach)
            if d is not None:
                x, y = see(view, u, v)
                found.append(((u, v), (x + d, y) if upright else (x, y + d)))
        return found

    def fit(self, corners: list[Point], columns: int, rows: int) -> tuple[float, list[float]]:
        """(share of the lines that is really there, view), from a rough guess of the four corners."""
        view = _fit(list(zip(CORNERS, corners, strict=True)))
        cell = min(abs(corners[1][0] - corners[0][0]) / columns, abs(corners[3][1] - corners[0][1]) / rows)
        share = 0.0
        for part in (0.42, 0.42, 0.3, 0.2, 0.12, 0.08, 0.05, 0.05):
            reach = max(3, round(cell * part))
            pairs = [p for i in range(columns + 1) for p in self.line(view, i / columns, True, reach)]
            pairs += [p for j in range(rows + 1) for p in self.line(view, j / rows, False, reach)]
            share = len(pairs) / ((columns + rows + 2) * PIECES)
            if share < 0.5:
                return 0.0, view
            view = _fit(pairs)
            # Once more without what is far off: a word or a cross is dark too.
            near = [(a, b) for a, b in pairs if abs(see(view, *a)[0] - b[0]) + abs(see(view, *a)[1] - b[1]) < max(3, reach / 2)]
            if len(near) >= len(pairs) / 2:
                view = _fit(near)
        return share, view

    def grow(self, view: list[float], columns: int, rows: int) -> tuple[list[float], int, int]:
        """Moves each edge outwards for as long as there is one more row or column of boxes."""
        left, top, right, bottom = 0, 0, columns, rows

        def there(at: int, upright: bool, before: bool) -> bool:
            """A line there, and the lines across it go on up to it. Otherwise it is the frame, or the line of the header."""
            count, others, first, last = (columns, rows, top, bottom) if upright else (rows, columns, left, right)
            size = abs(see(view, 1, 0)[0] - see(view, 0, 0)[0]) / columns, abs(see(view, 0, 1)[1] - see(view, 0, 0)[1]) / rows
            reach = max(3, round(min(size) * 0.08))
            spots = [first + (k + 0.5) * (last - first) / PIECES for k in range(PIECES)]
            line = [self._shift(view, *((at / count, o / others) if upright else (o / others, at / count)), upright, reach) for o in spots]
            middle = (at + (0.5 if before else -0.5)) / count
            across = [self._shift(view, *((middle, o / others) if upright else (o / others, middle)), not upright, reach)
                      for o in range(first, last + 1)]
            return sum(d is not None for d in line) >= 0.8 * PIECES and sum(d is not None for d in across) >= len(across) - 1

        while True:
            was = left, top, right, bottom
            right += right - left < COLUMNS and there(right + 1, True, False)
            left -= right - left < COLUMNS and there(left - 1, True, True)
            bottom += bottom - top < 7 and there(bottom + 1, False, False)
            top -= bottom - top < 7 and there(top - 1, False, True)
            if was == (left, top, right, bottom):
                break
            # What is further out is found better from a larger piece.
            corners = [see(view, (left + u * (right - left)) / columns, (top + v * (bottom - top)) / rows) for u, v in CORNERS]
            columns, rows = right - left, bottom - top
            left, top, right, bottom = 0, 0, columns, rows
            view = self.fit(corners, columns, rows)[1]
        return view, columns, rows


CORNERS = [(0, 0), (1, 0), (1, 1), (0, 1)]
ENOUGH = 0.85                   # of all pieces of all lines have to be there


def find(grey: Grey) -> tuple[list[float], int]:
    """(view, number of rows). Starts from a few boxes somewhere in the photo and lets them grow to the whole table."""
    search = _Search(grey)
    best: tuple[float, list[float], int] = (0.0, [], 0)
    for part in (0.11, 0.095, 0.125, 0.08, 0.14, 0.068):            # a day's width, as a share of the photo's
        for shape in (0.85, 0.65, 1.1):                             # and its height, as a share of that
            wide = part * grey.width
            high = shape * wide
            for x, y in ((0.5, 0.55), (0.4, 0.45), (0.6, 0.45), (0.4, 0.65), (0.6, 0.65)):
                x, y = x * grey.width - 1.5 * wide, y * grey.height - high
                try:
                    share, view = search.fit([(x + 3 * wide * u, y + 2 * high * v) for u, v in CORNERS], 3, 2)
                    if share < ENOUGH:
                        continue
                    view, columns, rows = search.grow(view, 3, 2)
                    if columns != COLUMNS or not 4 <= rows <= 6:
                        continue
                    share, view = search.fit([see(view, *c) for c in CORNERS], columns, rows)
                except (NoTable, ZeroDivisionError, OverflowError):
                    continue
                if share > best[0]:
                    best = share, view, rows
                if share >= 0.95:
                    return view, rows
    if best[0] < ENOUGH:
        raise NoTable("the lines of the calendar were not found")
    return best[1], best[2]


# ---- cutting ----------------------------------------------------------------

EDGE = 0.012                    # of a box, kept around each picture


def _flat(view: list[float], grey: Grey, cell: tuple[int, int], rows: int) -> str:
    """For ffmpeg: the table seen straight from the front, with a little around it."""
    side, over = EDGE / COLUMNS, EDGE / rows
    # In the order of ffmpeg: upper left, upper right, lower left, lower right.
    corners = [see(view, *c) for c in ((-side, -over), (1 + side, -over), (-side, 1 + over), (1 + side, 1 + over))]
    at = ":".join(f"x{i}=W*{x / grey.width:.5f}:y{i}=H*{y / grey.height:.5f}" for i, (x, y) in enumerate(corners))
    wide, high = (round(n * (count + 2 * EDGE)) for n, count in zip(cell, (COLUMNS, rows), strict=True))
    return f"perspective={at}:sense=source,scale={wide}:{high}"


def cut(photo: Path, view: list[float], grey: Grey, rows: int) -> list[bytes]:
    """One PNG per day, row by row. The files in between are deleted again."""
    w, h = CELL
    wide, high = round(w * (1 + 2 * EDGE)), round(h * (1 + 2 * EDGE))
    count = COLUMNS * rows
    with tempfile.TemporaryDirectory(prefix="hearthbeat-") as folder:       # only its owner can read it
        _ffmpeg("-i", str(photo), "-frames:v", str(count), "-vf",
                f"{_flat(view, grey, CELL, rows)},loop={count - 1}:1:0,"
                f"crop={wide}:{high}:'mod(n,{COLUMNS})*{w}':'floor(n/{COLUMNS})*{h}'", str(Path(folder) / "%02d.png"))
        pictures = [p.read_bytes() for p in sorted(Path(folder).glob("*.png"))]
    if len(pictures) != count:
        raise NoTable("the photo could not be cut")
    return pictures


@dataclass(frozen=True)
class Colors:
    """The straight table in small, to look at the ink itself."""
    width: int
    pixels: bytes
    cell: tuple[int, int]

    def box(self, row: int, column: int) -> list[list[tuple[int, int, int]]]:
        w, h = self.cell
        x0, y0 = round((column + EDGE) * w), round((row + EDGE) * h)
        out = []
        for y in range(y0, y0 + h):
            line = self.pixels[3 * (y * self.width + x0):3 * (y * self.width + x0 + w)]
            out.append(list(zip(line[::3], line[1::3], line[2::3], strict=True)))
        return out


def colors(photo: Path, view: list[float], grey: Grey, rows: int, cell: tuple[int, int] = (120, 90)) -> Colors:
    data = _ffmpeg("-i", str(photo), "-frames:v", "1", "-vf", _flat(view, grey, cell, rows), "-pix_fmt", "rgb24", "-f", "rawvideo", "-")
    width = round(cell[0] * (COLUMNS + 2 * EDGE))
    if len(data) != 3 * width * round(cell[1] * (rows + 2 * EDGE)):
        raise NoTable("the photo could not be cut")
    return Colors(width, data, cell)


# ---- the ink itself ---------------------------------------------------------

@dataclass(frozen=True)
class Marks:
    frame: float                # how strong a box there is around the number, see drawn()
    on_the_line: bool           # something is written on the line to the box below


def marks(box: list[list[tuple[int, int, int]]]) -> Marks:
    """From the pixels, because a small model is not reliable about either. The color does not matter."""
    h, w = len(box), len(box[0])
    flat = sorted((sum(p), max(p) - min(p)) for line in box for p in line)
    paper, tint = flat[len(flat) // 2][0], sorted(c for _, c in flat)[len(flat) // 2]
    ink = [[(paper - sum(p) > 200) or (max(p) - min(p) - tint > 28 and sum(p) < paper) for p in line] for line in box]
    seen = [[False] * w for _ in range(h)]
    frame, low, lowest = 0.0, 0, 0

    def strong(at: Point) -> float:
        p = box[int(at[1])][int(at[0])]
        return max((paper - sum(p)) / 9, max(p) - min(p) - tint) / 50     # a color tells more than a shade of grey

    for y0 in range(h):
        for x0 in range(w):
            if not ink[y0][x0] or seen[y0][x0]:
                continue
            blob, todo = [], [(x0, y0)]
            seen[y0][x0] = True
            while todo:
                x, y = todo.pop()
                blob.append((x, y))
                for nx in (x - 1, x, x + 1):
                    for ny in (y - 1, y, y + 1):
                        if 0 <= nx < w and 0 <= ny < h and ink[ny][nx] and not seen[ny][nx]:
                            seen[ny][nx] = True
                            todo.append((nx, ny))
            left, right = min(x for x, _ in blob), max(x for x, _ in blob)
            top, bottom = min(y for _, y in blob), max(y for _, y in blob)
            wide, tall = (right - left + 1) / w, (bottom - top + 1) / h
            if len(blob) < 4 or wide > 0.45 and tall > 0.45:        # dirt, or the cross over a day that is over
                continue
            if 0.12 <= wide <= 0.4 and 0.14 <= tall <= 0.45 and (top < 0.2 * h or bottom > 0.8 * h):
                frame = max(frame, _around(blob, left, right, top, bottom, strong))
            if wide > 0.9 or tall > 0.9 or right < 0.03 * w or left > 0.97 * w or bottom < 0.36 * h:
                continue                                            # a printed line, a neighbour, or the number and what is next to it
            if top >= 0.78 * h:
                low, lowest = low + len(blob), max(lowest, bottom)
    return Marks(frame, low > 12 and lowest >= 0.96 * h)


def _around(blob: list[Point], left: float, right: float, top: float, bottom: float, strong: Callable[[Point], float]) -> float:
    """How strong a frame this is: 0 if it does not have ink on all four sides, or has much of itself in the middle."""
    wide, tall = right - left + 1, bottom - top + 1
    dx, dy = wide * 0.25, tall * 0.25
    frame = [(x, y) for x, y in blob if not (left + dx < x < right - dx and top + dy < y < bottom - dy)]
    sides = [len({y for x, y in blob if x < left + dx}) / tall, len({y for x, y in blob if x > right - dx}) / tall,
             len({x for x, y in blob if y < top + dy}) / wide, len({x for x, y in blob if y > bottom - dy}) / wide]
    if min(sides) < 0.75 or len(blob) - len(frame) > 0.14 * len(blob):
        return 0.0
    return sum(map(strong, frame)) / (2 * (wide + tall))


def drawn(frames: list[float]) -> list[bool]:
    """Which days have a box that somebody drew. Many calendars print a thin one around every number,
    so if some stand out clearly it is only those, and if there are many alike it is none."""
    some = sorted(f for f in frames if f > 1)
    gap, least = max(((b / a, b) for a, b in zip(some, some[1:], strict=False)), default=(0.0, 0.0))
    least = least if gap > 1.6 else 1.0
    found = [f > 1 and f >= least for f in frames]
    return found if sum(found) <= len(frames) / 5 else [False] * len(frames)
