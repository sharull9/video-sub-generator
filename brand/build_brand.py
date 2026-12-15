"""Regenerate the Subtitle Workbench brand files from the mark drawn below.

Run from the repository root with the app's Python (needs PySide6 and Windows fonts):
    python brand/build_brand.py
The wordmark is outlined into SVG paths, so the logos render the same on machines
that lack Segoe UI Variable.
"""

import struct
import sys
from pathlib import Path

from PySide6.QtCore import QByteArray, QBuffer, QIODevice, QPointF, Qt
from PySide6.QtGui import QFont, QFontDatabase, QFontMetricsF, QGuiApplication, QImage, QPainter, QPainterPath
from PySide6.QtSvg import QSvgRenderer

HERE = Path(__file__).resolve().parent

GRAPHITE = "#1c1d21"
INK = "#ededef"
MUTED = "#a3a4ab"
TRACK = "#40414a"
CUE = "#f2c94c"

# The mark: a screen holding two subtitle lines, the source in grey and its translation
# in yellow, above a timeline whose playhead marks how far the job has come.
MARK = f"""
  <rect width="64" height="64" rx="15" fill="{GRAPHITE}"/>
  <rect x="11.75" y="12.75" width="40.5" height="29.5" rx="6" fill="none" stroke="{INK}" stroke-width="3.5"/>
  <rect x="21" y="25.5" width="22" height="4" rx="2" fill="{MUTED}"/>
  <rect x="17" y="32" width="30" height="4" rx="2" fill="{CUE}"/>
  <path d="M12.5 51.5H51.5" stroke="{TRACK}" stroke-width="3" stroke-linecap="round"/>
  <path d="M12.5 51.5H31" stroke="{CUE}" stroke-width="3" stroke-linecap="round"/>
  <circle cx="31" cy="51.5" r="4.5" fill="{CUE}" stroke="{GRAPHITE}" stroke-width="2"/>"""


def number(value):
    text = f"{value:.2f}".rstrip("0").rstrip(".")
    return "0" if text == "-0" else text


def svg_path(path):
    parts, index = [], 0
    while index < path.elementCount():
        element = path.elementAt(index)
        if element.isMoveTo():
            parts.append(f"M{number(element.x)} {number(element.y)}")
        elif element.isLineTo():
            parts.append(f"L{number(element.x)} {number(element.y)}")
        else:
            first, second = path.elementAt(index + 1), path.elementAt(index + 2)
            parts.append(f"C{number(element.x)} {number(element.y)} {number(first.x)} {number(first.y)} "
                         f"{number(second.x)} {number(second.y)}")
            index += 2
        index += 1
    return "".join(parts) + "Z"


def wordmark(size):
    family = next((name for name in ("Segoe UI Variable Display", "Segoe UI") if name in QFontDatabase.families()), None)
    if not family:
        sys.exit("Segoe UI is needed to outline the wordmark.")
    font = QFont(family)
    font.setPixelSize(size)
    font.setWeight(QFont.Weight.DemiBold)
    font.setLetterSpacing(QFont.SpacingType.PercentageSpacing, 99)
    metrics = QFontMetricsF(font)
    path = QPainterPath()
    path.addText(QPointF(0, 0), font, "Subtitle Workbench")
    path.setFillRule(Qt.FillRule.WindingFill)
    return path, metrics.horizontalAdvance("Subtitle Workbench"), metrics.capHeight()


def lockup(ink):
    text, width, cap = wordmark(27)
    left, height = 80, 64
    baseline = (height + cap) / 2
    total = left + width + 2
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {number(total)} {height}" '
            f'width="{number(total)}" height="{height}" role="img" aria-label="Subtitle Workbench">{MARK}\n'
            f'  <path transform="translate({left} {number(baseline)})" fill="{ink}" d="{svg_path(text)}"/>\n</svg>\n')


def render(svg, size):
    image = QImage(size, size, QImage.Format.Format_ARGB32)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    QSvgRenderer(QByteArray(svg.encode())).render(painter)
    painter.end()
    return image


def png_bytes(image):
    data = QByteArray()
    buffer = QBuffer(data)
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    image.save(buffer, "PNG")
    return bytes(data)


def icon_file(svg, sizes=(16, 20, 24, 32, 40, 48, 64, 128, 256)):
    images = [png_bytes(render(svg, size)) for size in sizes]
    header = struct.pack("<HHH", 0, 1, len(images))
    offset = 6 + 16 * len(images)
    entries = b""
    for size, data in zip(sizes, images):
        entries += struct.pack("<BBBBHHII", size % 256, size % 256, 0, 0, 1, 32, len(data), offset)
        offset += len(data)
    return header + entries + b"".join(images)


def main():
    QGuiApplication(sys.argv[:1])
    mark = f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" width="64" height="64" role="img" ' \
           f'aria-label="Subtitle Workbench">{MARK}\n</svg>\n'
    files = {
        "mark.svg": mark,
        "logo.svg": lockup(INK),
        "logo-on-light.svg": lockup(GRAPHITE),
    }
    for name, text in files.items():
        (HERE / name).write_text(text, encoding="utf-8", newline="\n")
    (HERE / "mark-256.png").write_bytes(png_bytes(render(mark, 256)))
    (HERE / "app.ico").write_bytes(icon_file(mark))
    print("Wrote", ", ".join([*files, "mark-256.png", "app.ico"]))


if __name__ == "__main__":
    main()
