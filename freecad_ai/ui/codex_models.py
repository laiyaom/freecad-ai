"""Shared model catalog and selectors for ChatGPT subscription access."""

from .compat import QtCore, QtWidgets


class CodexModelsWorker(QtCore.QThread):
    models_ready = QtCore.Signal(object, str, str)
    error_occurred = QtCore.Signal(str)

    def __init__(self, parent, key):
        super().__init__(parent)
        self.key = key

    def run(self):
        from ..llm.codex_subscription import CodexAppServer, CodexInterrupted
        try:
            with CodexAppServer(self.isInterruptionRequested, api_key=self.key[1]) as server:
                account = server.account
                identity = " · ".join(str(v) for v in (
                    account.get("email"), account.get("planType")) if v)
                models = server.list_models()
                configured_model = server.configured_model()
            self.models_ready.emit(models, configured_model, identity)
        except CodexInterrupted:
            pass
        except Exception as e:
            self.error_occurred.emit(str(e))


class SubscriptionCatalog(QtCore.QObject):
    """One account query at a time, shared by both settings hosts and chat."""

    changed = QtCore.Signal()

    def __init__(self, app):
        super().__init__(app)
        self.worker = None
        self.models = None
        self.configured_model = ""
        self.status = ""
        app.aboutToQuit.connect(self.stop)

    def refresh(self, force=False):
        if self.worker or (self.models is not None and not force):
            return
        self.worker = CodexModelsWorker(self, ("codex", None))
        self.worker.models_ready.connect(self._ready)
        self.worker.error_occurred.connect(self._failed)
        self.worker.finished.connect(self._finished)
        self.status = "Checking ChatGPT connection…"
        self.changed.emit()
        self.worker.start()

    @QtCore.Slot(object, str, str)
    def _ready(self, models, configured_model, identity):
        self.models = models
        self.configured_model = configured_model
        self.status = "Connected" + (f" · {identity}" if identity else "")

    @QtCore.Slot(str)
    def _failed(self, message):
        self.status = f"Connection check failed: {message}"
        self.models = None
        self.configured_model = ""

    @QtCore.Slot()
    def _finished(self):
        self.worker.deleteLater()
        self.worker = None
        self.changed.emit()

    def stop(self):
        if self.worker:
            self.worker.requestInterruption()
            self.worker.wait()


def subscription_catalog():
    app = QtWidgets.QApplication.instance()
    if not hasattr(app, "_freecad_ai_catalog"):
        app._freecad_ai_catalog = SubscriptionCatalog(app)
    return app._freecad_ai_catalog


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
        elif selected:
            combo.addItem(selected, selected)
        combo.setCurrentIndex(max(0, combo.findData(selected)))
    finally:
        combo.blockSignals(previous)
    return combo.currentData() or ""
