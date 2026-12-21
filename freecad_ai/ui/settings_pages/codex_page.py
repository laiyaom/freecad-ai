"""ChatGPT subscription availability in the chat connection picker."""

from ..compat import QtWidgets
from ...i18n import translate
from .base import SettingsPage


class SubscriptionPage(SettingsPage):
    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QtWidgets.QVBoxLayout(self)
        self.chatgpt_check = QtWidgets.QCheckBox(
            translate("SettingsDialog", "ChatGPT"))
        layout.addWidget(self.chatgpt_check)
        layout.addStretch()

    def _show(self, cfg, label):
        self.chatgpt_check.setChecked(cfg.subscription_enabled)

    def _values(self):
        return {"subscription_enabled": self.chatgpt_check.isChecked()}

    def apply_to(self, cfg):
        if not self.is_dirty():
            return
        super().apply_to(cfg)
        if not cfg.subscription_enabled and cfg.chat_backend == "codex":
            cfg.chat_backend = "none"
            cfg.active_profile = ""
        elif cfg.subscription_enabled and cfg.chat_backend == "none":
            cfg.chat_backend = "codex"
