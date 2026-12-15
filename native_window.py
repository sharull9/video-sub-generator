"""Qt Widgets interface for the local Subtitle Workbench queue."""

import json
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QFont, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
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
    QVBoxLayout,
    QWidget,
)

from providers import available_models
from workflow import redact, save_json

PROVIDERS = {"claude": "Claude Code", "codex": "Codex", "opencode": "OpenCode", "custom": "Custom CLI"}
LANGUAGES = (
    ("English", "en"), ("Turkish", "tr"), ("Spanish", "es"), ("French", "fr"),
    ("German", "de"), ("Arabic", "ar"), ("Hindi", "hi"), ("Japanese", "ja"),
    ("Korean", "ko"), ("Chinese", "zh"),
)
STATUSES = {
    "queued": "Queued", "running": "Running", "pausing": "Pausing",
    "paused": "Paused", "failed": "Needs attention", "complete": "Complete",
}
MEDIA_FILTER = "Video and audio (*.mp4 *.mkv *.mov *.avi *.webm *.m4v *.ts *.wav *.mp3 *.flac *.m4a);;All files (*)"
UI_ERRORS = (OSError, ValueError, KeyError, subprocess.TimeoutExpired)


def label(text="", *, wrap=False):
    widget = QLabel(text)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setWordWrap(wrap)
    return widget


def heading(text, size):
    widget = label(text, wrap=True)
    font = QFont(widget.font())
    font.setPointSize(size)
    font.setBold(True)
    widget.setFont(font)
    return widget


def button(text, action):
    widget = QPushButton(text)
    widget.clicked.connect(action)
    return widget


def row(*widgets):
    layout = QHBoxLayout()
    for widget in widgets:
        layout.addWidget(widget)
    return layout


def scroll(widget):
    area = QScrollArea()
    area.setWidgetResizable(True)
    area.setWidget(widget)
    return area


def select(items):
    widget = QComboBox()
    for name, value in items:
        widget.addItem(name, value)
    return widget


def duration(seconds):
    minutes, seconds = divmod(round(seconds), 60)
    return f"{minutes:02}:{seconds:02}"


class LanguageField(QWidget):
    def __init__(self, items):
        super().__init__()
        self.choice = select([*items, ("Other…", "other")])
        self.code = QLineEdit(placeholderText="Language code, e.g. pt-br", accessibleName="Language code")
        layout = row(self.choice, self.code)
        layout.setContentsMargins(0, 0, 0, 0)
        self.setLayout(layout)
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
    def __init__(self, catalog):
        super().__init__()
        self.catalog = catalog
        self.provider = ""
        self.setEditable(True)
        self.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.setToolTip("Choose a model or enter its exact ID. CLI default uses the provider’s settings.")

    def set_provider(self, provider, selected=""):
        self.provider = provider
        self.setEnabled(bool(provider))
        self.clear()
        choices = dict.fromkeys(("CLI default", *self.catalog(provider), selected or "CLI default"))
        self.addItems(list(choices))
        self.setCurrentText(selected or "CLI default")

    def value(self):
        value = self.currentText().strip()
        return "" if value == "CLI default" else value

    def showPopup(self):
        self.set_provider(self.provider, self.value())
        super().showPopup()


class TranslationOptions(QWidget):
    def __init__(self, availability, values, catalog, *, primary=False):
        super().__init__()
        providers = [(name if availability[key] else f"{name} (unavailable)", key) for key, name in PROVIDERS.items()]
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
        if primary:
            form.addRow("Translation CLI", self.provider)
        form.addRow("Model ID", self.model)
        form.addRow("Fallback CLI", self.fallback)
        form.addRow("Fallback model ID", self.fallback_model)

    def values(self):
        return {
            "provider": self.provider.currentData(), "model": self.model.value(),
            "fallback": self.fallback.currentData(), "fallback_model": self.fallback_model.value(),
        }


class SceneFrame(QLabel):
    def __init__(self):
        super().__init__()
        self.image = QPixmap()
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setMinimumHeight(122)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
        self.setFrameShape(QLabel.Shape.StyledPanel)

    def set_image(self, contents, message):
        self.image = QPixmap()
        if contents and self.image.loadFromData(contents):
            self.fit_image()
        else:
            self.setText(message)
            self.setToolTip(message)

    def fit_image(self):
        self.setPixmap(self.image.scaled(
            self.contentsRect().size(), Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation,
        ))
        self.setToolTip("")

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if not self.image.isNull():
            self.fit_image()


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

        self.number = QSpinBox(minimum=1, maximum=1, accessibleName="Cue number")
        self.load_button = button("Show scene", self.load)
        self.status = label(wrap=True)
        self.context = label(wrap=True)
        self.context.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.translation = QPlainTextEdit(accessibleName="Translation")
        self.translation.setMaximumHeight(100)
        self.save_button = button("Save translation", self.save)
        self.frames = {}
        frame_row = QHBoxLayout()
        for slot in ("before", "during", "after"):
            title, frame = label(slot.title()), SceneFrame()
            pane = QVBoxLayout()
            pane.addWidget(title)
            pane.addWidget(frame, 1)
            frame_row.addLayout(pane, 1)
            self.frames[slot] = title, frame

        self.content = QWidget()
        details = QVBoxLayout(self.content)
        details.setContentsMargins(0, 0, 0, 0)
        details.addLayout(frame_row, 1)
        details.addWidget(self.context)
        self.editor = QGroupBox("Translation")
        edit = QVBoxLayout(self.editor)
        edit.addWidget(self.translation)
        edit.addWidget(self.save_button, alignment=Qt.AlignmentFlag.AlignLeft)
        details.addWidget(self.editor)

        layout = QVBoxLayout(self)
        cue_label = label("Cue number")
        cue_label.setBuddy(self.number)
        controls = row(cue_label, self.number, self.load_button)
        controls.addStretch(1)
        layout.addLayout(controls)
        layout.addWidget(self.status)
        layout.addWidget(self.content, 1)
        self.content.hide()

    def show_job(self, job):
        if self.job_id != job["id"]:
            self.job_id = job["id"]
            self.cue_id = None
            self.request += 1
            for future in self.pending:
                future.cancel()
            self.pending.clear()
            self.number.setValue(1)
            self.content.hide()
            self.status.clear()
        self.number.setMaximum(max(1, job["cues"]))

    def load(self):
        try:
            cue = self.jobs.cue(self.job_id, self.number.value())
        except UI_ERRORS as exc:
            self.status.setText(redact(exc))
            return
        self.cue_id = cue["id"]
        self.request += 1
        for future in self.pending:
            future.cancel()
        self.pending.clear()
        self.status.clear()
        self.context.setText("\n".join(
            f"{title}  {line['text']}" for title, line in (
                ("Previous", cue["before"]), ("Source", cue), ("Next", cue["after"]),
            ) if line
        ))
        self.editor.setVisible(cue["translated"] is not None)
        self.translation.setPlainText(cue["translated"] or "")
        self.translation.setReadOnly(not cue["editable"])
        self.save_button.setVisible(cue["editable"])
        self.content.show()
        for slot, timestamp in cue["frames"].items():
            title, frame = self.frames[slot]
            title.setText(f"{slot.title()}  {duration(timestamp // 1000)}.{timestamp % 1000:03}")
            frame.set_image(b"", "Loading…")
            self.pending.append(self.executor.submit(self.read_frame, self.job_id, self.request, slot, timestamp))

    def read_frame(self, job_id, request, slot, timestamp):
        try:
            contents = self.jobs.scene_frame(job_id, timestamp)
        except UI_ERRORS as exc:
            self.frame_ready.emit(request, slot, b"", redact(exc))
        else:
            self.frame_ready.emit(request, slot, contents, "No video frame")

    def show_frame(self, request, slot, contents, message):
        if request == self.request:
            self.frames[slot][1].set_image(contents, message)

    def save(self):
        try:
            cue = self.jobs.revise(self.job_id, self.cue_id, self.translation.toPlainText())
        except UI_ERRORS as exc:
            self.status.setText(redact(exc))
        else:
            self.translation.setPlainText(cue["translated"])
            self.status.setText(f"Cue {cue['id']} saved. The revised SRT is available in Overview.")


class UsageView(QWidget):
    fields = (
        ("Input", "input_tokens"), ("Output", "output_tokens"),
        ("Cache reads", "cached_input_tokens"), ("Cache writes", "cache_creation_input_tokens"), ("Cost", "cost_usd"),
    )

    def __init__(self, export):
        super().__init__()
        self.previous = None
        self.summary = label(wrap=True)
        self.table = QTableWidget(0, 9)
        self.table.setHorizontalHeaderLabels(["CLI", "Requests", "Failed", *(name for name, _ in self.fields), "Elapsed"])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.table.verticalHeader().hide()
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.quota = QPlainTextEdit(readOnly=True, accessibleName="Reported quota")
        layout = QVBoxLayout(self)
        layout.addWidget(self.summary)
        layout.addWidget(self.table, 3)
        layout.addWidget(label("Reported quota"))
        layout.addWidget(self.quota, 2)
        layout.addWidget(button("Save job report…", export), alignment=Qt.AlignmentFlag.AlignLeft)

    def show_job(self, job):
        usage = job["usage"]
        state = (job["id"], usage)
        if state == self.previous:
            return
        self.previous = state
        self.summary.setText(
            "Totals include available CLI values. Partial totals show requests with a reported value."
            if usage else "Usage appears after the first CLI request finishes." if job["target"] else "This job uses local transcription."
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
        self.quota.setPlainText("\n\n".join(quotas) or "No quota data reported.")


class Workbench(QMainWindow):
    def __init__(self, jobs, model_download, executor):
        super().__init__()
        self.jobs = jobs
        self.model_download = model_download
        self.system = jobs.system()
        self.model_catalogs = {
            provider: executor.submit(available_models, provider)
            for provider, available in self.system["providers"].items()
            if available and provider in {"codex", "opencode"}
        }
        self.job_id = None
        self.history_rows = None
        self.activity_rows = None
        self.options = {"glossary": "", "translation_notes": "", "model": "", "fallback": "", "fallback_model": ""}
        self.setWindowTitle("Subtitle Workbench")
        screen = QApplication.primaryScreen().availableGeometry()
        self.resize(min(1260, screen.width() - 40), min(850, screen.height() - 60))
        self.setMinimumSize(700, 480)

        self.system_text = label(wrap=True)
        header = row(heading("Subtitle Workbench", 20))
        header.addStretch(1)
        header.addWidget(self.system_text)

        body = QSplitter()
        body.addWidget(self.controls())
        body.addWidget(self.workspace(executor))
        body.setChildrenCollapsible(False)
        body.setSizes([355, 905])
        body.setStretchFactor(1, 1)

        root = QWidget()
        layout = QVBoxLayout(root)
        layout.setContentsMargins(18, 14, 18, 12)
        layout.setSpacing(12)
        layout.addLayout(header)
        layout.addWidget(body, 1)
        self.setCentralWidget(root)

        self.refresh()
        self.timer = QTimer(self, interval=1000)
        self.timer.timeout.connect(self.refresh)
        self.timer.start()

    def controls(self):
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 8, 0)

        self.model_panel = QGroupBox("Whisper large-v3-turbo")
        self.model_status = label(wrap=True)
        self.model_progress = QProgressBar(accessibleName="Model setup progress")
        self.model_get = button("Download model", self.download_model)
        self.model_import = button("Use existing file…", self.import_model)
        model_layout = QVBoxLayout(self.model_panel)
        model_layout.addWidget(self.model_status)
        model_layout.addWidget(self.model_progress)
        model_layout.addLayout(row(self.model_get, self.model_import))
        layout.addWidget(self.model_panel)

        new_job = QGroupBox("New job")
        form = QFormLayout(new_job)
        self.media_path = QLineEdit(placeholderText="Paste a local file path")
        form.addRow("Video or audio file", row(self.media_path, button("Browse…", self.browse)))
        self.media_path.setAccessibleName("Video or audio file")
        self.source = LanguageField([("Auto-detect", "auto"), *LANGUAGES])
        self.target = LanguageField([LANGUAGES[0], ("Transcription only", ""), *LANGUAGES[1:]])
        form.addRow("Audio language", self.source)
        form.addRow("Translate into", self.target)
        self.provider = select([
            (name if self.system["providers"][key] else f"{name} (unavailable)", key) for key, name in PROVIDERS.items()
        ])
        preferred = next((key for key, available in self.system["providers"].items() if available), "claude")
        self.provider.setCurrentIndex(self.provider.findData(preferred))
        self.provider.currentIndexChanged.connect(lambda: self.options.update(model=""))
        cli_label = label("Translation CLI")
        cli_label.setBuddy(self.provider)
        self.provider.setToolTip("The selected CLI receives transcript text and nearby OCR text when enabled.")
        form.addRow(cli_label, self.provider)

        def toggle_provider():
            visible = self.target.choice.currentData() != ""
            cli_label.setVisible(visible)
            self.provider.setVisible(visible)

        self.target.choice.currentIndexChanged.connect(toggle_provider)
        self.gpu = QCheckBox("Use GPU for Whisper", checked=True)
        self.ocr = QCheckBox("Read burned-in subtitles")
        self.beside = QCheckBox("Save subtitles beside the source", checked=True)
        for control in (self.gpu, self.ocr, self.beside):
            form.addRow(control)
        form.addRow(button("Names and CLI settings…", self.edit_options))
        self.start_button = button("Start job", self.create_job)
        form.addRow(self.start_button)
        layout.addWidget(new_job)

        history = QGroupBox("Job history")
        self.history = QListWidget(accessibleName="Job history", alternatingRowColors=True)
        self.history.setMinimumHeight(105)
        self.history.currentItemChanged.connect(self.select_job)
        history_layout = QVBoxLayout(history)
        history_layout.addWidget(self.history)
        history_layout.addWidget(button("Save total usage…", self.export_usage), alignment=Qt.AlignmentFlag.AlignLeft)
        layout.addWidget(history, 1)
        panel.setMinimumWidth(326)
        return scroll(panel)

    def workspace(self, executor):
        self.workspace_stack = QStackedWidget()
        empty = QWidget()
        welcome = QVBoxLayout(empty)
        welcome.setContentsMargins(28, 24, 28, 24)
        welcome.addStretch(1)
        welcome.addWidget(heading("Start with a video or audio file", 18))
        welcome.addWidget(label("Transcribe the audio, then review subtitle wording alongside frames from the scene.", wrap=True))
        welcome.addWidget(button("Choose video or audio…", self.browse), alignment=Qt.AlignmentFlag.AlignLeft)
        welcome.addStretch(2)
        self.workspace_stack.addWidget(empty)

        self.tabs = QTabWidget()
        self.cue_review = CueReview(self.jobs, executor)
        self.usage = UsageView(self.export_report)
        self.activity = QPlainTextEdit(readOnly=True, accessibleName="Job activity")
        self.tabs.addTab(self.overview(), "Overview")
        self.tabs.addTab(scroll(self.cue_review), "Review a cue")
        self.tabs.addTab(self.usage, "AI usage")
        self.tabs.addTab(self.activity, "Activity")
        self.workspace_stack.addWidget(self.tabs)
        return self.workspace_stack

    def overview(self):
        panel = QWidget()
        view = QVBoxLayout(panel)
        view.setContentsMargins(18, 18, 18, 18)
        self.title = heading("", 17)
        self.job_details = label(wrap=True)
        view.addWidget(self.title)
        view.addWidget(self.job_details)

        run = QGroupBox("Progress")
        progress = QVBoxLayout(run)
        self.pipeline = label(wrap=True)
        self.stage = label(wrap=True)
        self.progress = QProgressBar(accessibleName="Job progress")
        self.job_error = label(wrap=True)
        self.pause = button("Pause job", self.pause_job)
        self.resume = button("Resume job…", self.resume_job)
        progress.addWidget(self.pipeline)
        progress.addWidget(self.stage)
        progress.addWidget(self.progress)
        progress.addWidget(self.job_error)
        actions = row(self.pause, self.resume)
        actions.addStretch(1)
        progress.addLayout(actions)
        view.addWidget(run)

        exports = QGroupBox("Subtitles")
        outputs = QVBoxLayout(exports)
        self.output_info = label(wrap=True)
        output_row = QHBoxLayout()
        self.exports = {}
        for key, name in (("source", "Original SRT…"), ("translated", "Translated SRT…"), ("alignment", "Timing comparison…")):
            self.exports[key] = button(name, lambda checked=False, kind=key: self.export_output(kind))
            output_row.addWidget(self.exports[key])
        output_row.addStretch(1)
        outputs.addLayout(output_row)
        outputs.addWidget(self.output_info)
        view.addWidget(exports)
        view.addStretch(1)
        return scroll(panel)

    def show_error(self, exc):
        QMessageBox.warning(self, "Subtitle Workbench", redact(exc))

    def browse(self):
        path, _ = QFileDialog.getOpenFileName(self, "Choose video or audio", "", MEDIA_FILTER)
        if path:
            self.media_path.setText(path)
            self.start_button.setFocus()

    def edit_options(self):
        dialog = QDialog(self, windowTitle="Names and CLI settings")
        dialog.resize(530, 390)
        layout = QFormLayout(dialog)
        glossary = QPlainTextEdit(self.options["glossary"], placeholderText="Yağmur\nMelek")
        glossary.setToolTip("One name per line. Use Name = preferred spelling as needed. Nearby names.json is also loaded.")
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
        controls.accepted.connect(dialog.accept)
        controls.rejected.connect(dialog.reject)
        return controls

    def models_for(self, provider):
        if provider == "claude":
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
                "ocr": self.ocr.isChecked(), "beside": self.beside.isChecked(),
            }
            self.job_id = self.jobs.create(data)["id"]
        except UI_ERRORS as exc:
            self.show_error(exc)
        else:
            self.refresh()
            self.tabs.setCurrentIndex(0)

    def select_job(self, item, _previous):
        if item is not None:
            self.job_id = item.data(Qt.ItemDataRole.UserRole)
            self.refresh()

    def selected_job(self):
        with self.jobs.lock:
            return self.jobs.view(self.jobs.get(self.job_id))

    def refresh(self):
        try:
            self.refresh_model()
            jobs = self.jobs.list()
            if self.job_id is None and jobs:
                self.job_id = jobs[0]["id"]
            self.refresh_history(jobs)
            self.workspace_stack.setCurrentIndex(int(self.job_id is not None))
            if self.job_id is not None:
                self.show_job(self.selected_job())
        except UI_ERRORS as exc:
            self.system_text.setText(redact(exc))

    def refresh_model(self):
        system = self.system
        if not system["model_ready"]:
            model = self.model_download.status()
            system["model_ready"] = model["state"] == "ready"
            transferring = model["state"] == "downloading"
            mib = 1024 ** 2
            self.model_status.setText(model["error"] or (
                f"{model['received_bytes'] / mib:.0f} of {model['total_bytes'] / mib:.0f} MiB"
                if transferring else f"Model required · {model['total_bytes'] / 1024 ** 3:.2f} GiB"
            ))
            self.model_progress.setVisible(transferring)
            self.model_progress.setRange(0, 1000)
            self.model_progress.setValue(round(1000 * model["received_bytes"] / max(model["total_bytes"], 1)))
            self.model_get.setEnabled(not transferring)
            self.model_import.setEnabled(not transferring)
        self.model_panel.setVisible(not system["model_ready"])
        missing = [name for key, name in (("ffmpeg_ready", "FFmpeg"), ("whisper_ready", "whisper-cli"), ("model_ready", "Whisper model")) if not system[key]]
        installed = [PROVIDERS[key] for key, available in system["providers"].items() if available]
        self.system_text.setText(
            "Setup required · " + ", ".join(missing) if missing else "Whisper ready · " + (", ".join(installed) or "No translation CLI found")
        )

    def download_model(self):
        try:
            self.model_download.start()
            self.refresh_model()
        except UI_ERRORS as exc:
            self.show_error(exc)

    def import_model(self):
        source, _ = QFileDialog.getOpenFileName(self, "Choose the Whisper large-v3-turbo model", "", "Whisper model (*.bin)")
        if source:
            try:
                self.model_download.install_local(Path(source))
                self.refresh_model()
            except UI_ERRORS as exc:
                self.show_error(exc)

    def refresh_history(self, jobs):
        rows = [(job["id"], job["title"], job["status"]) for job in jobs]
        if rows == self.history_rows and (item := self.history.currentItem()) and item.data(Qt.ItemDataRole.UserRole) == self.job_id:
            return
        self.history_rows = rows
        self.history.blockSignals(True)
        try:
            self.history.clear()
            for job_id, title, status in rows:
                item = QListWidgetItem(f"{title}  ·  {STATUSES.get(status, status)}")
                item.setToolTip(title)
                item.setData(Qt.ItemDataRole.UserRole, job_id)
                self.history.addItem(item)
                if job_id == self.job_id:
                    self.history.setCurrentItem(item)
        finally:
            self.history.blockSignals(False)

    def show_job(self, job):
        self.title.setText(job["title"])
        elapsed = job["active_seconds"] + (time.time() - job["started"] if job["started"] else 0)
        source = "Auto-detect" if job["source"] == "auto" else job["source"].upper()
        language = f"{source} → {job['target'].upper()}" if job["target"] else source
        self.job_details.setText(f"{STATUSES[job['status']]}  ·  {language}  ·  {duration(job['duration'])} media  ·  {duration(elapsed)} active")
        steps = [("inspect", "Inspect"), ("transcribe", "Whisper")]
        if job["ocr"]:
            steps.append(("ocr", "Read burned text"))
        if job["target"]:
            steps.append(("translate", "Translate"))
        steps.append(("export", "Export"))
        self.pipeline.setText("  ›  ".join(f"[{title}]" if stage == job["stage"] and job["status"] != "complete" else title for stage, title in steps))
        self.stage.setText(job["detail"])
        self.progress.setRange(0, max(1, job["total"]))
        self.progress.setValue(job["total"] if job["status"] == "complete" else job["done"])
        self.job_error.setText(job["error"] or "")
        self.job_error.setVisible(bool(job["error"]))
        self.pause.setVisible(job["status"] in {"queued", "running"})
        self.resume.setVisible(job["status"] in {"paused", "failed"})
        self.show_outputs(job)
        self.cue_review.show_job(job)
        self.tabs.setTabEnabled(1, bool(job["cues"]))
        self.usage.show_job(job)
        log = job["log"][-40:]
        state = (job["id"], log)
        if state != self.activity_rows:
            self.activity_rows = state
            self.activity.setPlainText("\n".join(
                f"{datetime.fromtimestamp(entry['time']):%H:%M:%S}  {entry['text']}" for entry in reversed(log)
            ) or "No activity yet.")

    def show_outputs(self, job):
        for key, control in self.exports.items():
            control.setEnabled(bool(job["alignment"] if key == "alignment" else job["outputs"].get(key)))
        details = [f"{job['cues']:,} cues" if job["cues"] else "Tracks appear as soon as they’re available."]
        if alignment := job["alignment"]:
            details.append(f"{alignment['matched']} close matches across {job['ocr_cues']} OCR cues. {alignment['over_2_seconds']} start over 2 seconds apart.")
        if job["flags"]:
            details.append(f"{len(job['flags'])} name mentions flagged. Cue IDs are in the job report.")
        elif job["names_count"]:
            details.append(f"{job['names_count']} glossary entries loaded.")
        if job["exported"]:
            details.append("Saved beside the source: " + ", ".join(Path(path).name for path in job["exported"].values()))
        self.output_info.setText("\n".join(details))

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
        options = TranslationOptions(self.system["providers"], job, self.models_for, primary=True)
        if job["target"]:
            layout.addWidget(options)
        skip = QCheckBox("Skip OCR for this job")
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
            destination, _ = QFileDialog.getSaveFileName(self, "Save output", name, file_filter)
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
    application = QApplication(["Subtitle Workbench"])
    application.setApplicationName("Subtitle Workbench")
    executor = ThreadPoolExecutor(max_workers=3, thread_name_prefix="scene-frame")
    try:
        window = Workbench(jobs, model_download, executor)
        window.show()
        return application.exec()
    finally:
        jobs.stop()
        model_download.stop()
        executor.shutdown(cancel_futures=True)
