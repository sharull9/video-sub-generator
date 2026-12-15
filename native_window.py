"""Qt Widgets interface for the local Subtitle Workbench queue."""

import json
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QEvent, QPointF, QRect, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QIcon, QFontMetrics, QPainter, QPainterPath, QPen, QPixmap, QPolygonF
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QSplitter,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from jobs import MAX_PARALLEL
from providers import available_models
from theme import COLORS, STATUS_TONES, apply_theme, families, fluent_icon
from workflow import redact, save_json

BRAND = Path(__file__).resolve().parent / "brand"
PROVIDERS = {"claude": "Claude Code", "codex": "Codex", "opencode": "OpenCode", "t3code": "T3 Code", "custom": "Custom CLI"}
MODES = (
    ("AI checks only lines that look wrong", "review"),
    ("AI translates every line", "all"),
)
LANGUAGES = (
    ("English", "en"), ("Turkish", "tr"), ("Spanish", "es"), ("French", "fr"),
    ("German", "de"), ("Arabic", "ar"), ("Hindi", "hi"), ("Japanese", "ja"),
    ("Korean", "ko"), ("Chinese", "zh"),
)
LANGUAGE_NAMES = {code: name for name, code in LANGUAGES}
STATUSES = {
    "queued": "Queued", "running": "Running", "pausing": "Pausing",
    "paused": "Paused", "failed": "Needs attention", "complete": "Complete",
}
MEDIA_SUFFIXES = (".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v", ".ts", ".wav", ".mp3", ".flac", ".m4a")
MEDIA_FILTER = f"Video and audio ({' '.join('*' + suffix for suffix in MEDIA_SUFFIXES)});;All files (*)"
UI_ERRORS = (OSError, ValueError, KeyError, subprocess.TimeoutExpired)


# ── Small helpers ──────────────────────────────────────────────────────────────

def restyle(widget, **properties):
    """Set stylesheet properties and re-polish so the new selectors apply."""
    for name, value in properties.items():
        widget.setProperty(name, value)
    widget.style().unpolish(widget)
    widget.style().polish(widget)
    return widget


NOTE_EDGES = {"error": ("red_well", "red"), "hold": ("amber_well", "yellow_dim"), "ok": ("green_well", "green")}


def set_note(widget, kind):
    """Message strip with a coloured left edge. Set per widget: property selectors don't re-apply padding here."""
    fill, edge = NOTE_EDGES[kind]
    widget.setStyleSheet(f"background: {COLORS[fill]}; border-left: 3px solid {COLORS[edge]}; "
                         "border-top-right-radius: 6px; border-bottom-right-radius: 6px; padding: 9px 12px;")
    widget.setProperty("note", kind)


def dot_icon(color, size=16):
    pixmap = QPixmap(size * 2, size * 2)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(color))
    painter.drawEllipse(QRectF(size - 5, size - 3, 10, 10))  # 1 px low, like fluent_icon, to sit on the text's capitals
    painter.end()
    pixmap.setDevicePixelRatio(2)
    return QIcon(pixmap)


def label(text="", *, wrap=False, role=None):
    widget = QLabel(text)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setWordWrap(wrap)
    if role:
        widget.setProperty("role", role)
    return widget


class ElidedLabel(QLabel):
    """One line that ends in an ellipsis instead of clipping; the full text is in the tooltip."""

    def __init__(self, text="", *, role=None, mode=Qt.TextElideMode.ElideRight):
        super().__init__()
        self.full = ""
        self.mode = mode
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        if role:
            self.setProperty("role", role)
        self.setText(text)

    def setText(self, text):
        self.full = text
        self.setToolTip(text if text else "")
        self.fit()

    def text(self):
        return self.full

    def fit(self):
        width = max(0, self.contentsRect().width())
        shown = self.fontMetrics().elidedText(self.full, self.mode, width) if width else self.full
        super().setText(shown)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.fit()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange):
            self.fit()


class NavButton(QPushButton):
    """Left-column button laid out by hand, so its icon and text sit on fixed columns."""

    def __init__(self, text, action, icon=None):
        super().__init__()
        self.setProperty("variant", "nav")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(36)
        self.glyph = QLabel()
        self.glyph.setFixedSize(16, 16)
        self.glyph.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.caption = QLabel(text)
        for part in (self.glyph, self.caption):
            part.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            part.setStyleSheet("background: transparent;")
        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 0, 12, 0)
        layout.setSpacing(12)
        layout.addWidget(self.glyph)
        layout.addWidget(self.caption, 1)
        self.marker = QFrame(self, objectName="Indicator")
        self.marker.setGeometry(0, 9, 3, 18)
        self.marker.hide()
        self.toggled.connect(self.marker.setVisible)
        self.setAccessibleName(text)
        if icon:
            self.setIcon(fluent_icon(icon))
        self.clicked.connect(action)

    def setText(self, text):
        self.caption.setText(text)
        self.setAccessibleName(text)

    def text(self):
        return self.caption.text()

    def setIcon(self, icon):
        self.glyph.setPixmap(icon.pixmap(16, 16))

    def set_muted(self, muted):
        self.caption.setProperty("role", "muted" if muted else None)
        restyle(self.caption)


def short_error(text, lines=4, width=220):
    """A failure in a few readable lines; the window shows the rest in the tooltip and Activity."""
    kept = [line if len(line) <= width else line[:width - 1] + "…" for line in text.strip().splitlines() if line.strip()]
    return "\n".join(kept[:lines] + (["…"] if len(kept) > lines else []))


def button(text, action, variant=None, icon=None):
    widget = QPushButton(text)
    if icon:
        widget.setIcon(fluent_icon(icon, COLORS["yellow_ink"] if variant == "primary" else COLORS["text"], gap=6))
        widget.setIconSize(QSize(22, 16))
    widget.setCursor(Qt.CursorShape.PointingHandCursor)
    if variant:
        widget.setProperty("variant", variant)
    widget.clicked.connect(action)
    return widget


def row(*widgets, spacing=8):
    layout = QHBoxLayout()
    layout.setSpacing(spacing)
    for widget in widgets:
        layout.addWidget(widget)
    return layout


def rule():
    line = QFrame()
    line.setProperty("role", "rule")
    return line


def scroll(widget):
    area = QScrollArea()
    area.setWidgetResizable(True)
    area.setFrameShape(QFrame.Shape.NoFrame)
    area.setWidget(widget)
    return area


def select(items):
    widget = QComboBox()
    for name, value in items:
        widget.addItem(name, value)
    return widget


def duration(seconds):
    """Media length as m:ss, or h:mm:ss past an hour."""
    hours, rest = divmod(round(seconds), 3600)
    minutes, seconds = divmod(rest, 60)
    return f"{hours}:{minutes:02}:{seconds:02}" if hours else f"{minutes:02}:{seconds:02}"


def timecode(ms):
    """SRT timecode, the format subtitlers read every day."""
    hours, rest = divmod(int(ms), 3_600_000)
    minutes, rest = divmod(rest, 60_000)
    seconds, millis = divmod(rest, 1000)
    return f"{hours:02}:{minutes:02}:{seconds:02},{millis:03}"


def relative_time(timestamp):
    delta = time.time() - timestamp
    if delta < 60:
        return "just now"
    if delta < 3600:
        return f"{int(delta // 60)} min ago"
    if delta < 86400:
        return f"{int(delta // 3600)} h ago"
    if delta < 7 * 86400:
        days = int(delta // 86400)
        return "yesterday" if days == 1 else f"{days} days ago"
    return f"{datetime.fromtimestamp(timestamp):%d %b %Y}"


def spoken_name(job):
    """The spoken language, marked as detected when the user chose auto-detect."""
    if job["source"] == "auto" and job.get("spoken"):
        return f"{language_name(job['spoken'])} (detected)"
    return language_name(job["source"])


def language_name(code):
    return "Auto-detect" if code == "auto" else LANGUAGE_NAMES.get(code, code.upper())


def media_in(folder, recursive):
    pattern = "**/*" if recursive else "*"
    return sorted(path for path in Path(folder).glob(pattern) if path.is_file() and path.suffix.lower() in MEDIA_SUFFIXES)


def wrap_text(text, metrics, width):
    lines, current = [], ""
    for word in text.split():
        trial = f"{current} {word}".strip()
        if current and metrics.horizontalAdvance(trial) > width:
            lines.append(current)
            current = word
        else:
            current = trial
    if current:
        lines.append(current)
    return lines


# ── Form pieces kept from the original window ─────────────────────────────────

class LanguageField(QWidget):
    def __init__(self, items):
        super().__init__()
        self.choice = select([*items, ("Other…", "other")])
        self.code = QLineEdit(placeholderText="Language code, e.g. pt-br", accessibleName="Language code")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        layout.addWidget(self.choice)
        layout.addWidget(self.code)
        self.setFocusProxy(self.choice)
        self.code.hide()
        self.choice.currentIndexChanged.connect(lambda: self.code.setVisible(self.choice.currentData() == "other"))

    def value(self):
        choice = self.choice.currentData()
        if choice == "other":
            code = self.code.text().strip()
            if not code:
                raise ValueError("Enter a language code for Other.")
            return code
        return choice


class ModelPicker(QComboBox):
    """Dropdown of the models the selected CLI reports. The CLI's own default comes first."""

    def __init__(self, catalog):
        super().__init__()
        self.catalog = catalog
        self.provider = ""
        self.setEditable(False)
        self.setToolTip("Models reported by the selected CLI. CLI default uses the model set in that CLI.")

    def set_provider(self, provider, selected=""):
        self.provider = provider
        self.setEnabled(bool(provider))
        self.blockSignals(True)
        self.clear()
        self.addItem("CLI default", "")
        for model, name in self.catalog(provider):
            self.addItem(name, model)
            self.setItemData(self.count() - 1, model, Qt.ItemDataRole.ToolTipRole)
        if selected and self.findData(selected) < 0:
            # A model saved earlier that the CLI no longer lists stays selectable rather than being dropped.
            self.addItem(f"{selected} (not listed)", selected)
        self.setCurrentIndex(max(0, self.findData(selected)))
        self.blockSignals(False)

    def value(self):
        return self.currentData() or ""

    def showPopup(self):
        # The Codex and OpenCode lists load in the background; refresh in case they arrived after opening.
        self.set_provider(self.provider, self.value())
        super().showPopup()


class TranslationOptions(QWidget):
    def __init__(self, availability, values, catalog, *, primary=False):
        super().__init__()
        providers = [(name if availability[key] else f"{name} (not installed)", key) for key, name in PROVIDERS.items()]
        self.provider = select(providers)
        self.fallback = select([("None", ""), *providers])
        self.model = ModelPicker(catalog)
        self.fallback_model = ModelPicker(catalog)
        default = next((key for key, available in availability.items() if available), "claude")
        self.provider.setCurrentIndex(max(0, self.provider.findData(values.get("provider") or default)))
        self.fallback.setCurrentIndex(max(0, self.fallback.findData(values.get("fallback", ""))))
        self.model.set_provider(self.provider.currentData(), values.get("model") or "")
        self.fallback_model.set_provider(self.fallback.currentData(), values.get("fallback_model") or "")
        self.provider.currentIndexChanged.connect(lambda: self.model.set_provider(self.provider.currentData()))
        self.fallback.currentIndexChanged.connect(lambda: self.fallback_model.set_provider(self.fallback.currentData()))
        form = QFormLayout(self)
        form.setContentsMargins(0, 0, 0, 0)
        form.setVerticalSpacing(10)
        if primary:
            form.addRow("Translator", self.provider)
        form.addRow("Model", self.model)
        form.addRow("Fallback translator", self.fallback)
        form.addRow("Fallback model", self.fallback_model)

    def values(self):
        return {
            "provider": self.provider.currentData(), "model": self.model.value(),
            "fallback": self.fallback.currentData(), "fallback_model": self.fallback_model.value(),
        }


# ── Painted widgets ────────────────────────────────────────────────────────────

class Timeline(QWidget):
    """The job's stages drawn as an edit timeline, with a playhead at the current position."""

    def __init__(self, display):
        super().__init__()
        self.display = display
        self.state = ((), 0, 0.0, "queued")
        self.setMinimumHeight(64)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setAccessibleName("Job stages")

    def set_state(self, steps, stage, status, done, total):
        keys = [key for key, _ in steps]
        if status == "complete":
            position, fraction = len(steps), 0.0
        else:
            position = keys.index(stage) if stage in keys else 0
            fraction = min(1.0, done / total) if total > 1 else 0.0
        state = (tuple(steps), position, fraction, status)
        if state != self.state:
            self.state = state
            current = steps[min(position, len(steps) - 1)][1]
            self.setAccessibleDescription("All stages finished" if status == "complete" else f"Current stage: {current}")
            self.update()

    def paintEvent(self, _event):
        steps, position, fraction, status = self.state
        if not steps:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        colors = {key: QColor(value) for key, value in COLORS.items()}
        colors["well"] = colors["line"]
        head = {"failed": colors["red"], "paused": colors["yellow_dim"], "pausing": colors["yellow_dim"]}.get(status, colors["yellow"])
        gap, top, height = 6, 14, 4
        width = (self.width() - gap * (len(steps) - 1)) / len(steps)
        caption = QFont(self.font())
        caption.setPointSizeF(9)
        strong = QFont(caption)
        strong.setWeight(QFont.Weight.DemiBold)
        playhead_x = None
        for index, (_, title) in enumerate(steps):
            left = index * (width + gap)
            track = QRectF(left, top, width, height)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(colors["well"])
            painter.drawRoundedRect(track, 2, 2)
            if status == "complete" or index < position:
                painter.setBrush(colors["green"] if status == "complete" else colors["done"])
                painter.drawRoundedRect(track, 2, 2)
            elif index == position:
                if fraction > 0:
                    painter.setBrush(head)
                    painter.drawRoundedRect(QRectF(left, top, max(4.0, width * fraction), height), 2, 2)
                playhead_x = left + width * fraction
            current = index == position and status != "complete"
            painter.setFont(strong if current else caption)
            painter.setPen(colors["text"] if current else colors["muted"] if index < position or status == "complete" else colors["faint"])
            metrics = QFontMetrics(painter.font())
            painter.drawText(QRectF(left, top + height + 9, width, metrics.height() + 2),
                             Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop,
                             metrics.elidedText(title, Qt.TextElideMode.ElideRight, int(width)))
        if playhead_x is not None:
            x = max(1.0, min(playhead_x, self.width() - 1.0))
            painter.setPen(QPen(head, 2))
            painter.drawLine(QPointF(x, top - 5), QPointF(x, top + height + 5))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(head)
            painter.drawPolygon(QPolygonF([QPointF(x - 5, 2), QPointF(x + 5, 2), QPointF(x, top - 4)]))


class ScreenView(QWidget):
    """A frame from the video with the cue drawn on it the way a viewer will see it."""

    def __init__(self):
        super().__init__()
        self.image = QPixmap()
        self.message = ""
        self.source = ""
        self.translation = None
        self.setMinimumHeight(240)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def set_picture(self, contents, message):
        self.image = QPixmap()
        if contents:
            self.image.loadFromData(contents)
        self.message = message
        self.update()

    def set_lines(self, source, translation):
        self.source, self.translation = source, translation
        self.update()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        height = min(470, max(240, round(self.width() * 9 / 16)))
        if self.height() != height:
            self.setFixedHeight(height)

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform)
        frame = QPainterPath()
        frame.addRoundedRect(QRectF(self.rect()), 8, 8)
        painter.setClipPath(frame)
        painter.fillRect(self.rect(), QColor(COLORS["screen"]))
        area = self.rect()
        if not self.image.isNull():
            size = self.image.size().scaled(area.size(), Qt.AspectRatioMode.KeepAspectRatio)
            target = QRect(0, 0, size.width(), size.height())
            target.moveCenter(area.center())
            painter.drawPixmap(target, self.image)
        else:
            width = min(area.width(), int(area.height() * 16 / 9))
            target = QRect(0, 0, width, area.height())
            target.moveCenter(area.center())
            painter.setPen(QColor(COLORS["faint"]))
            painter.drawText(area.adjusted(16, 0, -16, -area.height() // 3), Qt.AlignmentFlag.AlignCenter, self.message)

        pixel = max(13, int(target.height() * 0.055))
        lines = []
        for text, color, scale in ((self.source, "#ffffff", 0.86 if self.translation else 1.0), (self.translation, COLORS["yellow"], 1.0)):
            if not text:
                continue
            font = QFont("Segoe UI")
            font.setPixelSize(max(12, int(pixel * scale)))
            font.setWeight(QFont.Weight.DemiBold)
            metrics = QFontMetrics(font)
            lines.extend((line, color, font, metrics) for line in wrap_text(text, metrics, target.width() * 0.86))
        y = target.bottom() - target.height() * 0.06
        for line, color, font, metrics in reversed(lines):
            path = QPainterPath()
            path.addText(target.center().x() - metrics.horizontalAdvance(line) / 2, y, font, line)
            painter.strokePath(path, QPen(QColor(0, 0, 0, 235), max(2.5, font.pixelSize() * 0.16),
                                          Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
            painter.fillPath(path, QColor(color))
            y -= metrics.lineSpacing() * 1.02


class Thumbnail(QLabel):
    def __init__(self):
        super().__init__()
        self.image = QPixmap()
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setFixedHeight(84)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setStyleSheet(f"background: {COLORS['screen']}; color: {COLORS['faint']}; font-size: 9pt; border-radius: 6px;")

    def set_image(self, contents, message):
        self.image = QPixmap()
        if contents and self.image.loadFromData(contents):
            self.fit()
        else:
            self.setPixmap(QPixmap())
            self.setText(message)

    def fit(self):
        self.setPixmap(self.image.scaled(self.contentsRect().size(), Qt.AspectRatioMode.KeepAspectRatio,
                                         Qt.TransformationMode.SmoothTransformation))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if not self.image.isNull():
            self.fit()


# ── Queue rail ─────────────────────────────────────────────────────────────────

WORKING = {"running", "pausing"}
SETTLEABLE = {"complete", "failed", "paused"}


def series_and_episode(job):
    """Split a job into its folder (the series) and the episode name, like T3's project and thread title."""
    folder = Path(job["video"]).parent.name
    title = job["title"]
    if folder and title.lower().startswith(folder.lower()):
        rest = title[len(folder):].lstrip(" -–—_.")
        if rest:
            title = rest
    return folder, title


class QueueRow(QWidget):
    """Three lines, like a T3 Code thread: language chip, series and age; the episode; status and detail.

    Hovering shows one quick action on the right: settle a finished job, or bring a settled one back.
    """

    def __init__(self, job, selected=False, on_settle=None):
        super().__init__()
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        status = job["status"]
        folder, episode = series_and_episode(job)
        spoken = job.get("spoken") or job["source"]
        source = "AUTO" if spoken == "auto" else spoken.upper()
        chip = label(f"{source} → {job['target'].upper()}" if job["target"] else f"{source} only")
        chip.setObjectName("Chip")
        chip.setFixedHeight(17)
        chip.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        series = ElidedLabel(folder, role="faint")
        age = label(relative_time(job["settled"] or job["updated"] or job["created"]), role="faint")
        top = row(chip, series, age, spacing=6)
        top.setStretch(1, 1)
        title = ElidedLabel(episode, mode=Qt.TextElideMode.ElideMiddle)
        title.setObjectName("QueueTitle")
        word = label(STATUSES.get(status, status))
        word.setProperty("status", STATUS_TONES.get(status, "muted"))
        word.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Preferred)
        active = status in WORKING or status == "queued"
        detail = ElidedLabel(job["detail"] if active or status == "failed" else "", role="faint")
        self.action = None
        bottom = row(word, detail, spacing=8)
        bottom.setStretch(1, 1)
        if on_settle and (job["settled"] or status in SETTLEABLE):
            settled = bool(job["settled"])
            self.action = QToolButton(objectName="RowAction", autoRaise=True)
            self.action.setIcon(fluent_icon("undo" if settled else "check", COLORS["muted"], size=14))
            self.action.setToolTip("Move back to the queue" if settled else "Mark as settled")
            self.action.setAccessibleName(self.action.toolTip())
            self.action.setCursor(Qt.CursorShape.PointingHandCursor)
            self.action.setFixedSize(22, 18)
            self.action.clicked.connect(lambda: on_settle(job["id"], not settled))
            # Keep the slot's width when hidden, so the detail text does not jump on hover.
            policy = self.action.sizePolicy()
            policy.setRetainSizeWhenHidden(True)
            self.action.setSizePolicy(policy)
            self.action.hide()
            bottom.addWidget(self.action)
        text = QVBoxLayout()
        text.setSpacing(2)
        text.addLayout(top)
        text.addWidget(title)
        text.addLayout(bottom)
        if active or (status != "complete" and job["done"]):
            progress = QProgressBar(textVisible=False)
            progress.setRange(0, max(1, job["total"]))
            progress.setValue(min(job["done"], progress.maximum()))
            progress.setProperty("tone", {"failed": "red", "paused": "muted", "pausing": "muted", "queued": "muted"}.get(status, ""))
            text.addSpacing(3)
            text.addWidget(progress)
        indicator = QFrame(objectName="Indicator")
        indicator.setFixedSize(3, 18)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 8, 8, 8)
        layout.setSpacing(9)
        if selected:
            layout.addWidget(indicator, alignment=Qt.AlignmentFlag.AlignVCenter)
        else:
            layout.setContentsMargins(12, 8, 8, 8)
            indicator.hide()
        layout.addLayout(text, 1)

    def enterEvent(self, event):
        if self.action:
            self.action.show()
        super().enterEvent(event)

    def leaveEvent(self, event):
        if self.action:
            self.action.hide()
        super().leaveEvent(event)


class SearchField(QFrame):
    """Rail search laid out like NavButton, so its glyph and text share the icon and label columns."""

    def __init__(self, placeholder):
        super().__init__(objectName="RailSearch")
        self.setFixedHeight(34)
        self.setCursor(Qt.CursorShape.IBeamCursor)
        glyph = QLabel()
        glyph.setFixedSize(16, 16)
        glyph.setPixmap(fluent_icon("search", COLORS["muted"]).pixmap(16, 16))
        glyph.setStyleSheet("background: transparent;")
        self.edit = QLineEdit(placeholderText=placeholder, accessibleName=placeholder, objectName="RailSearchEdit")
        self.edit.setClearButtonEnabled(True)
        self.edit.installEventFilter(self)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 0, 6, 0)
        # QLineEdit insets its text 3 px, so a 9 px gap puts the text on the rail's x=48 label column.
        layout.setSpacing(9)
        layout.addWidget(glyph)
        layout.addWidget(self.edit, 1)

    def mousePressEvent(self, event):
        self.edit.setFocus()
        super().mousePressEvent(event)

    def eventFilter(self, watched, event):
        if event.type() in (QEvent.Type.FocusIn, QEvent.Type.FocusOut):
            restyle(self, focus="true" if event.type() == QEvent.Type.FocusIn else "false")
        elif event.type() == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Escape:
            self.edit.clear()
            self.edit.clearFocus()
            return True
        return super().eventFilter(watched, event)


class SectionHeader(QPushButton):
    """A rail section title with a count and a chevron, like T3's Working and Settled rows."""

    def __init__(self, text, action):
        super().__init__()
        self.setProperty("variant", "section")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(30)
        self.caption = label(text, role="muted")
        self.count = label(role="faint")
        self.chevron = QLabel()
        self.chevron.setFixedSize(14, 14)
        for part in (self.caption, self.count, self.chevron):
            part.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            part.setStyleSheet("background: transparent;")
        layout = QHBoxLayout(self)
        # Caption on the rail's x=20 edge: 8 px inset from the rail plus 12 px padding.
        layout.setContentsMargins(12, 0, 12, 0)
        layout.setSpacing(8)
        layout.addWidget(self.caption, 1)
        layout.addWidget(self.count)
        layout.addWidget(self.chevron)
        self.clicked.connect(action)

    def set_state(self, count, open_):
        self.count.setText(f"{count:,}")
        self.chevron.setPixmap(fluent_icon("chevron_down" if open_ else "chevron_right", COLORS["faint"], size=12).pixmap(12, 12))
        self.setAccessibleName(f"{self.caption.text()}, {count}")


# ── Tabs ───────────────────────────────────────────────────────────────────────

class CueReview(QWidget):
    frame_ready = Signal(int, str, bytes, str)

    def __init__(self, jobs, executor):
        super().__init__()
        self.jobs = jobs
        self.executor = executor
        self.job_id = None
        self.cue_id = None
        self.request = 0
        self.pending = []
        self.frame_ready.connect(self.show_frame)
        self.debounce = QTimer(self, singleShot=True, interval=280)
        self.debounce.timeout.connect(self.load)

        self.number = QSpinBox(minimum=1, maximum=1, accessibleName="Cue number")
        self.number.setFixedWidth(84)
        self.number.valueChanged.connect(lambda: self.debounce.start())
        cue_label = label("Cue", role="muted")
        cue_label.setBuddy(self.number)
        self.previous = button("", lambda: self.number.setValue(self.number.value() - 1), icon="previous")
        self.next = button("", lambda: self.number.setValue(self.number.value() + 1), icon="next")
        self.previous.setToolTip("Previous cue")
        self.next.setToolTip("Next cue")
        self.previous.setAccessibleName("Previous cue")
        self.next.setAccessibleName("Next cue")
        self.span = label(role="timecode")
        controls = row(cue_label, self.number, self.previous, self.next)
        controls.addSpacing(10)
        controls.addWidget(self.span)
        controls.addStretch(1)

        self.status = label(wrap=True)
        self.status.hide()
        self.screen = ScreenView()

        strip = QHBoxLayout()
        strip.setSpacing(8)
        self.thumbs = {}
        for slot in ("before", "during", "after"):
            column = QVBoxLayout()
            column.setSpacing(4)
            caption = label(role="faint")
            frame = Thumbnail()
            column.addWidget(frame)
            column.addWidget(caption)
            strip.addLayout(column, 1)
            self.thumbs[slot] = caption, frame

        self.context = label(wrap=True)
        self.context.setTextFormat(Qt.TextFormat.RichText)
        self.context.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.context.setAlignment(Qt.AlignmentFlag.AlignTop)
        source_column = QVBoxLayout()
        source_column.setSpacing(6)
        source_column.addWidget(label("Source line and its neighbours", role="faint"))
        source_column.addWidget(self.context, 1)

        self.translation = QPlainTextEdit(accessibleName="Translation")
        self.translation.setProperty("role", "editor")
        self.translation.setFixedHeight(92)
        self.save_button = button("Save translation", self.save, "primary", "save")
        self.translation_hint = label(role="faint", wrap=True)
        self.editor = QWidget()
        edit = QVBoxLayout(self.editor)
        edit.setContentsMargins(0, 0, 0, 0)
        edit.setSpacing(6)
        edit.addWidget(label("Translation", role="faint"))
        edit.addWidget(self.translation)
        actions = row(self.translation_hint)
        actions.addWidget(self.save_button, alignment=Qt.AlignmentFlag.AlignRight)
        edit.addLayout(actions)

        words = QHBoxLayout()
        words.setSpacing(24)
        words.addLayout(source_column, 1)
        words.addWidget(self.editor, 1)

        self.content = QWidget()
        details = QVBoxLayout(self.content)
        details.setContentsMargins(0, 0, 0, 0)
        details.setSpacing(12)
        details.addWidget(self.screen)
        details.addLayout(strip)
        details.addLayout(words)

        self.empty = label("Cues appear here once Whisper finishes the transcript.", role="muted", wrap=True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 16, 0, 8)
        layout.setSpacing(12)
        layout.addLayout(controls)
        layout.addWidget(self.status)
        layout.addWidget(self.content)
        layout.addWidget(self.empty)
        layout.addStretch(1)
        self.content.hide()

    def show_job(self, job):
        if self.job_id != job["id"]:
            self.job_id = job["id"]
            self.cue_id = None
            self.request += 1
            for future in self.pending:
                future.cancel()
            self.pending.clear()
            self.number.blockSignals(True)
            self.number.setValue(1)
            self.number.blockSignals(False)
            self.content.hide()
            self.span.clear()
            self.set_status("")
        self.number.setMaximum(max(1, job["cues"]))
        self.empty.setVisible(not job["cues"])
        self.previous.setEnabled(self.number.value() > 1)
        self.next.setEnabled(self.number.value() < job["cues"])

    def load(self):
        if self.job_id is None:
            return
        try:
            cue = self.jobs.cue(self.job_id, self.number.value())
        except UI_ERRORS as exc:
            self.set_status(redact(exc), error=True)
            return
        self.cue_id = cue["id"]
        self.request += 1
        for future in self.pending:
            future.cancel()
        self.pending.clear()
        self.set_status("")
        self.previous.setEnabled(self.number.value() > 1)
        self.next.setEnabled(self.number.value() < self.number.maximum())
        self.span.setText(f"{timecode(cue['start_ms'])}  →  {timecode(cue['end_ms'])}")

        def line(entry, colour):
            text = (entry["text"] if entry else "").replace("&", "&amp;").replace("<", "&lt;")
            return f'<p style="color:{colour}; margin:0 0 8px 0;">{text}</p>' if text else ""

        self.context.setText(
            line(cue["before"], COLORS["faint"]) + line(cue, COLORS["text"]).replace("<p ", '<p style="font-size:12pt;" ', 1)
            .replace('style="font-size:12pt;" style="', 'style="font-size:12pt; ') + line(cue["after"], COLORS["faint"])
        )
        has_translation = cue["translated"] is not None
        self.editor.setVisible(has_translation)
        self.translation.setPlainText(cue["translated"] or "")
        self.translation.setReadOnly(not cue["editable"])
        self.save_button.setVisible(cue["editable"])
        self.translation_hint.setText("" if cue["editable"] else "Editing opens when the job is complete.")
        self.screen.set_lines(cue["text"], cue["translated"])
        self.screen.set_picture(b"", "Loading the frame…")
        self.content.show()
        names = {"before": "2.5 s before", "during": "During the line", "after": "2.5 s after"}
        for slot, stamp in cue["frames"].items():
            caption, frame = self.thumbs[slot]
            caption.setText(f"{names[slot]}   {timecode(stamp)}")
            frame.set_image(b"", "Loading…")
            self.pending.append(self.executor.submit(self.read_frame, self.job_id, self.request, slot, stamp))

    def read_frame(self, job_id, request, slot, stamp):
        try:
            contents = self.jobs.scene_frame(job_id, stamp)
        except UI_ERRORS as exc:
            self.frame_ready.emit(request, slot, b"", redact(exc))
        else:
            self.frame_ready.emit(request, slot, contents, f"No picture at {timecode(stamp)}")

    def show_frame(self, request, slot, contents, message):
        if request != self.request:
            return
        self.thumbs[slot][1].set_image(contents, "No picture")
        if slot == "during":
            self.screen.set_picture(contents, message)

    def save(self):
        try:
            cue = self.jobs.revise(self.job_id, self.cue_id, self.translation.toPlainText())
        except UI_ERRORS as exc:
            self.set_status(redact(exc), error=True)
        else:
            self.translation.setPlainText(cue["translated"])
            self.screen.set_lines(cue["text"], cue["translated"])
            self.set_status(f"Saved cue {cue['id']}. The translated SRT now has this wording.")

    def set_status(self, text, *, error=False):
        self.status.setText(text)
        self.status.setVisible(bool(text))
        set_note(self.status, "error" if error else "ok")


class OutputsView(QWidget):
    KINDS = (
        ("source", "Original subtitles", "Timed to the audio, in the spoken language.", "Save SRT…"),
        ("translated", "Translated subtitles", "The same timing with the translated text.", "Save SRT…"),
        ("alignment", "Timing comparison", "How burned-in text lines up with the audio timing.", "Save JSON…"),
    )

    def __init__(self, export):
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 8, 0, 8)
        layout.setSpacing(0)
        self.rows = {}
        for kind, name, description, action in self.KINDS:
            line = QHBoxLayout()
            line.setContentsMargins(0, 14, 0, 14)
            text = QVBoxLayout()
            text.setSpacing(2)
            title = label(name)
            note = label(description, role="muted", wrap=True)
            text.addWidget(title)
            text.addWidget(note)
            control = button(action, lambda checked=False, kind=kind: export(kind), icon="save")
            line.addLayout(text, 1)
            line.addWidget(control, alignment=Qt.AlignmentFlag.AlignVCenter)
            layout.addLayout(line)
            layout.addWidget(rule())
            self.rows[kind] = (note, description, control)
        self.info = label(wrap=True, role="muted")
        layout.addSpacing(14)
        layout.addWidget(self.info)
        layout.addStretch(1)

    def show_job(self, job):
        for kind, (note, description, control) in self.rows.items():
            ready = bool(job["alignment"] if kind == "alignment" else job["outputs"].get(kind))
            control.setEnabled(ready)
            if kind == "translated" and not job["target"]:
                note.setText("This job is a transcript only.")
            elif kind == "alignment" and not job["ocr"]:
                note.setText("Turn on reading burned-in subtitles to get a comparison.")
            else:
                note.setText(description if ready else f"{description} Not ready yet.")
        details = [f"{job['cues']:,} cues in the transcript." if job["cues"] else "Subtitles appear here as soon as each one is ready."]
        if reviewed := job.get("reviewed"):
            details.append(f"The AI checked {reviewed['flagged']:,} of {reviewed['total']:,} lines. "
                           "The others use the offline translation as drafted.")
        if alignment := job["alignment"]:
            details.append(f"{alignment['matched']} close matches across {job['ocr_cues']} burned-in lines; "
                           f"{alignment['over_2_seconds']} start more than 2 seconds apart.")
        if job.get("screen") and job["outputs"].get("translated"):
            count = job.get("screen_cues", 0)
            details.append(f"{count:,} on-screen texts, such as messages or letters, translated at the top of the screen."
                           if count else "No on-screen text that matters to the story was found.")
        if job["flags"]:
            details.append(f"{len(job['flags'])} name mentions need a look. The job report lists their cue numbers.")
        elif job["names_count"]:
            details.append(f"{job['names_count']} names from the glossary were kept as spelled.")
        if job["exported"]:
            details.append("Also saved next to the video as " + " and ".join(Path(path).name for path in job["exported"].values()) + ".")
        self.info.setText("\n".join(details))


class UsageView(QWidget):
    fields = (
        ("Input", "input_tokens"), ("Output", "output_tokens"),
        ("Cache reads", "cached_input_tokens"), ("Cache writes", "cache_creation_input_tokens"), ("Cost", "cost_usd"),
    )

    def __init__(self, export):
        super().__init__()
        self.previous = None
        self.summary = label(wrap=True, role="muted")
        self.table = QTableWidget(0, 9)
        self.table.setHorizontalHeaderLabels(["Translator", "Requests", "Failed", *(name for name, _ in self.fields), "Time"])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.horizontalHeader().setDefaultAlignment(Qt.AlignmentFlag.AlignLeft)
        self.table.verticalHeader().hide()
        self.table.setShowGrid(False)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setMaximumHeight(170)
        self.quota = QPlainTextEdit(readOnly=True, accessibleName="Reported quota")
        self.quota.setProperty("role", "log")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 16, 0, 8)
        layout.setSpacing(10)
        layout.addWidget(self.summary)
        layout.addWidget(self.table)
        layout.addWidget(label("Quota the translator reported", role="faint"))
        layout.addWidget(self.quota, 1)
        layout.addWidget(button("Save job report…", export), alignment=Qt.AlignmentFlag.AlignLeft)

    def show_job(self, job):
        usage = job["usage"]
        state = (job["id"], usage)
        if state == self.previous:
            return
        self.previous = state
        self.summary.setText(
            "Totals include every value the translator reported. A fraction shows how many requests reported it."
            if usage else "Usage appears after the first translation request finishes." if job["target"]
            else "This job only transcribes, so nothing is sent to a translator."
        )
        self.table.setRowCount(len(usage))
        quotas = []
        for index, (key, values) in enumerate(usage.items()):
            name = PROVIDERS.get(key, key)
            cells = [name, str(values["requests"]), str(values["failures"])]
            for _, field in self.fields:
                value = values.get(field)
                if value is None:
                    cells.append("—")
                    continue
                formatted = f"${value:.4f}" if field == "cost_usd" else f"{value:,}"
                reported = values["reported"][field]
                if reported != values["requests"]:
                    formatted += f" ({reported}/{values['requests']})"
                cells.append(formatted)
            cells.append(duration(values["seconds"]))
            for column, value in enumerate(cells):
                self.table.setItem(index, column, QTableWidgetItem(value))
            if "rate_limits" in values:
                quotas.append(f"{name}\n{json.dumps(values['rate_limits'], ensure_ascii=False, indent=2)}")
        self.quota.setPlainText("\n\n".join(quotas) or "No quota reported yet.")


class SettingsDialog(QDialog):
    """Default translator, how translation uses AI, and the lifetime work record."""

    def __init__(self, parent, jobs, availability, catalog):
        super().__init__(parent, windowTitle="Settings")
        self.jobs = jobs
        self.resize(620, 560)
        settings = jobs.settings()
        self.provider = select([("Ask each time", ""), *(
            (name if availability[key] else f"{name} (not installed)", key) for key, name in PROVIDERS.items()
        )])
        self.provider.setCurrentIndex(max(0, self.provider.findData(settings["provider"])))
        self.model = ModelPicker(catalog)
        self.model.set_provider(settings["provider"], settings["model"])
        self.provider.currentIndexChanged.connect(lambda: self.model.set_provider(self.provider.currentData()))
        self.mode = select(MODES)
        self.mode.setCurrentIndex(max(0, self.mode.findData(settings["mode"])))
        self.parallel = QSpinBox(minimum=1, maximum=MAX_PARALLEL, value=settings["parallel"], accessibleName="Videos at once")
        self.parallel.setFixedWidth(90)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 18)
        layout.setSpacing(12)
        layout.addWidget(label("Defaults for new jobs", role="heading"))
        form = QFormLayout()
        form.setVerticalSpacing(10)
        form.addRow("Translator", self.provider)
        form.addRow("Model", self.model)
        form.addRow("Translation", self.mode)
        form.addRow("Videos at once", self.parallel)
        layout.addLayout(form)
        layout.addWidget(label(
            "With T3 Code, each AI check runs as a thread you can watch in T3 Code. "
            "CLI default uses Claude Sonnet 5.5 there.", role="faint", wrap=True))
        layout.addWidget(label(
            "Videos at once overlap their slow steps: one video's AI translation runs while the next one transcribes. "
            "Whisper and reading burned-in text still take turns, because each already uses the whole GPU or CPU.",
            role="faint", wrap=True))

        layout.addSpacing(8)
        layout.addWidget(rule())
        layout.addWidget(label("Work record", role="heading"))
        self.since = label(role="faint")
        layout.addWidget(self.since)
        grid = QGridLayout()
        grid.setHorizontalSpacing(30)
        grid.setVerticalSpacing(12)
        self.stats = {}
        for index, (key, caption) in enumerate((
            ("complete", "Jobs finished"), ("media", "Media subtitled"), ("cues", "Lines transcribed"),
            ("translated", "Lines translated"), ("reviewed", "Lines the AI checked"), ("skipped", "Lines kept offline"),
            ("requests", "AI requests"), ("tokens", "Tokens reported"), ("cost", "Cost reported"),
        )):
            box = QVBoxLayout()
            box.setSpacing(1)
            box.addWidget(label(caption, role="fact-label"))
            value = label(role="fact")
            box.addWidget(value)
            grid.addLayout(box, index // 3, index % 3)
            self.stats[key] = value
        layout.addLayout(grid)
        self.cleared = label(role="faint", wrap=True)
        layout.addWidget(self.cleared)
        actions = row(button("Save totals as JSON…", parent.export_usage, icon="save"),
                      button("Clear finished jobs…", self.clear), button("Reset the record…", self.reset))
        actions.addStretch(1)
        layout.addLayout(actions)
        layout.addStretch(1)
        controls = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        controls.button(QDialogButtonBox.StandardButton.Save).setProperty("variant", "primary")
        controls.accepted.connect(self.save)
        controls.rejected.connect(self.reject)
        layout.addWidget(controls)
        self.show_record()

    def show_record(self):
        record = self.jobs.work_record()
        tokens = sum((values.get("input_tokens") or 0) + (values.get("output_tokens") or 0) for values in record["usage"].values())
        cost = sum(values.get("cost_usd") or 0 for values in record["usage"].values())
        hours = record["media_seconds"] / 3600
        values = {
            "complete": f"{record['complete']:,}", "media": f"{hours:,.1f} h" if hours >= 1 else duration(record["media_seconds"]),
            "cues": f"{record['cues']:,}", "translated": f"{record['translated_cues']:,}",
            "reviewed": f"{record['ai_reviewed']:,}", "skipped": f"{record['ai_skipped']:,}",
            "requests": f"{record['requests']:,}", "tokens": f"{tokens:,}" if tokens else "—", "cost": f"${cost:,.2f}" if cost else "—",
        }
        for key, value in values.items():
            self.stats[key].setText(value)
        self.since.setText(f"Since {datetime.fromtimestamp(record['since']):%d %b %Y}" if record["since"] else "No jobs yet")
        self.cleared.setText(f"Includes {record['cleared']} cleared jobs. Clearing removes job files, not these totals."
                             if record["cleared"] else "Clearing removes finished job files from the queue. These totals stay.")

    def clear(self):
        answer = QMessageBox.question(
            self, "Clear finished jobs",
            "Remove finished, failed, and paused jobs from the queue and delete their working files? "
            "Subtitles already saved next to your videos stay, and the work record keeps their totals.")
        if answer == QMessageBox.StandardButton.Yes:
            count = self.jobs.clear_finished()
            self.show_record()
            QMessageBox.information(self, "Clear finished jobs", f"Cleared {count} jobs.")

    def reset(self):
        answer = QMessageBox.question(self, "Reset the record", "Set every total in the work record back to zero? Jobs in the queue stay.")
        if answer == QMessageBox.StandardButton.Yes:
            self.jobs.reset_record()
            self.show_record()

    def save(self):
        try:
            self.jobs.save_settings({"provider": self.provider.currentData(), "model": self.model.value(),
                                     "mode": self.mode.currentData(), "parallel": self.parallel.value()})
        except UI_ERRORS as exc:
            QMessageBox.warning(self, "Settings", redact(exc))
            return
        self.accept()


# ── Pages ──────────────────────────────────────────────────────────────────────

class FileWell(QFrame):
    """Drop target and summary for the chosen media file."""

    dropped = Signal(str)

    def __init__(self):
        super().__init__(objectName="FileWell")
        self.setAcceptDrops(True)
        self.setMinimumHeight(128)

    def dragEnterEvent(self, event):
        urls = event.mimeData().urls()
        if urls and urls[0].isLocalFile():
            event.acceptProposedAction()
            restyle(self, drag="true")

    def dragLeaveEvent(self, _event):
        restyle(self, drag="false")

    def dropEvent(self, event):
        restyle(self, drag="false")
        self.dropped.emit(event.mimeData().urls()[0].toLocalFile())


class FilePicker(QWidget):
    """Checklist of the media files in a chosen folder. Every file starts checked.

    Unchecked files are remembered per folder, so toggling "Include subfolders" keeps the choices.
    """

    changed = Signal()
    VISIBLE_ROWS = 7
    ROW_HEIGHT = 28

    def __init__(self):
        super().__init__()
        self.root = None
        self.excluded = set()
        self.boxes = []
        self.count = label(role="faint")
        self.all = button("Select all", lambda: self.set_all(True), "text")
        self.none = button("Select none", lambda: self.set_all(False), "text")
        bar = row(self.count, spacing=2)
        bar.addStretch(1)
        bar.addWidget(self.all)
        bar.addWidget(self.none)
        self.rows = QWidget(objectName="FileRows")
        self.rows_layout = QVBoxLayout(self.rows)
        self.rows_layout.setContentsMargins(0, 0, 0, 0)
        self.rows_layout.setSpacing(0)
        self.area = scroll(self.rows)
        self.area.setObjectName("FileRowsArea")
        self.area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)
        layout.addLayout(bar)
        layout.addWidget(self.area)

    def show_files(self, root, files):
        if root != self.root:
            self.root, self.excluded = root, set()
        for box in self.boxes:
            # Detach now: deleteLater alone leaves the old rows in the layout until the event loop runs.
            self.rows_layout.removeWidget(box)
            box.setParent(None)
            box.deleteLater()
        self.boxes = []
        for file in files:
            box = QCheckBox(str(file.relative_to(root)))
            box.setProperty("path", str(file))
            box.setToolTip(str(file))
            box.setFixedHeight(self.ROW_HEIGHT)
            box.setChecked(str(file) not in self.excluded)
            box.toggled.connect(lambda checked, path=str(file): self.toggle(path, checked))
            self.rows_layout.addWidget(box)
            self.boxes.append(box)
        # Pin the content height so a long folder scrolls instead of squeezing the rows together.
        self.rows.setFixedHeight(len(files) * self.ROW_HEIGHT)
        self.area.setFixedHeight(min(len(files), self.VISIBLE_ROWS) * self.ROW_HEIGHT)
        self.area.verticalScrollBar().setValue(0)
        self.refresh()

    def toggle(self, path, checked):
        (self.excluded.discard if checked else self.excluded.add)(path)
        self.refresh()

    def set_all(self, checked):
        for box in self.boxes:
            box.setChecked(checked)

    def selected(self):
        return [Path(box.property("path")) for box in self.boxes if box.isChecked()]

    def refresh(self):
        chosen, total = len(self.selected()), len(self.boxes)
        self.count.setText(f"{chosen} of {total} selected")
        self.all.setEnabled(chosen < total)
        self.none.setEnabled(chosen > 0)
        self.changed.emit()


class Workbench(QMainWindow):
    def __init__(self, jobs, model_download, executor):
        super().__init__()
        self.jobs = jobs
        self.model_download = model_download
        self.system = jobs.system()
        self.fonts = families()
        self.model_catalogs = {
            provider: executor.submit(available_models, provider)
            for provider, available in self.system["providers"].items()
            if available and provider in {"codex", "opencode"}
        }
        self.job_id = None
        self.composing = False
        self.queue_rows = None
        self.activity_rows = None
        self.options = {"glossary": "", "translation_notes": "", "model": "", "fallback": "", "fallback_model": ""}
        self.setWindowTitle("Subtitle Workbench")
        screen = QApplication.primaryScreen().availableGeometry()
        self.resize(min(1320, screen.width() - 40), min(880, screen.height() - 60))
        self.setMinimumSize(860, 560)

        body = QSplitter()
        body.addWidget(self.rail())
        body.addWidget(self.main_area(executor))
        body.setChildrenCollapsible(False)
        body.setSizes([280, 1040])
        body.setStretchFactor(1, 1)
        body.setHandleWidth(0)

        root = QWidget(objectName="Base")
        layout = QVBoxLayout(root)
        layout.setContentsMargins(0, 8, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(body, 1)
        self.setCentralWidget(root)

        self.refresh()
        self.timer = QTimer(self, interval=1000)
        self.timer.timeout.connect(self.refresh)
        self.timer.start()

    # Layout ------------------------------------------------------------------

    def rail(self):
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 8, 0, 10)
        layout.setSpacing(4)
        mark = QLabel()
        mark.setPixmap(QIcon(str(BRAND / "mark.svg")).pixmap(28, 28))
        wordmark = label("Subtitle Workbench")
        wordmark.setObjectName("Wordmark")
        # The rail has two columns: icons on x=20..36 and labels at x=48 (nav inset 8 + button padding 12,
        # icon 16 + gap 12). The mark's glyph spans 18% to 82% of its tile, so a 28 px tile at x=14 puts
        # the visible glyph on the icon column, and a 6 px gap puts the wordmark on the label column.
        brand = row(mark, wordmark, spacing=6)
        brand.addStretch(1)
        brand.setContentsMargins(14, 4, 12, 12)
        layout.addLayout(brand)
        self.new_button = NavButton("New job", self.compose, "add")
        self.new_button.setCheckable(True)
        search_field = SearchField("Search jobs")
        self.search = search_field.edit
        self.search.textChanged.connect(lambda: self.refresh_queue(self.jobs.list(), force=True))
        nav = QVBoxLayout()
        nav.setContentsMargins(8, 0, 8, 0)
        nav.setSpacing(2)
        nav.addWidget(self.new_button)
        nav.addWidget(search_field)
        layout.addLayout(nav)
        layout.addSpacing(8)
        self.queue_caption = label("Queue", role="section")
        self.queue_caption.setContentsMargins(20, 0, 12, 4)
        layout.addWidget(self.queue_caption)
        self.showing_settled = False
        self.working_open = True
        self.queue = self.job_list("Queue", "Job queue")
        layout.addWidget(self.queue, 1)
        self.queue_empty = label("Jobs you start appear here, newest first.", role="faint", wrap=True)
        self.queue_empty.setContentsMargins(20, 0, 16, 0)
        layout.addWidget(self.queue_empty)
        layout.addStretch(0)
        sections = QVBoxLayout()
        sections.setContentsMargins(8, 6, 8, 0)
        sections.setSpacing(2)
        self.working_header = SectionHeader("Working", self.toggle_working)
        self.settled_header = SectionHeader("Settled", self.toggle_settled)
        sections.addWidget(self.working_header)
        layout.addLayout(sections)
        self.working = self.job_list("Working", "Jobs in progress")
        self.working.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        layout.addWidget(self.working)
        settled_row = QVBoxLayout()
        settled_row.setContentsMargins(8, 2, 8, 0)
        settled_row.addWidget(self.settled_header)
        layout.addLayout(settled_row)
        footer = QVBoxLayout()
        footer.setContentsMargins(8, 6, 8, 0)
        footer.setSpacing(2)
        self.tools = NavButton("", self.show_tools)
        self.tools.set_muted(True)
        footer.addWidget(self.tools)
        footer.addWidget(NavButton("Settings", self.open_settings, "settings"))
        layout.addLayout(footer)
        panel.setMinimumWidth(260)
        return panel

    def main_area(self, executor):
        area = QFrame(objectName="Sheet")
        layout = QVBoxLayout(area)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        strip_holder = QVBoxLayout()
        strip_holder.setContentsMargins(24, 16, 24, 0)
        strip_holder.addWidget(self.setup_strip())
        layout.addLayout(strip_holder)
        self.pages = QStackedWidget()
        self.pages.addWidget(scroll(self.new_job_page()))
        self.pages.addWidget(self.job_page(executor))
        layout.addWidget(self.pages, 1)
        return area

    def setup_strip(self):
        self.strip = QWidget(objectName="SetupStrip")
        layout = QHBoxLayout(self.strip)
        layout.setContentsMargins(16, 10, 12, 10)
        layout.setSpacing(8)
        text = QVBoxLayout()
        text.setSpacing(6)
        self.strip_text = label(wrap=True)
        self.model_progress = QProgressBar(textVisible=False, accessibleName="Model download progress")
        self.model_progress.setProperty("role", "download")
        text.addWidget(self.strip_text)
        text.addWidget(self.model_progress)
        layout.addLayout(text, 1)
        self.model_get = button("Download model", self.download_model, "primary", "download")
        self.model_import = button("Use a file I already have…", self.import_model)
        layout.addWidget(self.model_import)
        layout.addWidget(self.model_get)
        return self.strip

    def new_job_page(self):
        page = QWidget()
        outer = QHBoxLayout(page)
        outer.setContentsMargins(40, 28, 40, 28)
        column = QVBoxLayout()
        column.setSpacing(16)
        column.addWidget(label("New job", role="display"))
        column.addWidget(label("Whisper transcribes the audio on this PC. If you choose a target language, "
                               "the translator CLI you pick receives the transcript text.", role="muted", wrap=True))

        self.file_well = FileWell()
        self.file_well.dropped.connect(self.set_media)
        well = QVBoxLayout(self.file_well)
        well.setContentsMargins(20, 18, 20, 18)
        well.setSpacing(6)
        self.file_name = label("Drop a video or audio file here, or a folder of them")
        self.file_name.setObjectName("FileName")
        self.file_name.setWordWrap(True)
        glyph = label("\ue714", role="icon")
        glyph.setFixedWidth(40)
        headline = row(glyph, self.file_name, spacing=10)
        self.media_path = QLineEdit(placeholderText="or paste the full path of a file or folder", accessibleName="Video, audio, or folder")
        self.media_path.textChanged.connect(self.show_media_name)
        self.recursive = QCheckBox("Include subfolders")
        self.recursive.toggled.connect(lambda: self.show_media_name(self.media_path.text()))
        self.recursive.hide()
        self.file_list = label(role="faint", wrap=True)
        self.file_list.hide()
        well.addLayout(headline)
        self.file_list.setContentsMargins(50, 0, 0, 0)
        well.addWidget(self.file_list)
        self.picker = FilePicker()
        # Indent to the headline's text column (40 px glyph + 10 px gap).
        self.picker.layout().setContentsMargins(50, 0, 0, 0)
        self.picker.changed.connect(self.update_start_label)
        self.picker.hide()
        well.addWidget(self.picker)
        well.addSpacing(4)
        well.addLayout(row(self.media_path, button("Choose file…", self.browse, icon="file"),
                           button("Choose folder…", self.browse_folder, icon="folder")))
        well.addWidget(self.recursive)
        column.addWidget(self.file_well)

        grid = QGridLayout()
        grid.setHorizontalSpacing(16)
        grid.setVerticalSpacing(6)
        self.source = LanguageField([("Auto-detect", "auto"), *LANGUAGES])
        self.target = LanguageField([LANGUAGES[0], ("No translation", ""), *LANGUAGES[1:]])
        self.provider = select([
            (name if self.system["providers"][key] else f"{name} (not installed)", key) for key, name in PROVIDERS.items()
        ])
        settings = self.jobs.settings()
        preferred = settings["provider"] or next((key for key, available in self.system["providers"].items() if available), "claude")
        self.provider.setCurrentIndex(max(0, self.provider.findData(preferred)))
        self.options["model"] = settings["model"] if settings["provider"] == self.provider.currentData() else ""
        self.provider.currentIndexChanged.connect(lambda: self.options.update(model=""))
        self.provider.setToolTip("Receives the transcript text, plus burned-in text when you turn that on.")
        self.mode = select(MODES)
        self.mode.setCurrentIndex(max(0, self.mode.findData(settings["mode"])))
        self.mode.setToolTip("Checking only flagged lines drafts everything with an offline translator first, "
                             "so far fewer lines go to the AI. Needs a spoken language, not auto-detect.")
        captions = []
        for column_index, (text, field) in enumerate((("Spoken language", self.source), ("Translate into", self.target),
                                                       ("Translator", self.provider))):
            caption = label(text, role="muted")
            caption.setBuddy(field)
            captions.append(caption)
            grid.addWidget(caption, 0, column_index)
            grid.addWidget(field, 1, column_index, Qt.AlignmentFlag.AlignTop)
            grid.setColumnStretch(column_index, 1)

        mode_caption = label("How translation uses AI", role="muted")
        mode_caption.setBuddy(self.mode)
        grid.addWidget(mode_caption, 2, 0, 1, 3)
        grid.addWidget(self.mode, 3, 0, 1, 2)
        grid.setRowMinimumHeight(2, 26)
        self.mode_hint = label("With auto-detect, the translator confirms the language after transcription, then offline drafts start.",
                               role="faint", wrap=True)
        grid.addWidget(self.mode_hint, 4, 0, 1, 3)

        def update_hint():
            self.mode_hint.setVisible(self.target.choice.currentData() != "" and self.mode.currentData() == "review"
                                      and self.source.choice.currentData() == "auto")

        for field in (self.mode, self.source.choice, self.target.choice):
            field.currentIndexChanged.connect(update_hint)
        update_hint()

        def toggle_provider():
            visible = self.target.choice.currentData() != ""
            for widget in (captions[2], self.provider, mode_caption, self.mode):
                widget.setVisible(visible)

        self.target.choice.currentIndexChanged.connect(toggle_provider)
        column.addSpacing(6)
        column.addLayout(grid)

        self.gpu = QCheckBox("Use the GPU for Whisper", checked=True)
        self.ocr = QCheckBox("Read burned-in subtitles for context and a timing check")
        self.screen = QCheckBox("Translate text shown on screen, such as letters, notes, and phone messages")
        self.screen.setToolTip("Reads text in the picture every 2 seconds, about 6 minutes per hour of video. "
                               "The translator keeps what matters to the story and it appears at the top of the screen.")
        self.beside = QCheckBox("Save the subtitles next to the video", checked=True)
        checks = QVBoxLayout()
        checks.setSpacing(8)
        for control in (self.gpu, self.ocr, self.screen, self.beside):
            checks.addWidget(control)
        # On-screen text is translated, so it needs a target language.
        self.target.choice.currentIndexChanged.connect(lambda: self.screen.setEnabled(self.target.choice.currentData() != ""))
        column.addSpacing(4)
        column.addLayout(checks)

        column.addSpacing(10)
        column.addWidget(rule())
        footer = QHBoxLayout()
        footer.addWidget(button("Names and translator settings…", self.edit_options, "text"))
        footer.addStretch(1)
        self.cancel_button = button("Back to the job", self.leave_compose)
        self.start_button = button("Start job", self.create_job, "primary", "play")
        self.start_button.setMinimumWidth(130)
        footer.addWidget(self.cancel_button)
        footer.addWidget(self.start_button)
        column.addLayout(footer)
        column.addStretch(1)

        holder = QWidget()
        holder.setLayout(column)
        holder.setMaximumWidth(760)
        outer.addWidget(holder, 1)
        outer.addStretch(0)
        return page

    def job_page(self, executor):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(32, 24, 32, 12)
        layout.setSpacing(14)

        self.title = ElidedLabel(role="display", mode=Qt.TextElideMode.ElideMiddle)
        self.pause = button("Pause job", self.pause_job, icon="pause")
        self.resume = button("Resume job…", self.resume_job, "primary", "play")
        head = QHBoxLayout()
        head.addWidget(self.title, 1)
        head.addWidget(self.pause, alignment=Qt.AlignmentFlag.AlignTop)
        head.addWidget(self.resume, alignment=Qt.AlignmentFlag.AlignTop)
        layout.addLayout(head)

        facts = QHBoxLayout()
        facts.setSpacing(34)
        self.facts = {}
        for key, caption in (("status", "Status"), ("languages", "Languages"), ("length", "Length"),
                             ("active", "Working time"), ("translator", "Translator")):
            box = QVBoxLayout()
            box.setSpacing(1)
            box.addWidget(label(caption, role="fact-label"))
            value = label(role="fact")
            box.addWidget(value)
            facts.addLayout(box)
            self.facts[key] = value
        facts.addStretch(1)
        layout.addLayout(facts)

        self.timeline = Timeline(self.fonts["display"])
        layout.addSpacing(4)
        layout.addWidget(self.timeline)
        self.stage = label(wrap=True, role="muted")
        self.count = label(role="timecode")
        stage_row = row(self.stage)
        stage_row.addWidget(self.count, alignment=Qt.AlignmentFlag.AlignRight)
        stage_row.setStretch(0, 1)
        layout.addLayout(stage_row)
        self.job_error = label(wrap=True)
        layout.addWidget(self.job_error)

        self.tabs = QTabWidget()
        self.tabs.setDocumentMode(True)
        self.tabs.tabBar().setDrawBase(False)
        self.outputs = OutputsView(self.export_output)
        self.cue_review = CueReview(self.jobs, executor)
        self.usage = UsageView(self.export_report)
        self.activity = QPlainTextEdit(readOnly=True, accessibleName="Job activity")
        self.activity.setProperty("role", "log")
        activity = QWidget()
        activity_layout = QVBoxLayout(activity)
        activity_layout.setContentsMargins(0, 16, 0, 8)
        activity_layout.addWidget(self.activity)
        self.tabs.addTab(scroll(self.outputs), "Subtitles")
        self.tabs.addTab(scroll(self.cue_review), "Review cues")
        self.tabs.addTab(self.usage, "Translator usage")
        self.tabs.addTab(activity, "Activity")
        self.tabs.currentChanged.connect(self.tab_opened)
        layout.addWidget(self.tabs, 1)
        return page

    # Behaviour ---------------------------------------------------------------

    def show_error(self, exc):
        QMessageBox.warning(self, "Subtitle Workbench", redact(exc))

    def open_settings(self):
        dialog = SettingsDialog(self, self.jobs, self.system["providers"], self.models_for)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            settings = self.jobs.settings()
            if settings["provider"]:
                self.provider.setCurrentIndex(max(0, self.provider.findData(settings["provider"])))
                self.options["model"] = settings["model"]
            self.mode.setCurrentIndex(max(0, self.mode.findData(settings["mode"])))
            self.statusBar().showMessage("Settings saved. New jobs use these defaults.", 5000)
        self.queue_rows = None
        self.refresh()

    def compose(self):
        self.composing = True
        self.refresh()

    def leave_compose(self):
        self.composing = False
        self.refresh()

    def set_media(self, path):
        if not Path(path).is_dir() and Path(path).suffix.lower() not in MEDIA_SUFFIXES:
            self.statusBar().showMessage("That file type may not have an audio track Whisper can read.", 6000)
        self.media_path.setText(path)
        self.start_button.setFocus()

    def show_media_name(self, text):
        path = Path(text.strip().strip('"')) if text.strip() else None
        folder = bool(path and path.is_dir())
        self.recursive.setVisible(folder)
        files = media_in(path, self.recursive.isChecked()) if folder else []
        self.file_list.setVisible(folder and not files)
        self.picker.setVisible(bool(files))
        if not path:
            self.file_name.setText("Drop a video or audio file here, or a folder of them")
        elif folder:
            self.file_name.setText(f"{path.name or path}: {len(files)} video and audio files")
            self.file_list.setText("No video or audio files here. Try including subfolders.")
        else:
            self.file_name.setText(path.name)
        if folder:
            self.picker.show_files(path, files)
        self.update_start_label()

    def update_start_label(self):
        folder = self.recursive.isVisibleTo(self.file_well)
        count = len(self.picker.selected()) if folder else 1
        self.start_button.setText(f"Start {count} jobs" if count > 1 else "Start job")
        self.start_button.setEnabled(count > 0)

    def browse_folder(self):
        folder = QFileDialog.getExistingDirectory(self, "Choose a folder of videos")
        if folder:
            self.media_path.setText(folder)
            self.start_button.setFocus()

    def browse(self):
        path, _ = QFileDialog.getOpenFileName(self, "Choose video or audio", "", MEDIA_FILTER)
        if path:
            self.set_media(path)

    def edit_options(self):
        dialog = QDialog(self, windowTitle="Names and translator settings")
        dialog.resize(560, 440)
        layout = QFormLayout(dialog)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setVerticalSpacing(10)
        glossary = QPlainTextEdit(self.options["glossary"], placeholderText="Yağmur\nMelek")
        glossary.setToolTip("One name per line. Write Name = preferred spelling where needed. A names.json next to the video is also loaded.")
        notes = QPlainTextEdit(self.options["translation_notes"], placeholderText="Preferred wording, dialect, or scene context")
        layout.addRow("Character names", glossary)
        layout.addRow("Translation notes", notes)
        values = {**self.options, "provider": self.provider.currentData()}
        options = TranslationOptions(self.system["providers"], values, self.models_for)
        layout.addRow(options)
        layout.addRow(self.dialog_buttons(dialog))
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.options.update({key: value for key, value in options.values().items() if key != "provider"})
            self.options.update(glossary=glossary.toPlainText(), translation_notes=notes.toPlainText())

    def dialog_buttons(self, dialog):
        controls = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        controls.button(QDialogButtonBox.StandardButton.Ok).setProperty("variant", "primary")
        controls.accepted.connect(dialog.accept)
        controls.rejected.connect(dialog.reject)
        return controls

    def models_for(self, provider):
        if provider in {"claude", "t3code"}:
            return available_models(provider)
        lookup = self.model_catalogs.get(provider)
        return lookup.result() if lookup is not None and lookup.done() else ()

    def create_job(self):
        try:
            target = self.target.value()
            data = {
                **self.options, "video": self.media_path.text(), "source": self.source.value(), "target": target,
                "provider": self.provider.currentData() if target else "",
                "fallback": self.options["fallback"] if target else "", "gpu": self.gpu.isChecked(),
                "ocr": self.ocr.isChecked(), "beside": self.beside.isChecked(), "mode": self.mode.currentData(),
                "screen": self.screen.isChecked() and bool(target),
            }
            location = Path(data["video"].strip().strip('"')) if data["video"].strip() else None
            if location and location.is_dir():
                files = self.picker.selected()
                if not self.picker.boxes:
                    raise ValueError("That folder has no video or audio files.")
                if not files:
                    raise ValueError("Choose at least one file from that folder.")
                existing = {(job["video"], job["target"]) for job in self.jobs.list_full() if job["status"] != "failed"}
                queued, skipped = None, 0
                for file in files:
                    if (str(file.resolve()), target) in existing:
                        skipped += 1
                        continue
                    created = self.jobs.create({**data, "video": str(file)})
                    queued = queued or created["id"]
                if queued is None:
                    raise ValueError("Every file in that folder already has a job for this language.")
                self.job_id = queued
                self.statusBar().showMessage(
                    f"Queued {len(files) - skipped} jobs" + (f". Skipped {skipped} that already have one." if skipped else "."), 8000)
            else:
                self.job_id = self.jobs.create(data)["id"]
        except UI_ERRORS as exc:
            self.show_error(exc)
        else:
            self.composing = False
            self.media_path.clear()
            self.refresh()
            self.tabs.setCurrentIndex(0)

    def select_job(self, item, _previous):
        if item is not None:
            self.job_id = item.data(Qt.ItemDataRole.UserRole)
            self.composing = False
            self.queue_rows = None  # redraw both lists so only the chosen row is marked
            self.refresh()

    def selected_job(self):
        with self.jobs.lock:
            return self.jobs.view(self.jobs.get(self.job_id))

    def tab_opened(self, index):
        if index == 1 and self.cue_review.cue_id is None and self.cue_review.number.maximum() > 1:
            self.cue_review.load()

    def refresh(self):
        try:
            self.refresh_system()
            jobs = self.jobs.list()
            if self.job_id not in {job["id"] for job in jobs}:
                self.job_id = jobs[0]["id"] if jobs else None
            self.refresh_queue(jobs)
            showing_job = self.job_id is not None and not self.composing
            self.pages.setCurrentIndex(int(showing_job))
            self.cancel_button.setVisible(self.job_id is not None)
            self.new_button.setChecked(not showing_job)
            if showing_job:
                self.show_job(self.selected_job())
        except UI_ERRORS as exc:
            self.statusBar().showMessage(redact(exc), 8000)

    def refresh_system(self):
        system = self.system
        model = None
        if not system["model_ready"]:
            model = self.model_download.status()
            system["model_ready"] = model["state"] == "ready"
        missing = [name for key, name in (("ffmpeg_ready", "FFmpeg"), ("whisper_ready", "whisper-cli")) if not system[key]]
        tools = [("Whisper", system["whisper_ready"]), ("Whisper model", system["model_ready"]), ("FFmpeg", system["ffmpeg_ready"])]
        translators = [name for key, name in PROVIDERS.items() if system["providers"].get(key)]
        ready = all(state for _, state in tools)
        state = (ready, tuple(tools), tuple(translators))
        if state != getattr(self, "tools_state", None):
            self.tools_state = state
            self.tools.setText("Ready to transcribe" if ready else "Setup needed")
            self.tools.setIcon(dot_icon(COLORS["green"] if ready else COLORS["yellow"]))
            self.tools.setToolTip("\n".join(
                [f"{name}: {'ready' if ok else 'missing'}" for name, ok in tools]
                + [f"Translators: {', '.join(translators) or 'none found'}"]))
        needs_model = model is not None and not system["model_ready"]
        self.strip.setVisible(bool(missing) or needs_model)
        if not (missing or needs_model):
            return
        lines = []
        if missing:
            lines.append(f"{' and '.join(missing)} not found. Install it and restart, or set its path in config.json.")
        transferring = False
        if needs_model:
            transferring = model["state"] == "downloading"
            mib = 1024 ** 2
            if model["error"]:
                lines.append(model["error"])
            elif transferring:
                lines.append(f"Downloading the Whisper model: {model['received_bytes'] / mib:,.0f} of {model['total_bytes'] / mib:,.0f} MiB")
            else:
                lines.append(f"Transcription needs the Whisper large-v3-turbo model ({model['total_bytes'] / 1024 ** 3:.2f} GiB).")
            self.model_progress.setRange(0, 1000)
            self.model_progress.setValue(round(1000 * model["received_bytes"] / max(model["total_bytes"], 1)))
        self.strip_text.setText("\n".join(lines))
        self.model_progress.setVisible(transferring)
        for control in (self.model_get, self.model_import):
            control.setVisible(needs_model)
            control.setEnabled(not transferring)

    def show_tools(self):
        QMessageBox.information(self, "Tools", self.tools.toolTip())

    def download_model(self):
        try:
            self.model_download.start()
            self.refresh_system()
        except UI_ERRORS as exc:
            self.show_error(exc)

    def import_model(self):
        source, _ = QFileDialog.getOpenFileName(self, "Choose the Whisper large-v3-turbo model", "", "Whisper model (*.bin)")
        if source:
            try:
                self.model_download.install_local(Path(source))
                self.refresh_system()
            except UI_ERRORS as exc:
                self.show_error(exc)

    # Queue rail ------------------------------------------------------------------

    def job_list(self, name, accessible):
        widget = QListWidget(objectName=name, accessibleName=accessible)
        widget.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        widget.currentItemChanged.connect(self.select_job)
        widget.itemClicked.connect(lambda item: self.select_job(item, None))
        widget.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        widget.customContextMenuRequested.connect(lambda point: self.job_menu(widget, point))
        return widget

    def job_menu(self, widget, point):
        item = widget.itemAt(point)
        if item is None:
            return
        job_id = item.data(Qt.ItemDataRole.UserRole)
        with self.jobs.lock:
            job = self.jobs.get(job_id)
            settled, status = bool(job["settled"]), job["status"]
        menu = QMenu(self)
        if settled:
            menu.addAction(fluent_icon("undo", COLORS["muted"]), "Move back to the queue", lambda: self.settle_job(job_id, False))
        else:
            mark = menu.addAction(fluent_icon("check", COLORS["muted"]), "Mark as settled", lambda: self.settle_job(job_id, True))
            mark.setEnabled(status in SETTLEABLE)
            if status not in SETTLEABLE:
                mark.setText("Mark as settled (pause it first)")
        menu.addSeparator()
        menu.addAction(fluent_icon("folder", COLORS["muted"]), "Show video in folder", lambda: self.reveal(job_id))
        menu.exec(widget.viewport().mapToGlobal(point))

    def reveal(self, job_id):
        with self.jobs.lock:
            video = self.jobs.get(job_id)["video"]
        if sys.platform == "win32":
            subprocess.Popen(["explorer", "/select,", str(Path(video))])  # noqa: S603, S607 - fixed program, local path

    def settle_job(self, job_id, settled):
        try:
            self.jobs.settle(job_id, settled)
        except UI_ERRORS as exc:
            self.show_error(exc)
            return
        self.statusBar().showMessage("Moved to Settled." if settled else "Moved back to the queue.", 4000)
        # Redraw after this click returns: the row whose button was clicked is rebuilt by the refresh.
        QTimer.singleShot(0, lambda: self.refresh_queue(self.jobs.list(), force=True))

    def toggle_working(self):
        self.working_open = not self.working_open
        self.refresh_queue(self.jobs.list(), force=True)

    def toggle_settled(self):
        self.showing_settled = not self.showing_settled
        self.refresh_queue(self.jobs.list(), force=True)

    def refresh_queue(self, jobs, force=False):
        needle = self.search.text().strip().casefold()
        if needle:
            jobs = [job for job in jobs if needle in job["title"].casefold() or needle in Path(job["video"]).parent.name.casefold()]
        working = [job for job in jobs if job["status"] in WORKING]
        settled = sorted((job for job in jobs if job["settled"]), key=lambda job: -job["settled"])
        waiting = [job for job in jobs if not job["settled"] and job["status"] not in WORKING]
        main = settled if self.showing_settled else waiting
        selected = None if self.composing else self.job_id
        state = (
            needle, self.showing_settled, self.working_open, selected,
            [(job["id"], job["status"], job["done"], job["total"], job["detail"], job["settled"],
              relative_time(job["settled"] or job["updated"] or job["created"])) for job in jobs],
        )
        if state == self.queue_rows and not force:
            return
        self.queue_rows = state
        self.queue_caption.setText("Settled" if self.showing_settled else "Queue")
        if needle and not main:
            self.queue_empty.setText("No jobs match your search.")
        elif self.showing_settled:
            self.queue_empty.setText("Jobs you mark as settled are kept here.")
        else:
            self.queue_empty.setText("Jobs you start appear here, newest first.")
        self.queue_empty.setVisible(not main)
        self.fill(self.queue, main, selected)
        self.working_header.setVisible(bool(working))
        self.working_header.set_state(len(working), self.working_open)
        self.working.setVisible(bool(working) and self.working_open)
        self.fill(self.working, working, selected)
        self.working.setFixedHeight(sum(self.working.sizeHintForRow(index) for index in range(self.working.count())) + 4)
        total_settled = sum(1 for job in jobs if job["settled"])
        self.settled_header.setVisible(bool(total_settled) or self.showing_settled)
        self.settled_header.caption.setText("Back to the queue" if self.showing_settled else "Settled")
        self.settled_header.set_state(len(waiting) if self.showing_settled else total_settled, self.showing_settled)

    def fill(self, widget, jobs, selected):
        widget.blockSignals(True)
        try:
            widget.clear()
            for job in jobs:
                item = QListWidgetItem()
                item.setToolTip(job["title"])
                item.setData(Qt.ItemDataRole.UserRole, job["id"])
                item.setData(Qt.ItemDataRole.AccessibleTextRole, f"{job['title']}, {STATUSES.get(job['status'], job['status'])}")
                row_widget = QueueRow(job, job["id"] == selected, self.settle_job)
                item.setSizeHint(row_widget.sizeHint())
                widget.addItem(item)
                widget.setItemWidget(item, row_widget)
                if job["id"] == selected:
                    widget.setCurrentItem(item)
        finally:
            widget.blockSignals(False)

    def show_job(self, job):
        status = job["status"]
        self.title.setText(job["title"])
        self.title.setToolTip(job["video"])
        elapsed = job["active_seconds"] + (time.time() - job["started"] if job["started"] else 0)
        target = language_name(job["target"]) if job["target"] else "no translation"
        values = {
            "status": STATUSES.get(status, status), "languages": f"{spoken_name(job)} → {target}",
            "length": duration(job["duration"]) if job["duration"] else "—", "active": duration(elapsed),
            "translator": PROVIDERS.get(job.get("provider"), "—") if job["target"] else "—",
        }
        for key, value in values.items():
            self.facts[key].setText(value)
        if self.facts["status"].property("status") != STATUS_TONES.get(status):
            restyle(self.facts["status"], status=STATUS_TONES.get(status, "muted"))

        steps = [("inspect", "Inspect"), ("transcribe", "Transcribe")]
        if job["ocr"]:
            steps.append(("ocr", "Read burned-in text"))
        if job["target"]:
            steps.append(("translate", "Translate"))
        if job.get("screen"):
            steps.append(("screen", "On-screen text"))
        steps.append(("export", "Export"))
        self.timeline.set_state(steps, job["stage"], status, job["done"], max(1, job["total"]))
        total = max(1, job["total"])
        done = total if status == "complete" else min(job["done"], total)
        if status == "failed":
            step = dict(steps).get(job["stage"], "a step")
            self.stage.setText(f"Stopped during {step.lower()}. Fix the problem below, then resume the job.")
            self.count.setText("")
        else:
            self.stage.setText(job["detail"])
            self.count.setText(f"{done} of {total}" if total > 1 else "")

        error = job["error"] or ""
        shown = short_error(error)
        kind = "error" if status == "failed" else "hold"
        if shown != self.job_error.text() or self.job_error.property("note") != kind:
            self.job_error.setText(shown)
            self.job_error.setToolTip(error if shown != error else "")
            self.job_error.setProperty("note", kind)
            set_note(self.job_error, kind)
        self.job_error.setVisible(bool(error))
        self.pause.setVisible(status in {"queued", "running"})
        self.resume.setVisible(status in {"paused", "failed"})

        self.outputs.show_job(job)
        self.cue_review.show_job(job)
        self.tabs.setTabEnabled(1, bool(job["cues"]))
        self.usage.show_job(job)
        log = job["log"][-60:]
        state = (job["id"], log)
        if state != self.activity_rows:
            self.activity_rows = state
            self.activity.setPlainText("\n".join(
                f"{datetime.fromtimestamp(entry['time']):%H:%M:%S}    {entry['text']}" for entry in reversed(log)
            ) or "Nothing has happened on this job yet.")

    def pause_job(self):
        try:
            self.jobs.pause(self.job_id)
            self.refresh()
        except UI_ERRORS as exc:
            self.show_error(exc)

    def resume_job(self):
        job = self.selected_job()
        dialog = QDialog(self, windowTitle="Resume job")
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(12)
        layout.addWidget(label("Finished stages are kept. You can switch translator before continuing.", role="muted", wrap=True))
        options = TranslationOptions(self.system["providers"], job, self.models_for, primary=True)
        if job["target"]:
            layout.addWidget(options)
        skip = QCheckBox("Skip reading burned-in subtitles")
        layout.addWidget(skip)
        layout.addWidget(self.dialog_buttons(dialog))
        if dialog.exec() == QDialog.DialogCode.Accepted:
            updated = options.values() if job["target"] else {}
            try:
                self.jobs.resume(job["id"], {**updated, "skip_ocr": skip.isChecked()})
                self.refresh()
            except UI_ERRORS as exc:
                self.show_error(exc)

    def export_output(self, kind):
        try:
            name, contents = self.jobs.output(self.job_id, kind)
            file_filter = "JSON files (*.json)" if kind == "alignment" else "SubRip subtitles (*.srt)"
            destination, _ = QFileDialog.getSaveFileName(self, "Save subtitles", name, file_filter)
            if destination:
                Path(destination).write_bytes(contents)
                self.statusBar().showMessage(f"Saved {destination}", 5000)
        except UI_ERRORS as exc:
            self.show_error(exc)

    def export_usage(self):
        self.export_json("subtitle-usage-total.json", self.jobs.usage())

    def export_report(self):
        with self.jobs.lock:
            report = self.jobs.report(self.jobs.get(self.job_id))
        self.export_json("subtitle-job-report.json", report)

    def export_json(self, name, data):
        destination, _ = QFileDialog.getSaveFileName(self, "Save report", name, "JSON files (*.json)")
        if destination:
            try:
                save_json(Path(destination), data)
                self.statusBar().showMessage(f"Saved {destination}", 5000)
            except UI_ERRORS as exc:
                self.show_error(exc)


def show(jobs, model_download):
    if sys.platform == "win32":
        # Own taskbar identity, so Windows shows this app's icon rather than Python's.
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("SubtitleWorkbench.Desktop")
    application = QApplication(["Subtitle Workbench"])
    application.setApplicationName("Subtitle Workbench")
    application.setWindowIcon(QIcon(str(BRAND / "mark.svg")))
    apply_theme(application)
    executor = ThreadPoolExecutor(max_workers=3, thread_name_prefix="scene-frame")
    try:
        window = Workbench(jobs, model_download, executor)
        window.show()
        return application.exec()
    finally:
        jobs.stop()
        model_download.stop()
        executor.shutdown(cancel_futures=True)
