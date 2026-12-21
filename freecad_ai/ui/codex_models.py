"""Shared model catalog and selectors for ChatGPT subscription access."""

from .compat import QtCore


class CodexModelsWorker(QtCore.QThread):
    models_ready = QtCore.Signal(object, str)
    error_occurred = QtCore.Signal(str)

    def __init__(self, parent, key):
        super().__init__(parent)
        self.key = key

    def run(self):
        from ..llm.codex_subscription import CodexAppServer, CodexInterrupted
        try:
            with CodexAppServer(self.isInterruptionRequested, api_key=self.key[1]) as server:
                models = server.list_models()
                configured_model = server.configured_model()
            self.models_ready.emit(models, configured_model)
        except CodexInterrupted:
            pass
        except Exception as e:
            self.error_occurred.emit(str(e))


def fill_model_combo(combo, models, selected):
    """Show canonical IDs, retaining a saved value while the catalog loads."""
    previous = combo.blockSignals(True)
    try:
        combo.clear()
        combo.addItem("Codex default", "")
        for model in models or []:
            combo.addItem(model["model"], model["model"])
            combo.setItemData(combo.count() - 1, model.get("displayName", model["model"]),
                              QtCore.Qt.ToolTipRole)
        if selected and combo.findData(selected) < 0:
            title = selected if models is None else f"{selected} (not listed)"
            combo.addItem(title, selected)
        combo.setCurrentIndex(combo.findData(selected))
    finally:
        combo.blockSignals(previous)


def fill_effort_combo(combo, models, configured_model, selected_model, selected):
    """Show the efforts supported by the selected account model."""
    model_id = selected_model or configured_model
    model = next((m for m in models or []
                  if m["model"] == model_id
                  or (not model_id and m.get("isDefault"))), None)
    previous = combo.blockSignals(True)
    try:
        combo.clear()
        combo.addItem("Default", "")
        combo.setItemData(0, "Use Codex's configured reasoning effort.", QtCore.Qt.ToolTipRole)
        if model:
            for option in model.get("supportedReasoningEfforts", []):
                effort = option["reasoningEffort"]
                combo.addItem(effort, effort)
                combo.setItemData(combo.count() - 1, option.get("description", ""),
                                  QtCore.Qt.ToolTipRole)
        elif models is None and selected:
            combo.addItem(selected, selected)
        combo.setCurrentIndex(max(0, combo.findData(selected)))
    finally:
        combo.blockSignals(previous)
    return combo.currentData() or ""
