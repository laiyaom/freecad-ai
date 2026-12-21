"""The workbench's Settings dialog (gear button, FreeCADAI_OpenSettings).

The shared preferences pages own each field; Save writes only changes.
The chat settings present connection and behavior pages as tabs.
"""

from .compat import QtCore, QtWidgets
from ..i18n import translate
from ..config import get_config, is_untouched_preset, notify_config_changed, save_current_config
from .provider_section import ProviderSection
from .settings_pages import BehaviorPage, McpPage, ProviderPage, ToolsPage
from .settings_pages.codex_page import SubscriptionPage

QDialog = QtWidgets.QDialog
QVBoxLayout = QtWidgets.QVBoxLayout
QHBoxLayout = QtWidgets.QHBoxLayout
QPushButton = QtWidgets.QPushButton

QMessageBox = QtWidgets.QMessageBox


class SettingsDialog(QDialog):
    """Configuration dialog for FreeCAD AI."""

    def __init__(self, parent=None, *, codex_only=False, tabbed=False):
        super().__init__(parent)
        self.setWindowTitle(translate("SettingsDialog", "FreeCAD AI Settings"))
        self.setMinimumHeight(400)
        self._build_ui(codex_only, tabbed)
        # Reserve the vertical scrollbar and use the layout's translated size.
        areas = self.findChildren(QtWidgets.QScrollArea)
        body_width = max((a.widget().minimumSizeHint().width() for a in areas), default=0)
        width = max(self.sizeHint().width(), body_width + 56)
        self.setMinimumWidth(width)
        w, h = self._saved_size() or (width, 700)
        avail = self.screen().availableGeometry()
        self.resize(max(width, min(w, avail.width())),
                    max(self.minimumHeight(), min(h, avail.height())))
        self._opened_size = (self.width(), self.height())
        self._load_from_config()

    @staticmethod
    def _saved_size():
        """The remembered (w, h), or None for a missing or hand-mangled value."""
        size = get_config().settings_dialog_size
        if (isinstance(size, list) and len(size) == 2
                and all(isinstance(v, int) and not isinstance(v, bool) and v > 0
                        for v in size)):
            return tuple(size)
        return None

    def _remember_size(self) -> bool:
        """Put a user-changed size into the config. True if it changed."""
        size = [self.width(), self.height()]
        cfg = get_config()
        if tuple(size) == self._opened_size or cfg.settings_dialog_size == size:
            return False
        cfg.settings_dialog_size = size
        return True

    def done(self, result):
        """Remember the size on every close: OK, Cancel, Esc or the X.

        OK has already folded it into its own save, so this writes only
        when nothing else did.
        """
        if self._remember_size():
            save_current_config()
        super().done(result)

    def _build_ui(self, codex_only, tabbed):
        outer_layout = QVBoxLayout(self)

        self.codex_page = SubscriptionPage() if tabbed else None
        self.provider_page = None
        if not codex_only:
            self.provider_page = ProviderPage()
            self.provider_section = self.provider_page.section
            self.provider_page.busyChanged.connect(
                lambda busy: (self.save_btn.setEnabled(not busy),
                              self.cancel_btn.setEnabled(not busy)))

        self.behavior_page = BehaviorPage(codex_only=codex_only, compact=tabbed)
        self.tools_page = ToolsPage(codex_only=codex_only, compact=tabbed)
        self.tools_page.closeHostRequested.connect(
            lambda save: self._on_close_requested(save))
        self.mcp_page = McpPage(codex_only=codex_only, compact=tabbed)

        if codex_only or tabbed:
            outer_layout.setContentsMargins(12, 12, 12, 12)
            outer_layout.setSpacing(12)
            tabs = QtWidgets.QTabWidget()
            for page, title in (
                (self.codex_page, "Subscription"),
                (self.provider_page, "API Providers"),
                (self.behavior_page, "General"),
                (self.tools_page, "Tools && Skills"),
                (self.mcp_page, "MCP Servers"),
            ):
                if page is not None:
                    tabs.addTab(self._scroll_pages([page], compact=True),
                                translate("SettingsDialog", title))
            if tabbed and get_config().chat_backend == "provider" and self.provider_page is not None:
                tabs.setCurrentIndex(1)
            outer_layout.addWidget(tabs, 1)
        else:
            outer_layout.addWidget(self._scroll_pages(self._pages()), 1)

        btn_layout = QHBoxLayout()
        btn_layout.addStretch()

        self.save_btn = QPushButton(translate("SettingsDialog", "Save"))
        self.save_btn.setStyleSheet(
            "QPushButton { padding: 6px 24px; font-weight: bold; }"
        )
        self.save_btn.clicked.connect(self._save)
        btn_layout.addWidget(self.save_btn)

        self.cancel_btn = QPushButton(translate("SettingsDialog", "Cancel"))
        self.cancel_btn.clicked.connect(self.reject)
        btn_layout.addWidget(self.cancel_btn)

        if codex_only or tabbed:
            for button in (self.save_btn, self.cancel_btn):
                button.setStyleSheet("QPushButton { padding: 5px 16px; min-width: 88px; }")
                button.ensurePolished()
            width = max(self.save_btn.sizeHint().width(), self.cancel_btn.sizeHint().width())
            self.save_btn.setFixedWidth(width)
            self.cancel_btn.setFixedWidth(width)
            self.save_btn.setDefault(True)
        outer_layout.addLayout(btn_layout)

    @staticmethod
    def _scroll_pages(pages, compact=False):
        scroll = QtWidgets.QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QtWidgets.QFrame.NoFrame)
        content = QtWidgets.QWidget()
        layout = QVBoxLayout(content)
        margin = 12 if compact else 0
        layout.setContentsMargins(margin, margin, margin, margin)
        for page in pages:
            layout.addWidget(page)
        if compact:
            layout.addStretch()
            scroll.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarAlwaysOff)
        scroll.setWidget(content)
        return scroll

    def _pages(self):
        pages = (self.behavior_page, self.tools_page, self.mcp_page)
        pages = (self.provider_page,) + pages if self.provider_page is not None else pages
        return (self.codex_page,) + pages if getattr(self, "codex_page", None) is not None else pages

    def _load_from_config(self):
        cfg = get_config()
        for page in self._pages():
            # A page that cannot show the config (say a hand-edited
            # "rerank_top_n": "8") keeps its baseline None and writes
            # nothing; the others must still open and save. Same rule as
            # the Preferences pages (_PrefsPageBase._load).
            try:
                page.load(cfg)
            except Exception as e:
                try:
                    import FreeCAD
                    FreeCAD.Console.PrintError(
                        f"FreeCAD AI: {type(page).__name__} settings failed "
                        f"to load: {e}\n")
                except ImportError:
                    pass

    @staticmethod
    def _profiles_missing_base_url(profiles) -> list:
        """Sorted labels of profiles with no Base URL, which cannot work.

        LLMClient builds every request URL as base_url + a path, so a blank
        one yields a relative path and a network error nowhere near the
        cause. Resolution deliberately does not substitute the provider
        preset here — a silent substitution is issue #75's shape — so the
        blank has to be surfaced instead.
        """
        return sorted(
            label for label, prof in profiles.items()
            if not is_untouched_preset(label, prof)
            and not (getattr(prof, "base_url", "") or "").strip())

    def _confirm_incomplete_profiles(self, profiles) -> bool:
        """Ask before saving a profile that cannot work. True to proceed.

        Covers both ways a Base URL is unusable — blank, or still carrying a
        preset placeholder — in a single question, so a config with one of
        each is not two dialogs deep before it can be saved.

        A question rather than a refusal: a config may already carry a
        half-filled profile the user never selects, and blocking OK on it
        would strand every unrelated setting in this dialog.
        """
        problems = []
        blank = self._profiles_missing_base_url(profiles)
        if blank:
            problems.append(translate(
                "SettingsDialog",
                "No Base URL is set for: %s.") % ", ".join(blank))
        unfilled = ProviderSection._profiles_with_url_placeholder(profiles)
        if unfilled:
            problems.append(translate(
                "SettingsDialog",
                "The Base URL for %s still contains a placeholder such as "
                "{ACCOUNT_ID}. Replace it with the value from your provider "
                "account.") % ", ".join(unfilled))
        if not problems:
            return True
        return QMessageBox.question(
            self,
            translate("SettingsDialog", "Profile cannot be used as set up"),
            "\n\n".join(problems) + "\n\n" + translate(
                "SettingsDialog",
                "Requests made with such a profile fail with a connection "
                "error rather than a clear message. Save anyway?"),
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No) == QMessageBox.Yes

    def _on_close_requested(self, save):
        """A page's editor prompt: Save → the OK path, Discard → Cancel."""
        if save:
            self._save()
        else:
            self.reject()

    def _save(self):
        """OK: veto check, every page's changes, one save, one notify."""
        if self.provider_page is not None:
            section = self.provider_page.section
            section.commit()
            if not self._confirm_incomplete_profiles(section.profiles()):
                return
        cfg = get_config()
        # Provider follows Tools so the explicit reranker choice wins.
        for page in (self.behavior_page, self.tools_page, self.mcp_page,
                     self.provider_page, getattr(self, "codex_page", None)):
            if page is not None:
                page.apply_to(cfg)
        self._remember_size()  # one write for OK, not a second in done()
        save_current_config()
        notify_config_changed()
        for page in self._pages():
            page.after_save(cfg)
        self.accept()
