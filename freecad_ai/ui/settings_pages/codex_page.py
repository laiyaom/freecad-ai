"""ChatGPT subscription defaults and availability."""

from ..compat import QtCore, QtWidgets
from ..codex_models import subscription_catalog, fill_model_combo, fill_effort_combo
from ...i18n import translate
from .base import SettingsPage


class SubscriptionPage(SettingsPage):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._models = None
        self._configured_model = ""
        self.catalog = subscription_catalog()
        self.catalog.changed.connect(self._catalog_changed)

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
        self.refresh_btn.clicked.connect(lambda: self.catalog.refresh(force=True))
        self.status_label = QtWidgets.QLabel()
        self.status_label.setWordWrap(True)
        self.status_label.setTextFormat(QtCore.Qt.PlainText)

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
        self._catalog_changed()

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
        self.status_label.setVisible(enabled)
        self.model_combo.setEnabled(enabled)
        self.effort_combo.setEnabled(enabled and self.effort_combo.count() > 1)
        self.refresh_btn.setEnabled(enabled and self.catalog.worker is None)

    def _on_model_changed(self, index):
        self._sync_efforts(self.effort_combo.currentData() if self._models is not None else "")

    def _sync_efforts(self, selected):
        fill_effort_combo(self.effort_combo, self._models, self._configured_model,
                          self.model_combo.currentData() or "", selected or "")
        self._update_controls()

    def _refresh_models(self):
        self.catalog.refresh()

    def _catalog_changed(self):
        self.status_label.setText(self.catalog.status)
        self._on_models(self.catalog.models, self.catalog.configured_model)

    def _on_models(self, models, configured_model):
        self._models = models
        self._configured_model = configured_model
        fill_model_combo(self.model_combo, models, self.model_combo.currentData() or "")
        self._sync_efforts(self.effort_combo.currentData())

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
