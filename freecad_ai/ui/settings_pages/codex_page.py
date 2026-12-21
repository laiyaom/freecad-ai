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
