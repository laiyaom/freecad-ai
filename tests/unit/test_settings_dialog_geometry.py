"""The Settings dialog must open wide enough to show everything on it.

Geometry is one of the few things no fake-self test can reach: the bug
this guards against (the profile row's Delete button falling off the right
edge) is invisible to every assertion that does not lay real widgets out.
"""

import os

import pytest

# Must be set before the first QApplication is constructed.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6 import QtCore, QtWidgets
except ImportError:
    try:
        from PySide2 import QtCore, QtWidgets  # noqa: F401
    except ImportError:
        pytest.skip("PySide6/PySide2 not available", allow_module_level=True)

from freecad_ai.ui.settings_dialog import SettingsDialog  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    app = QtWidgets.QApplication.instance()
    if app is None:
        app = QtWidgets.QApplication([])
    return app


@pytest.fixture(autouse=True)
def no_subscription_network(monkeypatch):
    from freecad_ai.ui.settings_pages.codex_page import SubscriptionPage
    monkeypatch.setattr(SubscriptionPage, "_refresh_models", lambda self: None)


@pytest.fixture
def dialog(qapp, tmp_config_dir):
    dlg = SettingsDialog()
    dlg.show()
    qapp.processEvents()
    yield dlg
    dlg.close()
    dlg.deleteLater()
    qapp.processEvents()


def _right_edge_in(widget, container):
    return widget.mapTo(
        container, QtCore.QPoint(widget.width(), 0)).x()


@pytest.mark.parametrize(
    "button", ["profile_add_btn", "profile_rename_btn", "profile_delete_btn"])
def test_every_profile_button_is_visible_at_the_default_size(dialog, button):
    # Delete is the rightmost and so the first to be clipped, but the row is
    # translated: in another locale a different one runs off the edge first.
    btn = getattr(dialog.provider_section, button)
    assert _right_edge_in(btn, dialog) <= dialog.width(), (
        "%s extends past the dialog's right edge" % button)


def test_the_default_size_is_at_least_what_the_layout_asks_for(dialog):
    # The regression was a hardcoded resize() that had fallen behind the
    # content it was sizing, so compare against the layout's own answer
    # rather than against another constant.
    assert dialog.width() >= dialog.sizeHint().width()


def test_the_content_fits_without_a_horizontal_scrollbar(dialog):
    areas = dialog.findChildren(QtWidgets.QScrollArea)
    assert areas, "expected the settings body to be scrollable"
    for area in areas:
        assert (area.horizontalScrollBar().isVisible() is False
                or area.widget().sizeHint().width()
                <= area.viewport().width()), (
            "settings content is wider than its viewport")


def test_connection_tabs_fit_and_save_openai_api_key(qapp, tmp_config_dir):
    from freecad_ai.config import get_config
    cfg = get_config()
    cfg.chat_backend = "codex"
    dlg = SettingsDialog(tabbed=True)
    try:
        dlg.show()
        qapp.processEvents()
        tabs = dlg.findChild(QtWidgets.QTabWidget)
        assert tabs.count() == 5
        assert dlg.save_btn.width() == dlg.cancel_btn.width()
        for i in range(tabs.count()):
            tabs.setCurrentIndex(i)
            qapp.processEvents()
            area = tabs.widget(i)
            assert area.widget().width() <= area.viewport().width()
            assert area.horizontalScrollBar().maximum() == 0
        assert not dlg.codex_page.findChildren(QtWidgets.QLineEdit)
        section = dlg.provider_section
        api_edit = section.api_key_edit
        assert not api_edit.isVisible()
        tabs.setCurrentIndex(1)
        qapp.processEvents()
        assert section.profile_combo.currentIndex() == -1
        assert not section.profile_active_check.isChecked()
        assert not api_edit.isVisible()
        assert section.profile_combo.count() == len(cfg.profiles)
        assert section.profile_combo.findText("Codex") == -1
        section.profile_combo.setCurrentIndex(section.profile_combo.findData("openai"))
        qapp.processEvents()
        assert api_edit.isVisible()
        assert section.current_provider_name() == "openai"
        assert tabs.widget(1).horizontalScrollBar().maximum() == 0
        assert not section.profile_active_check.isChecked()
        assert section.active_label() == ""
        api_edit.setText("file:/my-api-key")
        dlg._save()
        assert cfg.profiles["openai"].api_key == "file:/my-api-key"
        assert cfg.chat_backend == "codex"
        assert cfg.active_profile == ""
    finally:
        dlg.close()
        dlg.deleteLater()


def test_subscription_toggle_persists_without_selecting_an_api(qapp, tmp_config_dir):
    from freecad_ai.config import get_config, load_config
    cfg = get_config()
    dlg = SettingsDialog(tabbed=True)
    try:
        tabs = dlg.findChild(QtWidgets.QTabWidget)
        assert tabs.tabText(0) == "Subscription"
        checkboxes = dlg.codex_page.findChildren(QtWidgets.QCheckBox)
        assert len(checkboxes) == 1
        check = checkboxes[0]
        assert check.text() == "ChatGPT"
        assert check.isChecked()
        check.setChecked(False)
        dlg._save()
        assert cfg.chat_backend == "none"
        assert not cfg.subscription_enabled
        assert cfg.active_profile == ""
        restored = load_config()
        assert restored.chat_backend == "none"
        assert not restored.subscription_enabled
        assert restored.active_profile == ""
        assert len(restored.profiles) == len(cfg.profiles)
    finally:
        dlg.close()
        dlg.deleteLater()

    dlg = SettingsDialog(tabbed=True)
    try:
        assert not dlg.codex_page.chatgpt_check.isChecked()
        assert dlg.provider_section.profile_combo.currentIndex() == -1
        dlg.codex_page.chatgpt_check.setChecked(True)
        dlg._save()
        assert cfg.subscription_enabled
        assert cfg.chat_backend == "codex"
        assert cfg.active_profile == ""
    finally:
        dlg.close()
        dlg.deleteLater()


def test_subscription_toggle_keeps_selected_api(qapp, tmp_config_dir):
    from freecad_ai.config import get_config
    cfg = get_config()
    cfg.chat_backend = "provider"
    cfg.active_profile = "openai"
    dlg = SettingsDialog(tabbed=True)
    try:
        dlg.codex_page.chatgpt_check.setChecked(False)
        dlg._save()
        assert not cfg.subscription_enabled
        assert cfg.chat_backend == "provider"
        assert cfg.active_profile == "openai"
    finally:
        dlg.close()
        dlg.deleteLater()



def test_subscription_model_and_effort_are_saved_and_follow_the_catalog(qapp, tmp_config_dir):
    from freecad_ai.config import get_config, load_config

    cfg = get_config()
    cfg.codex_model = "first"
    cfg.codex_reasoning_effort = "high"
    dlg = SettingsDialog(tabbed=True)
    catalog = [
        {"model": "first", "supportedReasoningEfforts": [{"reasoningEffort": "high"}]},
        {"model": "second", "supportedReasoningEfforts": [{"reasoningEffort": "medium"}]},
    ]
    try:
        page = dlg.codex_page
        assert page.model_combo.currentData() == "first"
        assert page.effort_combo.currentData() == "high"
        page._on_models(catalog, "first")
        page.model_combo.setCurrentIndex(page.model_combo.findData("second"))
        assert page.effort_combo.findData("high") == -1
        assert page.effort_combo.currentData() == ""
        page.effort_combo.setCurrentIndex(page.effort_combo.findData("medium"))
        assert cfg.codex_model == "first"
        dlg._save()
        assert cfg.codex_model == "second"
        assert cfg.codex_reasoning_effort == "medium"
        saved = load_config()
        assert saved.codex_model == "second"
        assert saved.codex_reasoning_effort == "medium"
    finally:
        dlg.close()
        dlg.deleteLater()
