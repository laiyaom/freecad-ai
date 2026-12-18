"""Authentication settings for the Codex chat backend."""

from ..compat import QtWidgets
from ...i18n import translate
from .base import SettingsPage


class CodexPage(SettingsPage):
    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QtWidgets.QVBoxLayout(self)

        subscription = QtWidgets.QGroupBox("ChatGPT Subscription")
        subscription_layout = QtWidgets.QVBoxLayout(subscription)
        note = QtWidgets.QLabel(
            "Uses your existing Codex login. Run codex login to sign in "
            "with your ChatGPT account.")
        note.setWordWrap(True)
        subscription_layout.addWidget(note)
        layout.addWidget(subscription)

        note = QtWidgets.QLabel(translate(
            "SettingsDialog", "Choose Codex · Subscription, the model and reasoning effort in the chat panel."))
        note.setWordWrap(True)
        layout.addWidget(note)
        layout.addStretch()

    def _show(self, cfg, label):
        pass


class CodexApiPage(SettingsPage):
    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        api = QtWidgets.QGroupBox("Codex API")
        api_layout = QtWidgets.QFormLayout(api)
        self.api_key_edit = QtWidgets.QLineEdit()
        self.api_key_edit.setEchoMode(QtWidgets.QLineEdit.Password)
        self.api_key_edit.setPlaceholderText("sk-… or file:/path")
        self.api_key_edit.setToolTip(
            "Supports a literal API key, file:/path, or cmd:command.")
        api_layout.addRow("API Key", self.api_key_edit)
        note = QtWidgets.QLabel(
            "Uses API usage billing. The subscription login is preserved.")
        note.setWordWrap(True)
        api_layout.addRow(note)
        layout.addWidget(api)

    def _show(self, cfg, label):
        self.api_key_edit.setText(cfg.codex_api_key)

    def _values(self):
        return {"codex_api_key": self.api_key_edit.text().strip()}
