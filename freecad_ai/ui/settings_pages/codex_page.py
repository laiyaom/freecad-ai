"""ChatGPT subscription defaults and availability."""

from ..compat import QtCore, QtWidgets
from ..codex_models import CodexModelsWorker, fill_model_combo, fill_effort_combo
from ...i18n import translate
from .base import SettingsPage


class SubscriptionPage(SettingsPage):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._models = None
        self._configured_model = ""
        self._worker = None

        layout = QtWidgets.QVBoxLayout(self)
        self.chatgpt_check = QtWidgets.QCheckBox(
            translate("SettingsDialog", "ChatGPT"))
        layout.addWidget(self.chatgpt_check)

        self.model_combo = QtWidgets.QComboBox()
        self.effort_combo = QtWidgets.QComboBox()
        for combo in (self.model_combo, self.effort_combo):
            combo.setSizeAdjustPolicy(QtWidgets.QComboBox.AdjustToMinimumContentsLengthWithIcon)
            combo.setMinimumContentsLength(12)
        self.refresh_btn = QtWidgets.QPushButton(translate("SettingsDialog", "Refresh"))
        self.refresh_btn.clicked.connect(self._refresh_models)
        self.status_label = QtWidgets.QLabel()
        self.status_label.setWordWrap(True)

        form = QtWidgets.QFormLayout()
        model_row = QtWidgets.QHBoxLayout()
        model_row.addWidget(self.model_combo, 1)
        model_row.addWidget(self.refresh_btn)
        form.addRow(translate("SettingsDialog", "Default model:"), model_row)
        form.addRow(translate("SettingsDialog", "Default reasoning effort:"), self.effort_combo)
        layout.addLayout(form)
        layout.addWidget(self.status_label)
        layout.addStretch()

        self.chatgpt_check.toggled.connect(self._on_enabled)
        self.model_combo.currentIndexChanged.connect(self._on_model_changed)

    def _show(self, cfg, label):
        self.chatgpt_check.setChecked(cfg.subscription_enabled)
        fill_model_combo(self.model_combo, self._models, cfg.codex_model)
        self._sync_efforts(cfg.codex_reasoning_effort)
        self._update_controls()

    def showEvent(self, event):
        super().showEvent(event)
        if self.chatgpt_check.isChecked() and self._models is None:
            self._refresh_models()

    def _on_enabled(self, enabled):
        self._update_controls()
        if enabled and self.isVisible() and self._models is None:
            self._refresh_models()

    def _update_controls(self):
        enabled = self.chatgpt_check.isChecked()
        self.model_combo.setEnabled(enabled)
        self.effort_combo.setEnabled(enabled and self.effort_combo.count() > 1)
        self.refresh_btn.setEnabled(enabled and self._worker is None)

    def _on_model_changed(self, index):
        self._sync_efforts(self.effort_combo.currentData() if self._models is not None else "")

    def _sync_efforts(self, selected):
        fill_effort_combo(self.effort_combo, self._models, self._configured_model,
                          self.model_combo.currentData() or "", selected or "")
        self._update_controls()

    def _refresh_models(self):
        if not self.chatgpt_check.isChecked() or self._worker is not None:
            return
        self.status_label.setText(translate("SettingsDialog", "Loading models…"))
        worker = CodexModelsWorker(self, ("codex", None))
        self._worker = worker
        self._update_controls()
        worker.models_ready.connect(self._on_models)
        worker.error_occurred.connect(self._on_error)
        worker.finished.connect(self._on_finished)
        worker.start()

    @QtCore.Slot(object, str)
    def _on_models(self, models, configured_model):
        self._models = models
        self._configured_model = configured_model
        fill_model_combo(self.model_combo, models, self.model_combo.currentData() or "")
        self._sync_efforts(self.effort_combo.currentData())
        self.status_label.clear()

    @QtCore.Slot(str)
    def _on_error(self, message):
        self.status_label.setText(message)

    @QtCore.Slot()
    def _on_finished(self):
        if self._worker is not None:
            self._worker.deleteLater()
            self._worker = None
        self._update_controls()

    def stop_refresh(self):
        # The dialog can be deleted immediately after closing. Interrupt and
        # join the catalog worker before Qt destroys its parent.
        if self._worker is not None:
            self._worker.requestInterruption()
            self._worker.wait()
            self._on_finished()

    def _values(self):
        return {
            "subscription_enabled": self.chatgpt_check.isChecked(),
            "codex_model": self.model_combo.currentData() or "",
            "codex_reasoning_effort": self.effort_combo.currentData() or "",
        }

    def apply_to(self, cfg):
        if not self.is_dirty():
            return
        super().apply_to(cfg)
        if not cfg.subscription_enabled and cfg.chat_backend == "codex":
            cfg.chat_backend = "none"
            cfg.active_profile = ""
        elif cfg.subscription_enabled and cfg.chat_backend == "none":
            cfg.chat_backend = "codex"
