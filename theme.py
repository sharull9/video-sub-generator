"""Visual theme for the Qt desktop window.

Direction: a native Windows 11 tool. Layered graphite surfaces (window, one content sheet, filled controls),
Segoe UI Variable throughout, and Segoe Fluent Icons on a few actions. Subtitle yellow is the single accent:
the primary action, the playhead, the selected job, and translated text on screen.
"""

import tempfile
from pathlib import Path

from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QColor, QFont, QFontDatabase, QIcon, QPainter, QPalette, QPixmap

COLORS = {
    "base": "#1c1d21",       # window and navigation column
    "sheet": "#232428",      # the content layer
    "raised": "#2b2c31",     # filled inputs and buttons
    "hover": "#34353b",
    "pressed": "#27282d",
    "line": "#303137",
    "line_strong": "#40414a",
    "select": "#2e2f35",
    "screen": "#000000",     # the video picture surround
    "text": "#ededef",
    "muted": "#a3a4ab",
    "faint": "#70717a",
    "yellow": "#f2c94c",
    "yellow_hover": "#f6d675",
    "yellow_ink": "#1d1704",
    "yellow_dim": "#8c7430",
    "done": "#8b8c94",
    "green": "#6fcf97",
    "red": "#eb6f6f",
    "red_well": "#3a2527",
    "amber_well": "#37311f",
    "amber_line": "#51462a",
    "green_well": "#1f3027",
}

# Status → colour key for the status word beside a job.
STATUS_TONES = {
    "queued": "muted", "running": "yellow", "pausing": "muted",
    "paused": "muted", "failed": "red", "complete": "green",
}

# Segoe Fluent Icons code points used in the window.
ICONS = {
    "add": "", "settings": "", "file": "", "folder": "", "video": "",
    "previous": "", "next": "", "pause": "", "play": "", "save": "",
    "download": "",
    "search": "\ue721", "check": "\ue73e", "undo": "\ue7a7", "chevron_down": "\ue70d", "chevron_right": "\ue76c",
}


def families():
    available = set(QFontDatabase.families())

    def pick(*names):
        return next((name for name in names if name in available), "Segoe UI")

    return {
        "display": pick("Segoe UI Variable Display Semibold", "Segoe UI Semibold"),
        "text": pick("Segoe UI Variable Text", "Segoe UI"),
        "small": pick("Segoe UI Variable Small", "Segoe UI"),
        "icons": pick("Segoe Fluent Icons", "Segoe MDL2 Assets"),
    }


def fluent_icon(name, color=None, size=16, gap=0):
    """A Segoe Fluent Icons glyph as a QIcon. `gap` adds empty space on the right, since Qt
    leaves almost none between a button's icon and its text."""
    ratio = 2
    pixmap = QPixmap((size + gap) * ratio, size * ratio)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
    font = QFont(families()["icons"])
    font.setPixelSize(round(size * ratio * 0.8))
    painter.setFont(font)
    painter.setPen(QColor(color or COLORS["text"]))
    # Qt centres an icon in its button but sets text so its capitals sit about 1 px below centre.
    # Drawing the glyph 1 px lower lines the icon up with the capitals beside it.
    painter.drawText(QRect(0, ratio, size * ratio, size * ratio), Qt.AlignmentFlag.AlignCenter, ICONS[name])
    painter.end()
    pixmap.setDevicePixelRatio(ratio)
    return QIcon(pixmap)


def check_icon(color):
    """Checkbox tick as an SVG file: Qt stylesheets accept only image URLs."""
    path = Path(tempfile.gettempdir()) / f"subtitle-workbench-check-{color.lstrip('#')}.svg"
    if not path.is_file():
        path.write_text(
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16">'
            f'<path d="M3.5 8.5l3 3 6-7" fill="none" stroke="{color}" stroke-width="2" '
            'stroke-linecap="round" stroke-linejoin="round"/></svg>',
            encoding="utf-8",
        )
    return path.as_posix()


def stylesheet(c, f):
    return f"""
* {{ font-family: "{f['text']}"; font-size: 10pt; color: {c['text']}; }}
QMainWindow, QDialog, #Base {{ background: {c['base']}; }}
QDialog {{ background: {c['sheet']}; }}
QScrollArea, QScrollArea > QWidget > QWidget {{ background: transparent; border: none; }}
QToolTip {{ background: {c['raised']}; color: {c['text']}; border: 1px solid {c['line_strong']}; border-radius: 6px; padding: 6px 8px; }}

/* Navigation column */
#Wordmark {{ font-family: "{f['display']}"; font-size: 12pt; }}
QLabel[role="section"] {{ color: {c['faint']}; font-family: "{f['small']}"; font-size: 9pt; }}
QListWidget#Queue {{ background: transparent; border: none; outline: none; }}
QListWidget#Queue::item {{ border-radius: 6px; margin: 1px 8px; }}
QListWidget#Queue::item:hover {{ background: {c['pressed']}; }}
QListWidget#Queue::item:selected {{ background: {c['select']}; }}
QListWidget#Working {{ background: transparent; border: none; outline: none; }}
QListWidget#Working::item {{ background: {c['raised']}; border-radius: 8px; margin: 2px 8px; }}
QListWidget#Working::item:hover {{ background: {c['hover']}; }}
QListWidget#Working::item:selected {{ background: {c['hover']}; }}
#RailSearch {{ background: transparent; border: 1px solid transparent; border-radius: 6px; }}
#RailSearch:hover {{ background: {c['pressed']}; }}
#RailSearch[focus="true"] {{ background: {c['pressed']}; border-color: {c['line_strong']}; }}
QLineEdit#RailSearchEdit, QLineEdit#RailSearchEdit:hover, QLineEdit#RailSearchEdit:focus {{
    background: transparent; border: none; padding: 0;
}}
QPushButton[variant="section"] {{ background: transparent; border: none; border-radius: 6px; padding: 0; text-align: left; }}
QPushButton[variant="section"]:hover {{ background: {c['pressed']}; }}
QLabel#Chip {{
    background: {c['raised']}; color: {c['muted']}; border-radius: 4px; padding: 0 5px;
    font-family: "{f['small']}"; font-size: 8pt;
}}
QToolButton#RowAction {{ background: transparent; border: none; border-radius: 5px; padding: 3px; }}
QToolButton#RowAction:hover {{ background: {c['hover']}; }}
QMenu {{ background: {c['raised']}; border: 1px solid {c['line_strong']}; border-radius: 8px; padding: 4px; }}
QMenu::item {{ padding: 6px 14px; border-radius: 5px; }}
QMenu::item:selected {{ background: {c['hover']}; }}
#FileRowsArea, #FileRowsArea > QWidget, #FileRows {{ background: transparent; border: none; }}
QLabel#QueueTitle {{ font-family: "{f['text']}"; }}
#Indicator {{ background: {c['yellow']}; border-radius: 1px; }}

/* The content sheet */
#Sheet {{ background: {c['sheet']}; border-top-left-radius: 10px; border-left: 1px solid {c['line']}; border-top: 1px solid {c['line']}; }}

/* Type */
QLabel[role="display"] {{ font-family: "{f['display']}"; font-size: 21pt; }}
QLabel[role="heading"] {{ font-family: "{f['display']}"; font-size: 13pt; }}
QLabel[role="timecode"] {{ color: {c['muted']}; }}
QLabel[role="muted"] {{ color: {c['muted']}; }}
QLabel[role="faint"] {{ color: {c['faint']}; font-family: "{f['small']}"; font-size: 9pt; }}
QLabel[role="fact-label"] {{ color: {c['faint']}; font-family: "{f['small']}"; font-size: 9pt; }}
QLabel[role="fact"] {{ font-family: "{f['display']}"; font-size: 11pt; }}
QLabel[role="icon"] {{ font-family: "{f['icons']}"; font-size: 22pt; color: {c['muted']}; }}
QLabel[status] {{ font-family: "{f['small']}"; font-size: 9pt; }}
QLabel[status="yellow"] {{ color: {c['yellow']}; }}
QLabel[status="green"] {{ color: {c['green']}; }}
QLabel[status="red"] {{ color: {c['red']}; }}
QLabel[status="muted"] {{ color: {c['muted']}; }}
QLabel[role="fact"][status="green"] {{ color: {c['green']}; font-family: "{f['display']}"; font-size: 11pt; }}
QLabel[role="fact"][status="red"] {{ color: {c['red']}; font-family: "{f['display']}"; font-size: 11pt; }}
QLabel[role="fact"][status="yellow"] {{ color: {c['yellow']}; font-family: "{f['display']}"; font-size: 11pt; }}
QLabel[role="fact"][status="muted"] {{ color: {c['muted']}; font-family: "{f['display']}"; font-size: 11pt; }}

/* Setup notice */
#SetupStrip {{ background: {c['amber_well']}; border: 1px solid {c['amber_line']}; border-radius: 8px; }}

/* File drop area */
#FileWell {{ background: {c['base']}; border: 1px dashed {c['line_strong']}; border-radius: 8px; }}
#FileWell[drag="true"] {{ border: 1px solid {c['yellow']}; background: {c['pressed']}; }}
#FileName {{ font-family: "{f['display']}"; font-size: 13pt; }}

/* Inputs: filled, with a brighter bottom edge that turns yellow on focus */
QLineEdit, QComboBox, QSpinBox, QPlainTextEdit {{
    background: {c['raised']}; border: 1px solid {c['line']}; border-bottom: 1px solid {c['line_strong']};
    border-radius: 6px; padding: 6px 9px;
    selection-background-color: {c['yellow']}; selection-color: {c['yellow_ink']};
}}
QLineEdit:hover, QComboBox:hover, QSpinBox:hover, QPlainTextEdit:hover {{ background: {c['hover']}; }}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QPlainTextEdit:focus {{
    background: {c['base']}; border-bottom: 2px solid {c['yellow']}; padding-bottom: 5px;
}}
QPlainTextEdit[role="editor"] {{ font-size: 11.5pt; padding: 8px 10px; }}
QPlainTextEdit[role="log"] {{
    background: {c['base']}; border: 1px solid {c['line']}; border-radius: 8px; color: {c['muted']}; padding: 10px;
}}
QComboBox::drop-down {{ border: none; width: 24px; }}
QComboBox QAbstractItemView {{
    background: {c['raised']}; border: 1px solid {c['line_strong']}; border-radius: 8px; padding: 4px; outline: none;
    selection-background-color: {c['hover']}; selection-color: {c['text']};
}}
QSpinBox::up-button, QSpinBox::down-button {{ width: 0; border: none; }}
QCheckBox {{ spacing: 10px; }}
QCheckBox::indicator {{ width: 18px; height: 18px; border-radius: 4px; border: 1px solid {c['line_strong']}; background: {c['raised']}; }}
QCheckBox::indicator:hover {{ background: {c['hover']}; }}
QCheckBox::indicator:checked {{ background: {c['yellow']}; border-color: {c['yellow']}; image: url({c['check']}); }}

/* Buttons: filled neutral by default, yellow for the one next step, bare for minor actions */
QPushButton {{
    background: {c['raised']}; border: 1px solid {c['line']}; border-radius: 6px; padding: 6px 14px;
}}
QPushButton:hover {{ background: {c['hover']}; }}
QPushButton:pressed {{ background: {c['pressed']}; color: {c['muted']}; }}
QPushButton:disabled {{ background: {c['pressed']}; color: {c['faint']}; border-color: {c['pressed']}; }}
QPushButton:focus {{ outline: none; border-color: {c['muted']}; }}
QPushButton[variant="primary"] {{
    background: {c['yellow']}; border-color: {c['yellow']}; color: {c['yellow_ink']}; font-family: "{f['text']} Semibold";
}}
QPushButton[variant="primary"]:hover {{ background: {c['yellow_hover']}; border-color: {c['yellow_hover']}; }}
QPushButton[variant="primary"]:pressed {{ background: {c['yellow_dim']}; }}
QPushButton[variant="primary"]:focus {{ border-color: {c['text']}; }}
QPushButton[variant="primary"]:disabled {{ background: {c['raised']}; border-color: {c['raised']}; color: {c['faint']}; }}
QPushButton[variant="text"] {{ background: transparent; border-color: transparent; color: {c['muted']}; padding: 6px 8px; }}
QPushButton[variant="text"]:hover {{ background: {c['raised']}; color: {c['text']}; }}
QPushButton[variant="nav"] {{
    background: transparent; border: none; border-radius: 6px; text-align: left; padding: 0; color: {c['text']};
}}
QPushButton[variant="nav"]:hover {{ background: {c['pressed']}; }}
QPushButton[variant="nav"]:checked {{ background: {c['select']}; }}
QPushButton[variant="nav"][tone="muted"] {{ color: {c['muted']}; }}

QProgressBar {{ background: {c['line']}; border: none; border-radius: 1px; min-height: 2px; max-height: 2px; color: transparent; }}
QProgressBar::chunk {{ background: {c['yellow']}; border-radius: 1px; }}
QProgressBar[tone="green"]::chunk {{ background: {c['green']}; }}
QProgressBar[tone="red"]::chunk {{ background: {c['red']}; }}
QProgressBar[tone="muted"]::chunk {{ background: {c['done']}; }}
QProgressBar[role="download"] {{ min-height: 4px; max-height: 4px; border-radius: 2px; background: {c['amber_line']}; }}

/* Tabs */
QTabWidget::pane {{ border: none; border-top: 1px solid {c['line']}; }}
QTabBar::tab {{
    background: transparent; color: {c['muted']}; padding: 8px 2px 7px 2px; margin-right: 24px;
    border: none; border-bottom: 2px solid transparent;
}}
QTabBar::tab:hover {{ color: {c['text']}; }}
QTabBar::tab:selected {{ color: {c['text']}; border-bottom: 2px solid {c['yellow']}; font-family: "{f['text']} Semibold"; }}
QTabBar::tab:disabled {{ color: {c['faint']}; }}

QTableWidget {{
    background: transparent; border: none; gridline-color: {c['line']};
    selection-background-color: {c['select']}; selection-color: {c['text']};
}}
QTableWidget::item {{ border-bottom: 1px solid {c['line']}; padding: 4px; }}
QHeaderView {{ background: transparent; border: none; }}
QHeaderView::section {{
    background: transparent; color: {c['faint']}; border: none; border-bottom: 1px solid {c['line_strong']};
    padding: 6px 4px; font-family: "{f['small']}"; font-size: 9pt;
}}

QFrame[role="rule"] {{ background: {c['line']}; max-height: 1px; min-height: 1px; border: none; }}
QSplitter::handle {{ background: transparent; }}
QScrollBar:vertical {{ background: transparent; width: 8px; margin: 2px; }}
QScrollBar::handle:vertical {{ background: {c['line_strong']}; border-radius: 3px; min-height: 30px; }}
QScrollBar::handle:vertical:hover {{ background: {c['faint']}; }}
QScrollBar:horizontal {{ background: transparent; height: 8px; margin: 2px; }}
QScrollBar::handle:horizontal {{ background: {c['line_strong']}; border-radius: 3px; min-width: 30px; }}
QScrollBar::add-line, QScrollBar::sub-line, QScrollBar::add-page, QScrollBar::sub-page {{ height: 0; width: 0; background: none; }}
QStatusBar {{ background: {c['sheet']}; color: {c['muted']}; }}
QMessageBox QLabel {{ font-weight: 400; }}
"""


def apply_theme(app):
    """Apply palette and stylesheet. Returns the font families for custom-painted widgets."""
    app.setStyle("Fusion")
    c = COLORS
    palette = QPalette()
    for role, key in (
        (QPalette.ColorRole.Window, "base"), (QPalette.ColorRole.Base, "raised"),
        (QPalette.ColorRole.AlternateBase, "sheet"), (QPalette.ColorRole.Text, "text"),
        (QPalette.ColorRole.WindowText, "text"), (QPalette.ColorRole.Button, "raised"),
        (QPalette.ColorRole.ButtonText, "text"), (QPalette.ColorRole.Highlight, "yellow"),
        (QPalette.ColorRole.HighlightedText, "yellow_ink"), (QPalette.ColorRole.PlaceholderText, "faint"),
        (QPalette.ColorRole.ToolTipBase, "raised"), (QPalette.ColorRole.ToolTipText, "text"),
    ):
        palette.setColor(role, QColor(c[key]))
    app.setPalette(palette)
    fonts = families()
    app.setFont(QFont(fonts["text"], 10))
    app.setStyleSheet(stylesheet({**c, "check": check_icon(c["yellow_ink"])}, fonts))
    return fonts
