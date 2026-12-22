"""Main chat dock widget for FreeCAD AI.

Provides the primary user interface: a scrollable chat history,
input field, mode toggle (Plan/Act), and settings access.

LLM calls run in a QThread to keep the UI responsive, with
streaming text pushed via signals. When tools are enabled,
the worker implements an agentic loop: stream response, execute
tool calls on the main thread, feed results back to the LLM.
"""

import copy
from contextlib import contextmanager
import json
import logging
import re
import time
from html import escape as _html_escape

from .compat import QtWidgets, QtCore, QtGui
from ..i18n import translate

QDockWidget = QtWidgets.QDockWidget
QWidget = QtWidgets.QWidget
QVBoxLayout = QtWidgets.QVBoxLayout
QHBoxLayout = QtWidgets.QHBoxLayout
QTextBrowser = QtWidgets.QTextBrowser
QTextEdit = QtWidgets.QTextEdit
QPushButton = QtWidgets.QPushButton
QComboBox = QtWidgets.QComboBox
QLabel = QtWidgets.QLabel
QApplication = QtWidgets.QApplication
Qt = QtCore.Qt
Signal = QtCore.Signal
QThread = QtCore.QThread
Slot = QtCore.Slot
QTextCursor = QtGui.QTextCursor

from ..config import (LOGS_DIR, add_config_listener, compaction_threshold,
                      get_config, notify_config_changed, prune_oldest_files, remove_config_listener,
                      save_current_config)
from ..core.conversation import CodexSession, Conversation
from ..core.executor import extract_code_blocks, extract_truncated_block, execute_code
from ..core.loop_control import (
    reasoning_to_persist, resolve_turn_outcome, should_continue_loop)
from ..extensions.skill_flow import ISOLATED_SKILLS, SkillFlow
from ..core.input_history import InputHistory
from ..core.references import reference_token, references_from_selection
from .message_view import (
    _get_theme_colors,
    get_chat_display_stylesheet,
    get_freecad_mode_name,
    refresh_theme_cache,
    render_message,
    render_message_header,
    render_code_block,
    render_execution_result,
    render_plan_buttons,
    render_tool_call,
    render_truncation_warning,
)
from .code_review_dialog import CodeReviewDialog
from .codex_models import subscription_catalog, fill_model_combo, fill_effort_combo


logger = logging.getLogger(__name__)

# Stop, then this long with the worker still inside a request that
# ignores interruption: the widget stops waiting for it (#104).
_DETACH_AFTER_MS = 2000

# Worker threads still running when FreeCAD quits. Qt deletes a dock's
# children at teardown, and destroying a running QThread is qFatal (exit
# 134). A request blocked in connect or read can outlive the dock by
# minutes, so it leaves the dock's ownership and is held here until the
# process ends (#104).
_KEEP_UNTIL_EXIT = []


def _keep_until_exit(thread):
    thread.setParent(None)
    _KEEP_UNTIL_EXIT.append(thread)


def _render_note(text):
    """A small grey display-only line, e.g. which profile answered."""
    return ('<div style="color: #888; font-size: 9pt; margin: 2px 12px;">'
            f'{_html_escape(text)}</div>')


def _attach_turn_notes(messages, turn_start, notes):
    """Pin this turn's notes to the turn's last assistant message, so the
    re-render (which rebuilds the pane from the messages) keeps them.
    Display only: the API renderers build fresh dicts and never copy the
    field (#104). Idempotent; moves the notes if a later message closes
    the turn, e.g. the summary after an error."""
    if not notes or turn_start is None:
        return
    replies = [m for m in messages[turn_start:] if m.get("role") == "assistant"]
    for msg in replies:
        msg.pop("notes", None)
    if replies:
        replies[-1]["notes"] = list(notes)


# Known binary file magic bytes — prevents misdetecting binary files as text
_BINARY_MAGIC = (
    b"%PDF",          # PDF
    b"PK\x03\x04",    # ZIP, DOCX, XLSX, PPTX, ODT, JAR
    b"PK\x05\x06",    # ZIP (empty archive)
    b"\x89PNG",        # PNG
    b"\xff\xd8\xff",   # JPEG
    b"GIF8",           # GIF
    b"RIFF",           # WEBP, AVI, WAV
    b"\x7fELF",        # ELF binary
    b"\xd0\xcf\x11",   # MS Office legacy (DOC, XLS, PPT)
    b"\x1f\x8b",       # gzip
    b"BZ",             # bzip2
    b"\xfd7zXZ",       # xz
    b"Rar!",           # RAR
    b"\x00\x00\x01\x00",  # ICO
    b"\x00asm",        # WebAssembly
)

# Themes that ship a global QPushButton stylesheet which overrides
# padding/margins and clips the labels of buttons in this dock.
_STYLESHEET_CONFLICT_THEMES = frozenset({"opendark", "openlight"})

def _is_binary_content(data: bytes) -> bool:
    """Detect binary content by magic bytes and null-byte presence."""
    header = data[:8]
    for magic in _BINARY_MAGIC:
        if header[:len(magic)] == magic:
            return True
    if b"\x00" in data[:8192]:
        return True
    return False


def _freecad_log(msg: str):
    """Print a line to FreeCAD's Report View, if FreeCAD is available."""
    try:
        import FreeCAD as _App
        _App.Console.PrintMessage("[FreeCAD AI] {}\n".format(msg))
    except Exception:
        pass


def _run_reranker(cfg, pairs, user_text):
    """Dispatch to the configured reranker method.

    Returns a list of tool names to include. LLM method falls back to
    keyword on any failure (handled inside ``rerank_tools_llm``).
    """
    from ..tools.reranker import rerank_tools, rerank_tools_llm
    if cfg.rerank_method == "llm":
        try:
            from ..llm.client import create_client, resolve_profile, resolve_params
            # Reranking is a classification job: short output, no thinking,
            # deterministic unless the profile itself sets a temperature.
            # Those are call-site properties and stay fixed whichever
            # profile the user points the reranker at.
            if cfg.uses_codex and cfg.utility_profiles.get("rerank") not in cfg.profiles:
                raise ValueError("No reranking API profile selected")
            profile = resolve_profile(cfg, "rerank")
            params = resolve_params(cfg, profile)
            client = create_client(
                cfg, "rerank", max_tokens=1024, thinking="off",
                temperature=params.get("temperature", 0.0))
        except Exception as e:
            _freecad_log("LLM reranker: cannot build client ({}); using keyword".format(e))
            return rerank_tools(
                pairs, user_text,
                top_n=cfg.rerank_top_n,
                pinned=cfg.rerank_pinned_tools,
            )
        return rerank_tools_llm(
            pairs, user_text,
            top_n=cfg.rerank_top_n,
            pinned=cfg.rerank_pinned_tools,
            llm_client=client,
            report=_freecad_log,
        )
    return rerank_tools(
        pairs, user_text,
        top_n=cfg.rerank_top_n,
        pinned=cfg.rerank_pinned_tools,
    )


_ISOLATION_ERROR = ("Use execute_code with a nonempty isolated_label and assign "
                    "result_shape. Live replay is disabled for this turn.")


def _requires_isolation(worker, name, arguments):
    if not getattr(worker, "_isolated_only", False):
        return False
    return (name in {"run_macro", "run_skill_script"} or
            (name == "execute_code" and not arguments.get("isolated_label")))


def _tool_block_reason(worker, name, arguments):
    if _requires_isolation(worker, name, arguments):
        return _ISOLATION_ERROR
    flow = getattr(worker, "_skill_flow", None)
    return flow.blocked(name) if flow else ""


def _flow_result(worker, name, args, success, text):
    flow = getattr(worker, "_skill_flow", None)
    if not flow or (not success and _tool_block_reason(worker, name, args)):
        return text
    before = len(flow.loaded)
    feedback = flow.feedback(name, args, success, text)
    if len(flow.loaded) > before and name != "use_skill":
        worker._emit(worker.fallback_note, "Skill · " + flow.loaded[-1])
    return feedback


def _tool_summary(worker, name, arguments, success, text):
    # Full skill text is for this turn's model. Only a receipt belongs in
    # the transcript, including on error recovery and conversation reload.
    if name == "use_skill" and success:
        skill = arguments.get("name", "")
        if skill in ISOLATED_SKILLS:
            worker._isolated_only = True
        return "Loaded skill " + str(skill)
    if name == "execute_code" and arguments.get("isolated_label") and not success:
        worker._isolated_only = True
    return text


def _extract_latest_user_text(conversation) -> str:
    """Return the text of the most recent user-authored message.

    Skips "[System] ..." synthetic messages injected by the framework —
    those contain tool/execution chatter, not user intent.
    Handles both plain string content and the block-list form used when
    images or documents are attached.
    """
    for msg in reversed(conversation.messages):
        if msg.get("role") != "user":
            continue
        content = msg.get("content")
        if isinstance(content, str):
            if content.startswith("[System] "):
                continue
            return content
        if isinstance(content, list):
            parts = [
                b.get("text", "") for b in content
                if isinstance(b, dict) and b.get("type") == "text"
            ]
            joined = "\n".join(p for p in parts if p).strip()
            if joined and not joined.startswith("[System] "):
                return joined
    return ""


# ── LLM Worker Thread ───────────────────────────────────────

class _LLMWorker(QThread):
    """Background thread that streams LLM responses with optional tool loop.

    When a registry is provided, implements an agentic loop:
      1. Stream LLM response, collecting text + tool calls
      2. If no tool calls -> done
      3. For each tool call, dispatch to main thread and wait for result
      4. Record the round on the turn's working copy, loop back to step 1
    """

    token_received = Signal(str)           # Text delta
    thinking_received = Signal(str)        # Thinking/reasoning delta
    response_finished = Signal(str)        # Full response text (final turn only)
    error_occurred = Signal(str)           # Error message
    tool_call_started = Signal(str, str)   # (tool_name, call_id)
    tool_call_finished = Signal(str, str, bool, str)  # (tool_name, call_id, success, output)
    tool_exec_requested = Signal(str, str) # (tool_name, arguments_json) — dispatches to main thread
    vision_note = Signal(str)              # Vision description status note
    fallback_note = Signal(str)  # a fallback profile answered (#104)
    context_note = Signal(str, str)  # (once-per-chat key, warning) (#158)

    def __init__(self, conversation, system_prompt, *, registry=None,
                 filter_names=None, describe_fn=None, strip_images=False,
                 start_index=0, needs_vision=False, parent=None, skill_prompt="", skill_flow=None):
        super().__init__(parent)
        # The turn arrives neutral: no vendor format, no rendered messages.
        # Each request is rendered for the client about to answer it,
        # which after a fallback may be a different vendor (#104).
        self.conversation = conversation
        self._work = conversation.fork_for_turn()
        self._isolated_only = getattr(parent, "_active_skill_name", "") in ISOLATED_SKILLS
        self._skill_flow = skill_flow
        if skill_flow:
            skill_prompt = skill_flow.prompt
            self._isolated_only |= skill_flow.isolated
        if skill_prompt:
            # The fork shares message dictionaries with the saved conversation.
            # Add guidance only to the worker copy, retaining image attachments.
            last = self._work.messages[-1]
            content = last["content"]
            guide = "\n\nSkill instructions for this turn only:\n" + skill_prompt
            content = (content + guide if isinstance(content, str) else
                       [*content, {"type": "text", "text": guide}])
            self._work.messages[-1] = dict(last, content=content)
        self.system_prompt = system_prompt
        self.registry = registry
        self.filter_names = filter_names
        self.describe_fn = describe_fn
        self.strip_images = strip_images
        self.start_index = start_index
        self._needs_vision = needs_vision
        self.api_style = "openai"  # the answering client's, set per request
        self._detached = False
        self.fallback_attempts = []
        self._describe_cache = {}
        self._context_keys = set()  # context warnings already emitted (#158)
        self._full_response = ""
        self._thinking_text = ""
        self._tool_results = []
        self._tool_result_ready = QtCore.QMutex()
        self._tool_result_wait = QtCore.QWaitCondition()
        self._pending_result = None
        self._max_tool_turns = get_config().max_tool_turns  # 0 = endless
        self._strip_thinking = False  # resolved per client in _apply_client
        self._optimize_caching = False
        self._preserve_reasoning = True
        self._final_reasoning = ""  # thinking of the turn that ends the run (#84)
        self._tool_timeline = []  # timing data for summary visualization
        self._response_truncated = False  # response hit the output-token limit
        self._response_max_tokens = None  # the cap the client ran with (#103)

    def detach(self):
        """The widget gave up on this run (Stop, then 2 s of silence).
        From now on nothing leaves this thread (#104)."""
        self._detached = True
        self.requestInterruption()

    def _emit(self, signal, *args):
        if not self._detached:
            signal.emit(*args)

    def run(self):
        try:
            from ..config import get_config as _get_config
            from ..llm.fallback import FallbackWalker
            walker = FallbackWalker(
                _get_config(),
                # One cache key per conversation, whichever profile answers,
                # so the provider keeps routing to the cluster that holds
                # the prefix (#47). It used to reach the client only when a
                # describe_fn was set.
                cache_key=self.conversation.conversation_id,
                needs_tools=self.registry is not None,
                needs_vision=self._needs_vision,
                is_interrupted=self.isInterruptionRequested,
                on_note=lambda text: self._emit(self.fallback_note, text))
            self.fallback_attempts = walker.attempts
            if self.registry is None:
                self._simple_stream(walker)
            else:
                self._tool_loop(walker)
        except Exception as e:
            # The bubble gets the short form; the Report view gets the
            # stack. #89 arrived as the bare line "'NoneType' object is
            # not iterable" -- true, and useless: three lines in this
            # codebase could have produced it, and the reporter had no
            # way to tell us which. A turn that dies is a bug report
            # waiting to be written, so leave it something to quote.
            logger.exception("Chat turn failed: %s", e)
            self._emit(self.error_occurred, str(e))

    def _apply_client(self, client):
        """Take the per-request settings from the client that answered."""
        from ..config import get_config as _get_config
        from ..llm.client import should_strip_thinking
        self.api_style = client.api_style
        # The truncation warning quotes this: the cap may come from a
        # profile row, and cfg can change while the turn runs (#103).
        self._response_max_tokens = client.max_tokens
        self._strip_thinking = should_strip_thinking(
            client.model, _get_config().strip_thinking_history)
        self._optimize_caching = _get_config().optimize_prompt_caching
        self._preserve_reasoning = _get_config().preserve_reasoning_history

    def _request(self, client):
        """Render the turn for ``client`` and open its stream (lazily)."""
        from ..config import get_config as _get_config
        from ..llm.client import should_strip_thinking
        messages = self._work.get_messages_for_api(
            api_style=client.api_style,
            strip_thinking=should_strip_thinking(
                client.model, _get_config().strip_thinking_history),
            strip_images=self.strip_images,
            describe_fn=self._memo_describe if self.describe_fn else None,
            start_index=self.start_index)
        tools = None
        if self.registry is not None:
            tools = (self.registry.to_anthropic_schema(self.filter_names)
                     if client.api_style == "anthropic"
                     else self.registry.to_openai_schema(self.filter_names))
        self._check_context(client, tools)
        return client.stream_with_tools(messages, system=self.system_prompt,
                                        tools=tools)

    def _check_context(self, client, tools):
        """Warn when prompt + tools alone exceed the profile's window, or
        when a local server loaded less context than they or the window
        need (#158).

        Here rather than on the GUI thread: the schemas are final only now,
        and building them may fetch deferred MCP parameters. Before the
        request, so the note is there when the server rejects it."""
        from ..core.context_budget import (
            fixed_part_warning, loaded_context_case, loaded_context_warning)
        window = getattr(client, "context_window", 0)
        key = f"{client.model}/{window}"
        if window and key not in self._context_keys:
            msg = fixed_part_warning(self.system_prompt, tools, window)
            if msg:
                self._context_keys.add(key)
                self._emit(self.context_note, key, msg)
        # What a local server says it loaded; cloud clients answer None
        # without a request. A model that isn't loaded yet is asked again
        # before the next request.
        # The note is informational: nothing here may end the turn.
        try:
            probe = getattr(client, "loaded_context", None)
            loaded = probe() if probe else None
            case = loaded_context_case(self.system_prompt, tools, window,
                                       loaded)
            key = f"{client.model}/loaded/{loaded}/{case}"
            if case and key not in self._context_keys:
                self._context_keys.add(key)
                self._emit(self.context_note, key, loaded_context_warning(
                    self.system_prompt, tools, window, loaded))
        except Exception as e:
            logger.warning("Loaded-context check skipped: %s", e)

    def _memo_describe(self, data_url):
        """describe_fn, once per image per turn, with one status note.

        Every request re-renders the history, so without this an image
        would be sent to the vision tool once per round and per profile.
        A failure is remembered too: the next render gets the same
        placeholder instead of a second slow MCP call.
        """
        import hashlib
        key = hashlib.sha256(data_url.encode("utf-8")).hexdigest()
        if key not in self._describe_cache:
            try:
                self._describe_cache[key] = (True, self.describe_fn(data_url))
                self._emit(self.vision_note,
                           "Image auto-described by llm-vision-mcp")
            except Exception as e:
                self._describe_cache[key] = (False, str(e))
                self._emit(self.vision_note, f"Image description failed: {e}")
        ok, value = self._describe_cache[key]
        if not ok:
            raise RuntimeError(value)
        return value

    def _simple_stream(self, walker):
        """Stream without tools — Plan mode, and any provider-less request.

        This reads the *event* stream, the one the tool loop uses. The
        text-only path used to consume a plain ``Generator[str]``, which
        has nowhere to put a second kind of content, so it had no channel
        for reasoning and dropped it (#84) — and a Plan reply is a whole
        conversation turn, exactly the case Moonshot measured a quality
        loss on. That generator had no caller left afterwards and is gone.

        ``tools=None`` keeps the request byte-identical: both body builders
        gate tools behind ``if tools:``, and ``_openai_body`` reaches its
        ``reasoning_effort`` branch either way. It opens through the
        fallback walker, so a Plan turn can fail over too (#104).
        """
        opened = walker.open(0, self._request)
        if opened is None:
            self._full_response += "\n\n_⏹ Stopped by user._"
            self._emit(self.response_finished, self._full_response)
            return
        client, events = opened
        self._apply_client(client)
        thinking_parts = []
        for event in events:
            if self.isInterruptionRequested():
                break
            if event.type == "text_delta":
                self._full_response += event.text
                self._emit(self.token_received, event.text)
            elif event.type == "thinking_delta":
                thinking_parts.append(event.text)
                self._thinking_text += event.text
                self._emit(self.thinking_received, event.text)
            elif event.type == "done":
                break
        # A Plan reply is the turn that ends the run, so it never reaches
        # _tool_results; _final_reasoning is how it travels to the writer.
        self._final_reasoning = reasoning_to_persist(
            "".join(thinking_parts), self._strip_thinking,
            self._optimize_caching, self.api_style, self._preserve_reasoning)
        self._response_truncated = client.response_truncated
        self._emit(self.response_finished, self._full_response)

    def _tool_loop(self, walker):
        """Agentic loop: stream -> execute tools -> feed results -> repeat."""
        turn = 0
        while should_continue_loop(self._max_tool_turns, turn, self.isInterruptionRequested()):
            text_parts = []
            thinking_parts = []
            tool_calls = []

            # Stream with tools
            opened = walker.open(turn, self._request)
            if opened is None:
                break          # Stop before any profile answered
            client, events = opened
            self._apply_client(client)

            for event in events:
                if self.isInterruptionRequested():
                    break
                if event.type == "text_delta":
                    text_parts.append(event.text)
                    self._full_response += event.text
                    self._emit(self.token_received, event.text)
                elif event.type == "thinking_delta":
                    thinking_parts.append(event.text)
                    self._thinking_text += event.text
                    self._emit(self.thinking_received, event.text)
                elif event.type == "tool_call_start":
                    if event.tool_call:
                        self._emit(self.tool_call_started, event.tool_call.name, event.tool_call.id)
                elif event.type == "tool_call_end":
                    if event.tool_call:
                        tool_calls.append(event.tool_call)
                elif event.type == "done":
                    break

            turn_text = "".join(text_parts)
            turn_thinking = "".join(thinking_parts)

            outcome = resolve_turn_outcome(
                client.response_truncated, tool_calls, self.isInterruptionRequested())
            if outcome in ("stopped", "truncated", "done"):
                # A turn that ends the run produced no tool calls, so it is
                # never appended to _tool_results and its thinking has no
                # other way out of this loop (#84). Turns that continue are
                # carried by the _tool_results entry built further down.
                self._final_reasoning = reasoning_to_persist(
                    turn_thinking, self._strip_thinking,
                    self._optimize_caching, self.api_style,
                    self._preserve_reasoning)
            if outcome == "stopped":
                self._full_response += "\n\n_⏹ Stopped by user._"
                self._emit(self.response_finished, self._full_response)
                return
            if outcome == "truncated":
                # Cut off at the output limit. Any tool calls in this turn came
                # from a half-formed payload, so the loop halts here instead of
                # acting on them; the UI shows the truncation warning (#52).
                self._response_truncated = True
                self._emit(self.response_finished, self._full_response)
                return
            if outcome == "done":
                self._emit(self.response_finished, self._full_response)
                return

            # Store the assistant message with tool calls in the conversation
            tc_dicts = [
                {"id": tc.id, "name": tc.name, "arguments": tc.arguments}
                for tc in tool_calls
            ]

            # Record the round on the turn's working copy; the next request
            # renders it for whichever client answers that one (#104). The
            # echo follows the answering model's strip rule, never
            # preserve_reasoning_history -- that one only decides what is
            # stored at the end of the turn.
            self._work.add_assistant_message(
                turn_text, tool_calls=tc_dicts,
                reasoning_content=turn_thinking if not self._strip_thinking else "")

            # Execute each tool call on the main thread
            # Exceptions run on this worker thread, where a long run neither
            # freezes the UI nor escapes the Stop button: optimize_iteration
            # (long-running LLM calls; its inner tool calls dispatch to main
            # thread via QtMainThreadToolExecutor) and tools registered with
            # main_thread=False (execute_code_headless, #114).
            results = []
            for tc in tool_calls:
                # Pre-tool-use hook
                from ..hooks import fire_hook as _fire_hook
                hook_result = _fire_hook("pre_tool_use", {
                    "tool_name": tc.name,
                    "arguments": tc.arguments,
                    "turn": turn,
                })
                t0 = time.time()
                if hook_result.get("block"):
                    result = {"success": False, "output": "",
                              "error": f"Blocked by hook: {hook_result.get('reason', '')}"}
                elif (reason := _tool_block_reason(self, tc.name, tc.arguments)):
                    result = {"success": False, "error": reason}
                elif self.registry and (
                        tc.name == "optimize_iteration"
                        or getattr(self.registry.get(tc.name), "main_thread", True) is False):
                    tr = self.registry.execute(tc.name, tc.arguments)
                    result = {"success": tr.success, "output": tr.output, "error": tr.error}
                else:
                    result = self._execute_tool_on_main_thread(tc.name, tc.arguments)
                elapsed = time.time() - t0
                success = result.get("success", False)
                output = result.get("output", "")
                error = result.get("error", "")
                result_text = output if success else f"Error: {error}"

                # Track timing for summary
                self._tool_timeline.append({
                    "name": tc.name, "success": success,
                    "elapsed": elapsed, "turn": turn,
                })

                # A guide selected mid-turn can need tools the initial query
                # did not mention. Match the full registry of a slash turn.
                if tc.name == "use_skill" and success and not tc.arguments.get("resource"):
                    self.filter_names = None
                summary = _tool_summary(self, tc.name, tc.arguments, success, result_text)
                self._emit(self.tool_call_finished, tc.name, tc.id, success, summary)

                # Post-tool-use hook
                _fire_hook("post_tool_use", {
                    "tool_name": tc.name,
                    "arguments": tc.arguments,
                    "success": success,
                    "output": output,
                    "error": error,
                    "turn": turn,
                })

                self._work.add_tool_result(tc.id, _flow_result(
                    self, tc.name, tc.arguments, success, result_text))
                results.append({"tool_call_id": tc.id, "content": summary})


            # Store tool call info so the parent can update the conversation
            self._tool_results.append({
                "assistant_text": turn_text,
                # What the provider was shown for this turn, so the stored
                # history can re-render it unchanged (#47).
                "reasoning": reasoning_to_persist(
                    turn_thinking, self._strip_thinking, self._optimize_caching,
                    self.api_style, self._preserve_reasoning),
                "tool_calls": tc_dicts,
                "results": results,
            })
            turn += 1

        # If a tool was interrupted mid-wait, the user already saw a tool-failure
        # bubble; this chat-level note is an intentional, clearer second signal.
        if self.isInterruptionRequested():
            self._full_response += "\n\n_⏹ Stopped by user._"
            self._emit(self.response_finished, self._full_response)
            return

        # If we reach here, we hit the max turns limit
        limit_msg = "\n\n[{}]".format(
            translate("ChatDockWidget", "Reached maximum tool call iterations"))
        self._full_response += limit_msg
        self._emit(self.token_received, limit_msg)
        self._emit(self.response_finished, self._full_response)

    def _execute_tool_on_main_thread(self, tool_name: str, arguments: dict) -> dict:
        """Dispatch tool execution to the main thread and wait for the result.

        Emits tool_exec_requested signal (runs slot on main thread via
        Qt.QueuedConnection), then blocks on a mutex until the main thread
        calls set_tool_result().
        """
        self._pending_result = None
        self._emit(self.tool_exec_requested, tool_name, json.dumps(arguments))

        self._tool_result_ready.lock()
        elapsed = 0
        deadline = 300000
        if tool_name == "execute_code":
            from ..core.executor import _configured_timeout
            deadline = max(deadline, (_configured_timeout() * 2 + 30) * 1000)
        while self._pending_result is None:
            if self.isInterruptionRequested():
                self._tool_result_ready.unlock()
                return {"success": False, "output": "", "error": "Stopped by user"}
            if elapsed >= deadline:
                self._tool_result_ready.unlock()
                return {"success": False, "output": "", "error": "Tool execution timed out (main thread did not respond)"}
            # Wake every 250 ms so a Stop request is noticed promptly while the
            # cumulative deadline still guards against a hung main thread.
            self._tool_result_wait.wait(self._tool_result_ready, 250)
            elapsed += 250
        self._tool_result_ready.unlock()

        return self._pending_result

    def set_tool_result(self, result: dict):
        """Called from the main thread to provide a tool execution result."""
        self._tool_result_ready.lock()
        self._pending_result = result
        self._tool_result_wait.wakeAll()
        self._tool_result_ready.unlock()


class _CodexWorker(_LLMWorker):
    """Drive the same chat signals and FreeCAD tool executor via Codex."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        cfg = get_config()
        self.model, self.effort = self._work.codex_selection or (
            cfg.selected_codex_model, cfg.selected_codex_effort)
        self.api_key = cfg.codex_auth_key
        self._connection = getattr(kwargs.get("parent"), "_subscription_connection", None)
        self.completed_thread_id = ""
        self.tools_digest = ""
        self.retry_checkpoint = None

    def run(self):
        import hashlib
        from ..llm.codex_subscription import CodexAppServer, CodexInterrupted
        checkpoint = self._work.codex_session if self.api_key is None else None
        self.retry_checkpoint = checkpoint
        try:
            messages = self._work.get_messages_for_api(start_index=self.start_index,
                                                       strip_thinking=True)
            if self.start_index:
                # Used only for a fresh thread. Native resume sends new_messages.
                earlier = self._work.messages[:self.start_index]
                if earlier:
                    excerpts = earlier[:2] + earlier[2:][-14:]
                    history = _compaction_input(excerpts)
                    messages = [{"role": "user", "content": "Earlier history (excerpts):\n" + history}] + messages
            tools = self.registry.to_mcp_schema(self.filter_names) if self.registry else []
            # Accept checkpoints saved before schemas were sorted.
            prior_digest = hashlib.sha256(
                json.dumps(tools, sort_keys=True).encode("utf-8")).hexdigest()
            tools.sort(key=lambda t: t["name"])
            if self.registry:
                cfg = get_config()
                if not getattr(self, "_skill_flow", None) and cfg.rerank_method in ("keyword", "llm"):
                    ranked = _run_reranker(cfg, self.registry.list_name_description_pairs(),
                                           _extract_latest_user_text(self._work))
                    # Dynamic tool schemas are fixed at thread creation.
                    if ranked:
                        self.system_prompt += "\nPrefer these tools for this turn: " + ", ".join(ranked)
            self.tools_digest = hashlib.sha256(
                json.dumps(tools, sort_keys=True).encode("utf-8")).hexdigest()
            thread_id = ""
            new_messages = None
            if checkpoint and checkpoint.tools_digest in (prior_digest, self.tools_digest):
                # Only messages appended since the prior completed turn are
                # sent. Codex owns the older (possibly compacted) context.
                new_messages = self._work.get_messages_for_api(
                    start_index=checkpoint.message_count, strip_thinking=True)
                if new_messages:
                    thread_id = checkpoint.thread_id
            elif checkpoint:
                self._emit(self.fallback_note, translate(
                    "ChatDockWidget", "Codex started a new thread because the available tools changed."))
            connection = getattr(self, "_connection", None)
            lease = (connection.acquire(self.isInterruptionRequested)
                     if connection and self.api_key is None else
                     CodexAppServer(self.isInterruptionRequested, api_key=self.api_key))
            server = None
            try:
                with lease as server:
                    self.completed_thread_id = server.turn(
                        self.system_prompt, messages, tools,
                        self._on_codex_text, self._on_codex_tool,
                        model=self.model, effort=self.effort,
                        thread_id=thread_id, new_messages=new_messages,
                        on_compacted=lambda: self._emit(self.fallback_note, translate(
                            "ChatDockWidget", "Codex automatically compacted the context.")),
                        on_restarted=lambda: self._emit(self.fallback_note, translate(
                            "ChatDockWidget", "Codex session history was unavailable. Restored recent chat history.")))
            finally:
                # A connection/login/resume failure before turn/start has
                # not changed the acknowledged native conversation.
                self.token_usage = getattr(server, "token_usage", {})
                if server and server.turn_dispatched:
                    self.retry_checkpoint = None
            self._emit(self.response_finished, self._full_response)
        except CodexInterrupted:
            self._codex_stopped = True
            self._full_response += "\n\n_⏹ Stopped by user._"
            self._emit(self.response_finished, self._full_response)
        except Exception as e:
            logger.exception("Codex chat turn failed: %s", e)
            self._emit(self.error_occurred, str(e))

    def _on_codex_text(self, text):
        self._full_response += text
        self._emit(self.token_received, text)

    def _on_codex_tool(self, name, arguments, call_id):
        from ..hooks import fire_hook
        from ..llm.codex_subscription import CodexInterrupted
        if self.isInterruptionRequested():
            raise CodexInterrupted()
        turn = len(self._tool_results)
        self._emit(self.tool_call_started, name, call_id)
        started = time.time()
        hook = fire_hook("pre_tool_use", {"tool_name": name, "arguments": arguments, "turn": turn})
        if hook.get("block"):
            result = {"success": False, "output": "", "error": f"Blocked by hook: {hook.get('reason', '')}"}
        elif (reason := _tool_block_reason(self, name, arguments)):
            result = {"success": False, "error": reason}
        elif name == "optimize_iteration" or not self.registry.get(name).main_thread:
            tr = self.registry.execute(name, arguments)
            result = {"success": tr.success, "output": tr.output, "error": tr.error}
        else:
            result = self._execute_tool_on_main_thread(name, arguments)
        success = result.get("success", False)
        output = result.get("output", "")
        error = result.get("error", "")
        text = output if success else f"Error: {error}"
        self._tool_timeline.append({"name": name, "success": success,
                                    "elapsed": time.time() - started, "turn": turn})
        summary = _tool_summary(self, name, arguments, success, text)
        self._emit(self.tool_call_finished, name, call_id, success, summary)
        previous = sum(len(t["assistant_text"]) for t in self._tool_results)
        self._tool_results.append({
            "assistant_text": self._full_response[previous:],
            "tool_calls": [{"id": call_id, "name": name, "arguments": arguments}],
            "results": [{"tool_call_id": call_id, "content": summary}],
        })
        fire_hook("post_tool_use", {"tool_name": name, "arguments": arguments,
                                    "success": success, "output": output,
                                    "error": error, "turn": turn})
        return success, _flow_result(self, name, arguments, success, text)


def _compaction_input(messages):
    """Keep text and tool outcomes, including errors at the end of long output."""
    parts = []
    for msg in messages:
        text = Conversation.extract_text(msg.get("content"))
        if len(text) > 500:
            text = text[:300] + " … " + text[-190:]
        calls = ", ".join(tc["name"] for tc in msg.get("tool_calls") or [])
        label = msg["role"] + (f" called {calls}" if calls else "")
        parts.append(f"[{label}] {text}")
    return "\n".join(parts)


class _CompactionWorker(QThread):
    """Background thread that summarizes older messages for context compaction."""

    def __init__(self, conversation_text, parent=None):
        super().__init__(parent)
        self.conversation_text = conversation_text

    def run(self):
        try:
            from ..llm.client import create_client
            client = create_client(utility="compaction")

            messages = [
                {
                    "role": "user",
                    "content": (
                        "Summarize the CAD session in the user's language. Preserve the latest "
                        "requirements, exact dimensions, units, constraints, document and object "
                        "names, and dependencies. Separate proposed steps from verified changes. "
                        "Record failed attempts, rollback status, unresolved checks and the next "
                        "unfinished step. Mark uncertain state for inspection before editing.\n\n"
                        "CONVERSATION:\n" + self.conversation_text
                    ),
                }
            ]
            summary = client.send(
                messages,
                system="You are a conversation summarizer. Be concise but preserve key technical details."
            )
            self.summary = summary
        except Exception as e:
            # On failure, emit empty string (compaction will be skipped)
            self.summary = ""


# ── Image-aware input widgets ──────────────────────────────

class _ImageAwareTextEdit(QTextEdit):
    """Text input that accepts pasted/dropped images."""

    image_added = Signal(str, str)  # (media_type, base64_data)
    document_added = Signal(str, str)  # (filename, text_content)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._images_enabled = True

    def set_images_enabled(self, enabled: bool):
        """Enable or disable image paste and drag-drop."""
        self._images_enabled = enabled
        self.setAcceptDrops(enabled)

    def insertFromMimeData(self, source):
        """Handle paste — extract image or text file if present."""
        if source.hasImage() and self._images_enabled:
            self._process_image_from_mime(source)
        elif source.hasUrls():
            for url in source.urls():
                path = url.toLocalFile()
                if not path:
                    continue
                if self._is_image_file(path) and self._images_enabled:
                    self._process_image_file(path)
                    return
                # Try any non-image file as text
                if self._process_text_file(path):
                    return
            super().insertFromMimeData(source)
        else:
            super().insertFromMimeData(source)

    def dragEnterEvent(self, event):
        if event.mimeData().hasImage() or event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            super().dragEnterEvent(event)

    def dropEvent(self, event):
        mime = event.mimeData()
        if mime.hasImage() and self._images_enabled:
            self._process_image_from_mime(mime)
        elif mime.hasUrls():
            for url in mime.urls():
                path = url.toLocalFile()
                if not path:
                    continue
                if self._is_image_file(path) and self._images_enabled:
                    self._process_image_file(path)
                    return
                # Try any non-image file as text (detect by reading)
                if self._process_text_file(path):
                    return
            # Not handled (binary file etc.) — forward to ChatDockWidget
            parent = self.parent()
            while parent and not isinstance(parent, ChatDockWidget):
                parent = parent.parent()
            if parent:
                parent.dropEvent(event)
        else:
            super().dropEvent(event)

    def _process_image_from_mime(self, source):
        """Extract QImage from mime data, resize, and emit."""
        if not self._images_enabled:
            return
        img = source.imageData()
        if img is None or img.isNull():
            return
        from ..utils.viewport import resize_image_bytes, image_to_base64_png, RESOLUTION_PRESETS
        from ..config import get_config
        w, h = RESOLUTION_PRESETS.get(get_config().viewport_resolution, (800, 600))
        # Convert QImage to bytes
        buf = QtCore.QBuffer()
        buf.open(QtCore.QIODevice.WriteOnly)
        img.save(buf, "PNG")
        raw = bytes(buf.data())
        resized = resize_image_bytes(raw, w, h)
        self.image_added.emit("image/png", image_to_base64_png(resized))

    def _process_image_file(self, path: str):
        """Read an image file, resize, and emit."""
        if not self._images_enabled:
            return
        from ..utils.viewport import resize_image_bytes, image_to_base64_png, RESOLUTION_PRESETS
        from ..config import get_config
        try:
            with open(path, "rb") as f:
                raw = f.read()
        except OSError:
            return
        w, h = RESOLUTION_PRESETS.get(get_config().viewport_resolution, (800, 600))
        resized = resize_image_bytes(raw, w, h)
        self.image_added.emit("image/png", image_to_base64_png(resized))

    @staticmethod
    def _is_image_file(path: str) -> bool:
        ext = path.rsplit(".", 1)[-1].lower() if "." in path else ""
        return ext in ("png", "jpg", "jpeg", "bmp", "gif", "webp")

    @staticmethod
    def _is_text_file(path: str) -> bool:
        import os
        ext = path.rsplit(".", 1)[-1].lower() if "." in path else ""
        name = os.path.basename(path).lower()
        return ext in ChatDockWidget._TEXT_EXTENSIONS or name in ("makefile", "dockerfile")

    def _process_text_file(self, path: str) -> bool:
        """Try to read a file as text and emit document_added signal.

        Rejects known binary formats (by magic bytes) and files
        containing null bytes. Returns True if successfully read.
        """
        import os
        try:
            size = os.path.getsize(path)
            if size > 512_000:
                return False
            with open(path, "rb") as f:
                raw = f.read()
            if _is_binary_content(raw):
                return False
            text = raw.decode("utf-8", errors="replace")
            self.document_added.emit(os.path.basename(path), text)
            return True
        except OSError:
            return False


class _AttachmentStrip(QtWidgets.QWidget):
    """Horizontal strip of attachment previews (image thumbnails and document chips)."""

    image_removed = Signal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAcceptDrops(False)  # Drops handled by ChatDockWidget
        self._layout = QHBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(4)
        self._layout.addStretch()
        # Each item: (widget, kind, data_dict)
        #   kind="image" → data_dict = {"media_type": str, "data": str}
        #   kind="document" → data_dict = {"filename": str, "text": str}
        #   kind="reference" → data_dict = {"name": str, "label": str,
        #                                    "sub": str|None, "text": str}
        self._items: list[tuple[QtWidgets.QWidget, str, dict]] = []
        self.hide()

    def add_image(self, media_type: str, base64_data: str):
        """Add an image thumbnail to the strip."""
        import base64 as b64

        container = QtWidgets.QWidget()
        container_layout = QVBoxLayout(container)
        container_layout.setContentsMargins(0, 0, 0, 0)
        container_layout.setSpacing(0)

        # Thumbnail
        label = QLabel()
        pixmap = QtGui.QPixmap()
        pixmap.loadFromData(b64.b64decode(base64_data))
        if not pixmap.isNull():
            pixmap = pixmap.scaled(48, 48, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        label.setPixmap(pixmap)
        colors = _get_theme_colors()
        label.setStyleSheet(f"border: 1px solid {colors['chat_border']}; border-radius: 3px;")
        container_layout.addWidget(label)

        # Remove button
        remove_btn = QPushButton("x")
        remove_btn.setMaximumSize(16, 16)
        remove_btn.setStyleSheet(f"font-size: 10px; padding: 0; border: none; color: {colors['tool_error_text']};")
        idx = len(self._items)
        remove_btn.clicked.connect(lambda checked=False, i=idx: self._remove(i))
        container_layout.addWidget(remove_btn, alignment=Qt.AlignCenter)

        # Insert before the stretch
        self._layout.insertWidget(self._layout.count() - 1, container)
        self._items.append((container, "image", {"media_type": media_type, "data": base64_data}))
        self.show()

    def add_document(self, filename: str, text: str):
        """Add a document chip (filename badge) to the strip."""
        container = QtWidgets.QWidget()
        container_layout = QHBoxLayout(container)
        container_layout.setContentsMargins(4, 2, 4, 2)
        container_layout.setSpacing(4)

        colors = _get_theme_colors()

        # Filename label with truncation
        display_name = filename if len(filename) <= 24 else filename[:10] + "..." + filename[-10:]
        label = QLabel(display_name)
        label.setToolTip(filename)
        label.setStyleSheet(
            f"font-size: 10px; color: {colors['chat_text']}; "
            f"background: {colors['chat_bg']}; "
            f"border: 1px solid {colors['chat_border']}; "
            f"border-radius: 3px; padding: 2px 6px;"
        )
        container_layout.addWidget(label)

        # Remove button
        remove_btn = QPushButton("x")
        remove_btn.setMaximumSize(16, 16)
        remove_btn.setStyleSheet(f"font-size: 10px; padding: 0; border: none; color: {colors['tool_error_text']};")
        idx = len(self._items)
        remove_btn.clicked.connect(lambda checked=False, i=idx: self._remove(i))
        container_layout.addWidget(remove_btn)

        self._layout.insertWidget(self._layout.count() - 1, container)
        self._items.append((container, "document", {"filename": filename, "text": text}))
        self.show()

    def add_reference(self, ref: dict) -> bool:
        """Add a selection-reference chip (e.g. ``@Pad.Face3``) to the strip.

        Duplicate references (same object and sub-element) refresh the
        stored snapshot and tooltip instead of adding a second chip;
        returns True only when a chip was added.
        """
        key = (ref.get("name"), ref.get("sub"))
        for w, kind, d in self._items:
            if kind == "reference" and (d.get("name"), d.get("sub")) == key:
                d.update(ref)  # re-click refreshes a stale snapshot
                label = w.findChild(QLabel)
                if label:
                    label.setToolTip(ref.get("text", ""))
                return False

        container = QtWidgets.QWidget()
        container_layout = QHBoxLayout(container)
        container_layout.setContentsMargins(4, 2, 4, 2)
        container_layout.setSpacing(4)

        colors = _get_theme_colors()
        label = QLabel(reference_token(ref))
        label.setToolTip(ref.get("text", ""))
        label.setStyleSheet(
            f"font-size: 10px; color: {colors['tool_success_text']}; "
            f"background: {colors['chat_bg']}; "
            f"border: 1px solid {colors['tool_success_border']}; "
            f"border-radius: 3px; padding: 2px 6px;"
        )
        container_layout.addWidget(label)

        # Remove button
        remove_btn = QPushButton("x")
        remove_btn.setMaximumSize(16, 16)
        remove_btn.setStyleSheet(f"font-size: 10px; padding: 0; border: none; color: {colors['tool_error_text']};")
        idx = len(self._items)
        remove_btn.clicked.connect(lambda checked=False, i=idx: self._remove(i))
        container_layout.addWidget(remove_btn)

        self._layout.insertWidget(self._layout.count() - 1, container)
        self._items.append((container, "reference", dict(ref)))
        self.show()
        return True

    def get_images(self) -> list[dict]:
        """Return list of image content block dicts."""
        return [
            {"type": "image", "source": "base64", "media_type": d["media_type"], "data": d["data"]}
            for _, kind, d in self._items if kind == "image"
        ]

    def get_documents(self) -> list[dict]:
        """Return list of document attachment dicts."""
        return [
            {"filename": d["filename"], "text": d["text"]}
            for _, kind, d in self._items if kind == "document"
        ]

    def get_references(self) -> list[dict]:
        """Return list of selection-reference dicts."""
        return [
            {"name": d["name"], "label": d["label"], "sub": d["sub"], "text": d["text"]}
            for _, kind, d in self._items if kind == "reference"
        ]

    def clear(self):
        """Remove all attachments."""
        for widget, _, _ in self._items:
            widget.deleteLater()
        self._items.clear()
        self.hide()

    def _remove(self, idx: int):
        if 0 <= idx < len(self._items):
            widget, _, _ = self._items.pop(idx)
            widget.deleteLater()
            self.image_removed.emit(idx)
            # Re-bind remaining remove buttons
            for new_idx, (w, _, _) in enumerate(self._items):
                btn = w.findChild(QPushButton)
                if btn:
                    btn.clicked.disconnect()
                    btn.clicked.connect(lambda checked=False, i=new_idx: self._remove(i))
            if not self._items:
                self.hide()


# ── Chat Dock Widget ────────────────────────────────────────

class ChatDockWidget(QDockWidget):
    """Main chat dock widget for FreeCAD AI."""

    # Every worker signal and the slot it drives. _start_worker connects
    # these; a detach disconnects the same list (#104).
    _WORKER_SLOTS = (
        ("token_received", "_on_token"),
        ("thinking_received", "_on_thinking"),
        ("response_finished", "_on_response_finished"),
        ("error_occurred", "_on_error"),
        ("tool_call_started", "_on_tool_call_started"),
        ("tool_call_finished", "_on_tool_call_finished"),
        ("tool_exec_requested", "_execute_tool_call"),
        ("vision_note", "_on_vision_note"),
        ("fallback_note", "_on_fallback_note"),
        ("context_note", "_on_context_note"),
    )

    def __init__(self, parent=None):
        super().__init__(translate("ChatDockWidget", "FreeCAD AI"), parent)
        self.setObjectName("FreeCADAIChatDock")
        self.setAllowedAreas(Qt.LeftDockWidgetArea | Qt.RightDockWidgetArea)

        self.conversation = Conversation()
        self._worker = None
        self._catalog = subscription_catalog()
        self._catalog.changed.connect(self._catalog_changed)
        self._codex_models = None
        self._codex_catalog_key = None
        self._codex_configured_model = ""
        self._detached_workers = []  # stopped but still running (#104)
        self._last_worker = None     # Save Log after a detach (#104)
        self._detach_pending = {}    # detach timer -> the worker it is for
        self._turn_open = False      # a worker's turn is in flight
        self._turn_notes = []        # this turn's fallback/context notes
        self._context_warned = set()  # (conversation id, key) shown (#158)
        self._turn_start = None      # first message index of this turn
        self._input_history = InputHistory()
        self._suppress_history_reset = False  # set True around programmatic
                                              # _set_input_text() to guard a
                                              # future textChanged-based reset
        self._retry_count = 0
        self._anchor_connected = False
        self._tool_registry = None
        self._in_thinking = False  # Whether currently rendering thinking content
        self._pending_viewport_image = None  # Viewport image queued by after_changes mode
        self._mcp_connected = False
        self._vision_fallback_tool = None   # runtime-only, found after MCP connect
        self._vision_hint_shown = False      # one-time hint for untested state
        self._optimization_active = False
        self._validate_pending = False
        self._active_skill_name = ""

        # Initialize hook registry on main thread (before any worker threads)
        from ..hooks import get_hook_registry
        get_hook_registry()

        self._build_ui()
        self._ensure_vision_fallback()
        self._refresh_image_controls()
        self.setAcceptDrops(True)

        self._shutting_down = False
        # Starts disabled: get_chat_dock flips this on after the restore runs.
        # Otherwise addDockWidget emits dockLocationChanged BEFORE restore can
        # read the saved state from disk, and our first save overwrites the
        # previous session's good state with the current (default) state.
        self._saves_enabled = False

        self.dockLocationChanged.connect(self._save_dock_state)
        self.topLevelChanged.connect(self._save_dock_state)
        # visibilityChanged catches tabify when our dock becomes a background tab
        self.visibilityChanged.connect(self._save_dock_state)

        # Debounced save for tabify-by-drag. Tabification emits no dedicated
        # Qt signal, but the dock's geometry changes when it joins a tab group,
        # which triggers resizeEvent. Debounce to avoid thrashing on active drag.
        self._dock_save_timer = QtCore.QTimer(self)
        self._dock_save_timer.setSingleShot(True)
        self._dock_save_timer.setInterval(500)
        self._dock_save_timer.timeout.connect(self._save_dock_state)

        # Periodic poll — tabify-by-drag may not fire any signal we can hook,
        # so snapshot layout every 3s as a safety net. Cheap: only writes to
        # disk when state actually changes.
        self._dock_poll_timer = QtCore.QTimer(self)
        self._dock_poll_timer.setInterval(3000)
        self._dock_poll_timer.timeout.connect(self._save_dock_state)
        self._dock_poll_timer.start()

        # Shutdown detection. During FreeCAD close the layout can transiently
        # un-tabify docks before teardown completes; if we save during that
        # window we overwrite the last good state. Install an event filter on
        # the main window to catch its Close event and freeze saves from then
        # on. aboutToQuit is a belt-and-suspenders backstop for the same flag.
        try:
            mw_local = self._get_main_window()
            if mw_local is not None:
                mw_local.installEventFilter(self)
        except Exception:
            pass
        try:
            app = QApplication.instance()
            if app is not None:
                app.aboutToQuit.connect(self._mark_shutdown)
        except Exception:
            pass
        self._refresh_input_history()
        self._register_config_listener()
        self._sync_connection_controls()

    def _mark_shutdown(self):
        self._shutting_down = True
        if getattr(self, "_subscription_connection", None):
            self._subscription_connection.close()
        running = [self._worker, getattr(self, "_compaction_worker", None)]
        for worker in running + list(self._detached_workers):
            # Close and aboutToQuit both land here: keep each thread once.
            if (worker is not None and worker.isRunning()
                    and worker not in _KEEP_UNTIL_EXIT):
                _keep_until_exit(worker)
        t = getattr(self, "_dock_poll_timer", None)
        if t is not None:
            try:
                t.stop()
            except Exception:
                pass

    def _get_main_window(self):
        """Resolve the QMainWindow. self.parent() returns None when floating."""
        try:
            import FreeCADGui as Gui
            mw = Gui.getMainWindow()
            if mw is not None:
                return mw
        except Exception:
            pass
        return self.parent()

    def _save_dock_state(self, *_):
        """Snapshot dock layout so get_chat_dock can restore it next startup.

        FreeCAD restores main-window state before our workbench activates,
        which means our dock misses the restore. Saving our own state here
        and reapplying on creation is the workaround.
        """
        if getattr(self, "_shutting_down", False):
            return
        if not getattr(self, "_saves_enabled", False):
            return
        try:
            import base64
            cfg = get_config()
            prev_area = cfg.chat_dock_area
            prev_floating = cfg.chat_dock_floating
            prev_tabified = list(cfg.chat_dock_tabified_with or [])
            prev_state = cfg.chat_dock_mw_state

            cfg.chat_dock_floating = bool(self.isFloating())
            if self.isFloating():
                g = self.geometry()
                cfg.chat_dock_geometry = [g.x(), g.y(), g.width(), g.height()]

            mw = self._get_main_window()
            area = None
            if mw is not None and hasattr(mw, "dockWidgetArea"):
                try:
                    area = mw.dockWidgetArea(self)
                except Exception:
                    area = None
            cfg.chat_dock_area = _area_to_str(area) or cfg.chat_dock_area

            tabified = []
            if mw is not None and hasattr(mw, "tabifiedDockWidgets"):
                try:
                    for s in mw.tabifiedDockWidgets(self) or []:
                        n = s.objectName()
                        if n:
                            tabified.append(n)
                except Exception:
                    pass
            cfg.chat_dock_tabified_with = tabified

            new_state = prev_state
            if mw is not None and hasattr(mw, "saveState"):
                try:
                    raw = bytes(mw.saveState())
                    new_state = base64.b64encode(raw).decode("ascii")
                    cfg.chat_dock_mw_state = new_state
                except Exception:
                    pass

            changed = (
                prev_area != cfg.chat_dock_area
                or prev_floating != cfg.chat_dock_floating
                or prev_tabified != tabified
                or prev_state != new_state
            )
            if changed:
                save_current_config()
        except Exception:
            pass

    def moveEvent(self, event):
        super().moveEvent(event)
        timer = getattr(self, "_dock_save_timer", None)
        if timer is not None:
            timer.start()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        timer = getattr(self, "_dock_save_timer", None)
        if timer is not None:
            timer.start()

    def _build_ui(self):
        container = QWidget()
        container.setObjectName("FreeCADAIChatPanel")
        layout = QVBoxLayout(container)
        layout.setContentsMargins(8, 6, 8, 6)
        layout.setSpacing(8)

        cfg = get_config()

        # Show the safety-state banner if enabled in configuration.
        self.danger_banner = QtWidgets.QLabel(
            translate("ChatDockWidget",
                      "⚠ DANGEROUS MODE ACTIVE — safety checks disabled"))
        self.danger_banner.setStyleSheet(
            "background-color: #b00020; color: white; font-weight: bold; "
            "padding: 4px;")
        self.danger_banner.setAlignment(QtCore.Qt.AlignCenter)
        self.danger_banner.setVisible(False)
        layout.addWidget(self.danger_banner)

        self.connection_combo = QComboBox()
        self.connection_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.connection_combo.setMinimumContentsLength(12)
        self.connection_combo.setPlaceholderText("Select a connection")
        self.connection_combo.setToolTip("Select a subscription or API provider profile.")
        self.connection_combo.currentIndexChanged.connect(self._on_connection_changed)
        layout.addWidget(self.connection_combo)
        self._model_row = QtWidgets.QWidget()
        model_layout = QHBoxLayout(self._model_row)
        model_layout.setContentsMargins(0, 0, 0, 0)
        self.codex_model_combo = QComboBox()
        self.codex_model_combo.setToolTip("Codex model")
        self.codex_model_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.codex_model_combo.setMinimumContentsLength(10)
        self.codex_model_combo.addItem("Codex default", "")
        if cfg.selected_codex_model:
            self.codex_model_combo.addItem(cfg.selected_codex_model, cfg.selected_codex_model)
            self.codex_model_combo.setCurrentIndex(1)
        self.codex_model_combo.currentIndexChanged.connect(self._on_codex_model_changed)
        model_layout.addWidget(self.codex_model_combo, 1)
        model_layout.addWidget(QLabel("Effort:"))
        self.codex_effort_combo = QComboBox()
        self.codex_effort_combo.setToolTip("Reasoning effort for the selected Codex model.")
        self._sync_codex_efforts()
        self.codex_effort_combo.currentIndexChanged.connect(self._on_codex_effort_changed)
        model_layout.addWidget(self.codex_effort_combo)
        self._codex_refresh_btn = QPushButton("↻")
        self._codex_refresh_btn.setStyleSheet(
            "QPushButton { min-width: 0px; max-width: 34px; padding: 3px 5px; }"
        )
        self._codex_refresh_btn.setFixedWidth(34)
        self._codex_refresh_btn.setAccessibleName("Refresh Codex models")
        self._codex_refresh_btn.setToolTip("Fetch models for the selected Codex connection.")
        self._codex_refresh_btn.clicked.connect(lambda: self._refresh_codex_models(True))
        model_layout.addWidget(self._codex_refresh_btn)
        layout.addWidget(self._model_row)
        self._provider_model_label = QLabel()
        self._provider_model_label.setWordWrap(True)
        self._provider_model_label.setTextFormat(Qt.PlainText)
        layout.addWidget(self._provider_model_label)
        self._progress = QLabel()
        self._progress.setTextFormat(Qt.PlainText)
        self._progress.setWordWrap(True)
        self._progress.hide()
        layout.addWidget(self._progress)
        from ..llm.codex_subscription import SubscriptionConnection
        self._subscription_connection = SubscriptionConnection()
        self._pending_chunks = []
        self._stream_timer = QtCore.QTimer(self)
        self._stream_timer.setSingleShot(True)
        self._stream_timer.timeout.connect(self._flush_stream)
        self._progress_timer = QtCore.QTimer(self)
        self._progress_timer.timeout.connect(self._update_progress)

        # ── Chat display ──
        self.chat_display = QTextBrowser()
        self.chat_display.setAcceptDrops(False)  # Drops handled by ChatDockWidget
        self.chat_display.setOpenExternalLinks(False)
        self.chat_display.setOpenLinks(False)
        font = QApplication.font()
        font.setPointSize(max(12, font.pointSize()))
        font.setWeight(QtGui.QFont.Normal)
        self.chat_display.setFont(font)
        self.chat_display.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.chat_display.setLineWrapMode(QTextEdit.WidgetWidth)
        self.chat_display.setWordWrapMode(QtGui.QTextOption.WrapAtWordBoundaryOrAnywhere)
        self.chat_display.document().setDocumentMargin(12)
        self.chat_display.setStyleSheet(get_chat_display_stylesheet())
        self.chat_display.anchorClicked.connect(self._handle_anchor_click)
        layout.addWidget(self.chat_display, 1)

        # ── Attachment strip ──
        self._attachment_strip = _AttachmentStrip()
        layout.addWidget(self._attachment_strip)

        # ── Input area ──
        controls = QtWidgets.QGridLayout()
        controls.setHorizontalSpacing(8)
        controls.setVerticalSpacing(8)
        for column in range(3):
            controls.setColumnStretch(column, 1)

        self.input_edit = _ImageAwareTextEdit()
        self.input_edit.setPlaceholderText(translate("ChatDockWidget", "Describe what you want to create..."))
        self.input_edit.setMaximumHeight(80)
        self.input_edit.setFont(font)
        self.input_edit.document().setDocumentMargin(6)
        self.input_edit.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.input_edit.setWordWrapMode(QtGui.QTextOption.WrapAtWordBoundaryOrAnywhere)
        colors = _get_theme_colors()
        self.input_edit.setStyleSheet(
            f"QTextEdit {{ background-color: {colors['chat_bg']}; color: {colors['chat_text']}; "
            f"border: 1px solid {colors['chat_border']}; border-radius: 5px; }}"
        )
        self.input_edit.installEventFilter(self)
        self.input_edit.image_added.connect(self._on_image_added)
        self.input_edit.document_added.connect(self._on_document_added)
        controls.addWidget(self.input_edit, 0, 0, 1, 2)

        # Button column: attach + send
        btn_layout = QVBoxLayout()
        btn_layout.setSpacing(2)

        self._reference_btn = QPushButton(translate("ChatDockWidget", "Reference"))
        self._reference_btn.setToolTip(translate(
            "ChatDockWidget",
            "Attach the current selection as a reference (e.g. @Pad.Face3)"))
        self._reference_btn.clicked.connect(self._add_selection_reference)
        btn_layout.addWidget(self._reference_btn)

        self._attach_btn = QPushButton(translate("ChatDockWidget", "Attach"))
        self._attach_btn.setToolTip(translate("ChatDockWidget", "Attach a file (image, text, or document)"))
        self._attach_btn.clicked.connect(self._attach_file)
        btn_layout.addWidget(self._attach_btn)

        self.send_btn = QPushButton(translate("ChatDockWidget", "Send"))
        self.send_btn.setMinimumHeight(28)
        self.send_btn.setStyleSheet(
            f"QPushButton {{ background-color: {colors['tool_success_border']}; color: white; "
            f"font-weight: bold; padding: 8px 16px; }}"
        )
        self.send_btn.clicked.connect(self._send_message)
        btn_layout.addWidget(self.send_btn)

        controls.addLayout(btn_layout, 0, 2)

        # ── Footer ──
        # Share the action column with Settings so its edges align at any width.

        self._new_chat_btn = QPushButton(translate("ChatDockWidget", "+ New Chat"))
        self._new_chat_btn.clicked.connect(self._new_chat)
        controls.addWidget(self._new_chat_btn, 1, 0)

        self._load_chat_btn = QPushButton(translate("ChatDockWidget", "Load"))
        self._load_chat_btn.setToolTip(translate("ChatDockWidget", "Load a previous chat session"))
        self._load_chat_btn.clicked.connect(self._load_chat)
        controls.addWidget(self._load_chat_btn, 1, 1)

        self._settings_btn = QPushButton(translate("ChatDockWidget", "Settings"))
        self._settings_btn.clicked.connect(self._open_settings)
        controls.addWidget(self._settings_btn, 1, 2)
        self._theme_ui_conflict_buttons = [
            self._settings_btn, self._new_chat_btn, self._load_chat_btn,
        ]

        layout.addLayout(controls)

        self.setWidget(container)

        from ..core.dangerous_mode import get_dangerous_mode
        self.danger_banner.setVisible(get_dangerous_mode().active)

    # ── Theme refresh on show ──────────────────────────────

    def showEvent(self, event):
        """Refresh theme colors when the widget becomes visible."""
        super().showEvent(event)
        refresh_theme_cache()
        self._apply_theme()

    def _resolve_stylesheet_conflict(self, theme_name: str):
        """OpenDark/OpenLight theme packs inject global QPushButton styles that
        override padding/margins, causing button text to be clipped.
        Re-applying explicit padding via setStyleSheet restores correct sizing.
        The shared grid handles the button widths and alignment.
        """
        if theme_name.casefold() in _STYLESHEET_CONFLICT_THEMES:
            for btn in self._theme_ui_conflict_buttons:
                btn.setStyleSheet(
                    "QPushButton { padding: 4px 16px; margin: 1px; }"
                )

    def _apply_theme(self):
        """Reapply all theme-dependent stylesheets."""
        colors = _get_theme_colors()
        theme_name = get_freecad_mode_name(force_refresh=True)
        self._resolve_stylesheet_conflict(theme_name)
        self.widget().setStyleSheet(
            f"#FreeCADAIChatPanel {{ background-color: {colors['panel_bg']}; }}"
            f"#FreeCADAIChatPanel QLabel {{ color: {colors['chat_text']}; }}"
        )
        self.chat_display.setStyleSheet(get_chat_display_stylesheet())
        self.input_edit.setStyleSheet(
            f"QTextEdit {{ background-color: {colors['chat_bg']}; color: {colors['chat_text']}; "
            f"border: 1px solid {colors['chat_border']}; border-radius: 5px; }}"
        )
        if not self.send_btn.isEnabled():
            # Loading state
            self.send_btn.setStyleSheet(
                f"QPushButton {{ background-color: {colors['system_label']}; color: white; "
                f"font-weight: bold; padding: 8px 16px; }}"
            )
        else:
            self.send_btn.setStyleSheet(
                f"QPushButton {{ background-color: {colors['tool_success_border']}; color: white; "
                f"font-weight: bold; padding: 8px 16px; }}"
            )

    # ── Input history ───────────────────────────────────────

    def _refresh_input_history(self) -> None:
        """Rebuild the input-history entries from the current conversation.

        Filters to user messages whose content is a plain string (skips
        multipart messages that carry image attachments). Also skips system
        messages — Conversation.add_system_message stores them as role=user
        with a "[System] " prefix (see freecad_ai/core/conversation.py), and
        those are not real user prompts that belong in the history.
        """
        entries = [
            m["content"]
            for m in self.conversation.messages
            if m.get("role") == "user"
            and isinstance(m.get("content"), str)
            and not m["content"].startswith("[System] ")
        ]
        self._input_history.set_entries(entries)

    def _set_input_text(self, text: str) -> None:
        """Replace input contents and place caret at end without tripping the
        history-reset path that user typing goes through."""
        self._suppress_history_reset = True
        try:
            self.input_edit.setPlainText(text)
            cur = self.input_edit.textCursor()
            cur.movePosition(QTextCursor.End)
            self.input_edit.setTextCursor(cur)
        finally:
            self._suppress_history_reset = False

    # ── Event filter (Enter to send, Up/Down for history) ───

    def eventFilter(self, obj, event):
        if event.type() == QtCore.QEvent.Close and obj is self._get_main_window():
            self._mark_shutdown()
        if obj is self.input_edit and event.type() == QtCore.QEvent.KeyPress:
            if self._handle_input_keypress(event):
                return True
        return super().eventFilter(obj, event)

    def _handle_input_keypress(self, event) -> bool:
        """Return True if the KeyPress was consumed by dock-level handling.

        Covers (1) Enter/Return send, (2) Up/Down history navigation gated on
        caret position, and (3) cycle reset on input-editing keys. Returning
        False lets the keystroke proceed to Qt's default text-edit handling.
        """
        # 1. Enter / Return — existing send behavior (unchanged).
        if event.key() in (Qt.Key_Return, Qt.Key_Enter):
            if event.modifiers() & Qt.ShiftModifier:
                return False  # Shift+Enter: newline
            self._send_message()
            return True

        # 2. History navigation — only when the input is editable.
        if not self.input_edit.isReadOnly():
            cursor = self.input_edit.textCursor()
            # Up/Down at the document edge: consume the event even when the
            # helper returns None (empty / clamped history) — at the edge there
            # is nowhere else for the caret to move, so swallowing the key
            # avoids a dead-feeling keystroke. atStart()/atEnd() are
            # document-level, so in a multi-line draft history only triggers
            # when the caret is at the very first/last position; mid-document
            # arrows fall through below to Qt's default caret movement.
            if event.key() == Qt.Key_Up and cursor.atStart():
                result = self._input_history.up(self.input_edit.toPlainText())
                if result is not None:
                    self._set_input_text(result)
                return True
            if event.key() == Qt.Key_Down and cursor.atEnd():
                result = self._input_history.down()
                if result is not None:
                    self._set_input_text(result)
                return True

            # 3. Reset the history cycle on any input-editing key.
            if self._is_history_reset_key(event):
                if not self._suppress_history_reset:
                    self._input_history.reset()

        return False  # Let Qt handle any non-history keystroke.

    @staticmethod
    def _is_history_reset_key(event) -> bool:
        """Return True if a KeyPress should end the history navigation cycle.

        Triggers on any key that produces a character (event.text() non-empty)
        or any editing key (Backspace/Delete/Home/End). Bare modifier presses
        (Shift/Ctrl/Alt) produce empty text and so do NOT trigger a reset.
        Up/Down are explicitly excluded — they drive the cycle.
        """
        k = event.key()
        if k in (Qt.Key_Up, Qt.Key_Down):
            return False
        if k in (Qt.Key_Backspace, Qt.Key_Delete, Qt.Key_Home, Qt.Key_End):
            return True
        return bool(event.text())

    # ── Actions ─────────────────────────────────────────────

    def _send_message(self):
        """Send the current input to the LLM."""
        compactor = getattr(self, "_compaction_worker", None)
        if compactor is not None:
            self._compaction_worker = None
            compactor.requestInterruption()
            compactor.setParent(None)
            self._detached_workers.append(compactor)
            self._set_loading(False)
            self._progress.setText("Stopped")
            return
        if self._worker and self._worker.isRunning():
            # Button is in "Stop" state — interrupt the in-flight run instead
            # of sending. Input is usually empty here, so this must run before
            # the empty-text guard below.
            self._worker.requestInterruption()
            self._schedule_detach(self._worker)
            return

        text = self.input_edit.toPlainText().strip()
        if not text:
            return

        if get_config().chat_backend == "none":
            self._append_html(render_message("system",
                "Select an API provider or enable ChatGPT in Settings → Subscription."))
            return

        self.input_edit.clear()
        self._retry_count = 0  # Reset retries for new user message
        self._active_skill_name = ""

        # Check for --validate flag
        self._validate_pending = False
        if "--validate" in text:
            text = text.replace("--validate", "").strip()
            self._validate_pending = True

        # Check for skill commands
        if text.startswith("/"):
            handled = self._handle_skill_command(text)
            if handled:
                return

        # Fire user_prompt_submit hook
        from ..hooks import fire_hook
        mode = get_config().mode
        hook_result = fire_hook("user_prompt_submit", {
            "text": text, "images": [], "mode": mode,
        })
        if hook_result.get("block"):
            self._append_html(render_message("system",
                f"Blocked by hook: {hook_result.get('reason', 'no reason given')}"))
            return
        if hook_result.get("modify"):
            text = hook_result["modify"]

        # Show one-time hint if vision not tested and user is sending images
        pending_images = self._attachment_strip.get_images()
        cfg = get_config()
        if (not cfg.uses_codex and pending_images and cfg.provider.vision_detected is None
                and not self._vision_hint_shown):
            self._vision_hint_shown = True
            self._append_html(
                '<div style="color: #888; font-size: 9pt; margin: 4px 12px;">'
                'Tip: click Test Connection in Settings to enable vision auto-detection.'
                '</div>'
            )

        # Collect attached images
        images = pending_images or None

        # Collect attached documents
        pending_docs = self._attachment_strip.get_documents()
        documents = pending_docs or None

        # Collect selection references
        references = self._attachment_strip.get_references() or None

        # Auto-capture viewport if configured
        capture_mode = get_config().viewport_capture
        if capture_mode == "every_message":
            vp_img = self._capture_viewport_for_chat()
            if vp_img:
                images = (images or []) + [vp_img]

        # Prepend pending viewport image (from after_changes mode)
        if getattr(self, "_pending_viewport_image", None):
            images = (images or []) + [self._pending_viewport_image]
            self._pending_viewport_image = None

        # Add to conversation and display
        self.conversation.add_user_message(text, images=images, documents=documents,
                                           references=references)
        self._refresh_input_history()
        display_content = self.conversation.messages[-1]["content"]
        self._append_html(render_message("user", display_content))
        self._attachment_strip.clear()

        # Check if conversation needs compaction
        cfg = get_config()
        if (not cfg.uses_codex
                and self.conversation.needs_compaction(compaction_threshold(cfg))):
            self._compact_and_send()
            return

        self._continue_send()

    def _schedule_detach(self, worker):
        # A child timer dies with the dock under PySide2 and PySide6; the
        # singleShot(ms, context, fn) overload is not in every binding.
        timer = QtCore.QTimer(self)
        timer.setSingleShot(True)
        timer.timeout.connect(self._on_detach_timeout)
        self._detach_pending[timer] = worker
        timer.start(_DETACH_AFTER_MS)

    def _on_detach_timeout(self):
        timer = self.sender()
        worker = self._detach_pending.pop(timer, None)
        if worker is not None:
            self._detach_if_stuck(worker)
        timer.deleteLater()

    def _detach_if_stuck(self, worker):
        """Stop was pressed and ``worker`` is still inside a request that
        ignores interruption -- a connect or read that only returns at its
        timeout, up to 300 s. Let it finish unheard and give the user the
        input back now (#104)."""
        if (worker is not self._worker or not self._turn_open
                or not worker.isRunning()):
            return
        for signal, _ in self._WORKER_SLOTS:
            try:
                getattr(worker, signal).disconnect()
            except (RuntimeError, TypeError):
                pass       # nothing connected
        worker.detach()
        # A running QThread must never be destroyed: hold it until it ends,
        # and not as the dock's child, which Qt deletes at quit.
        worker.setParent(None)
        self._detached_workers.append(worker)
        worker.finished.connect(self._on_detached_finished)
        if not worker.isRunning():   # ended between the check and the connect
            self._release_detached(worker)
        self._store_tool_results(worker._full_response)
        self.conversation.save()
        self._last_worker = worker   # Save Log still wants its trace
        self._worker = None
        self._turn_open = False
        self._set_loading(False)
        cursor = self.chat_display.textCursor()
        cursor.movePosition(QTextCursor.End)
        cursor.insertHtml("</div></div>")
        self._append_html(render_message(
            "system", translate("ChatDockWidget", "⏹ Stopped")))

    def _on_detached_finished(self):
        self._release_detached(self.sender())

    def _release_detached(self, worker):
        if worker in self._detached_workers:
            self._detached_workers.remove(worker)
        worker.deleteLater()

    def _on_image_added(self, media_type: str, base64_data: str):
        """Handle image added via paste or drop."""
        self._attachment_strip.add_image(media_type, base64_data)

    def _on_document_added(self, filename: str, text: str):
        """Handle text file added via paste or drop."""
        self._attachment_strip.add_document(filename, text)

    def _add_selection_reference(self):
        """Capture the current selection as reference chips + @tokens."""
        refs = references_from_selection()
        if not refs:
            self._append_html(render_message(
                "system", translate(
                    "ChatDockWidget",
                    "Nothing selected — select an object, face, or edge in "
                    "the 3D view or model tree, then click Reference.")))
            return
        text = self.input_edit.toPlainText()
        tokens = []
        for ref in refs:
            token = reference_token(ref)
            if self._attachment_strip.add_reference(ref):
                tokens.append(token)  # new chip → insert token
            elif re.search(re.escape(token) + r"(?!\w)(?!\.\w)", text) is None:
                tokens.append(token)  # chip exists, token missing → re-insert
        if not tokens:
            return  # every token is already in the input
        cursor = self.input_edit.textCursor()
        before = text[:cursor.position()]
        separator = "" if not before or before[-1] in (" ", "\n", "\t") else " "
        cursor.insertText(separator + " ".join(tokens) + " ")
        self.input_edit.setTextCursor(cursor)
        self.input_edit.setFocus()

    # ── Dock-level drag-and-drop (accepts drops anywhere on the panel) ──

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls() or event.mimeData().hasImage():
            event.acceptProposedAction()
        else:
            super().dragEnterEvent(event)

    def dragMoveEvent(self, event):
        """Accept drag move so the drop cursor stays valid."""
        if event.mimeData().hasUrls() or event.mimeData().hasImage():
            event.acceptProposedAction()
        else:
            super().dragMoveEvent(event)

    def dropEvent(self, event):
        """Handle files dropped anywhere on the chat panel."""
        import os
        mime = event.mimeData()
        if mime.hasImage() and self.input_edit._images_enabled:
            self.input_edit._process_image_from_mime(mime)
            event.acceptProposedAction()
            return
        if mime.hasUrls():
            for url in mime.urls():
                path = url.toLocalFile()
                if not path:
                    continue
                filename = os.path.basename(path)
                ext = path.rsplit(".", 1)[-1].lower() if "." in path else ""
                # Image files
                if ext in ("png", "jpg", "jpeg", "bmp", "gif", "webp"):
                    if self.input_edit._images_enabled:
                        self.input_edit._process_image_file(path)
                    else:
                        self._append_html(render_message("system",
                            "Cannot attach images — no vision support detected. Check Settings or use a vision-capable model."))
                    event.acceptProposedAction()
                    return
                # Try reading as text
                text = self._read_text_file(path)
                if text is not None:
                    self._attachment_strip.add_document(filename, text)
                    event.acceptProposedAction()
                    return
                # Binary file — try hook
                self._process_file_with_hook(path, filename, ext)
                event.acceptProposedAction()
                return
        super().dropEvent(event)

    # File extensions that can be read as text without external tools.
    _TEXT_EXTENSIONS = {
        "txt", "md", "csv", "tsv", "json", "xml", "yaml", "yml",
        "ini", "cfg", "conf", "toml", "log", "py", "js", "ts",
        "html", "htm", "css", "sql", "sh", "bash", "bat", "ps1",
        "c", "cpp", "h", "hpp", "java", "rs", "go", "rb", "lua",
        "r", "m", "tex", "bib", "svg", "makefile", "dockerfile",
    }

    def _attach_file(self):
        """Open file picker to attach an image or document.

        Routing logic:
        - Image files → sent as base64 vision blocks (handled by LLM vision)
        - Text files → read content, included as text in the message
        - Other files → fire 'file_attach' hook for user-defined conversion;
          if no hook handles the file, show a helpful message
        """
        try:
            import FreeCADGui as Gui
            parent = Gui.getMainWindow()
        except ImportError:
            parent = self
        path, _ = QtWidgets.QFileDialog.getOpenFileName(
            parent,
            translate("ChatDockWidget", "Attach File"),
            "",
            translate("ChatDockWidget",
                      "All supported files (*.png *.jpg *.jpeg *.bmp *.gif *.webp "
                      "*.txt *.md *.csv *.tsv *.json *.xml *.yaml *.yml "
                      "*.ini *.cfg *.conf *.toml *.log *.py *.js *.ts "
                      "*.html *.htm *.css *.sql *.sh *.bash *.svg "
                      "*.c *.cpp *.h *.hpp *.java *.rs *.go *.rb *.lua "
                      "*.pdf *.docx *.xlsx *.odt *.rtf);;"
                      "Images (*.png *.jpg *.jpeg *.bmp *.gif *.webp);;"
                      "Text files (*.txt *.md *.csv *.json *.xml *.yaml *.py *.js *.ts);;"
                      "All files (*)"),
        )
        if not path:
            return
        import os
        ext = path.rsplit(".", 1)[-1].lower() if "." in path else ""
        filename = os.path.basename(path)

        # Route 1: Image files → vision block (requires vision support)
        if ext in ("png", "jpg", "jpeg", "bmp", "gif", "webp"):
            if not self.input_edit._images_enabled:
                self._append_html(render_message("system",
                    "Cannot attach images — no vision support detected. "
                    "Check Settings or use a vision-capable model."))
                return
            self.input_edit._process_image_file(path)
            return

        # Route 2: Try to read as text — known extensions first, then probe
        text = self._read_text_file(path)
        if text is not None:
            self._attachment_strip.add_document(filename, text)
            return

        # Route 3: Binary/unknown files → fire file_attach hook
        self._process_file_with_hook(path, filename, ext)

    def _read_text_file(self, path: str, max_size: int = 512_000) -> str | None:
        """Read a file as text, return content or None if binary/error.

        Rejects known binary formats (by magic bytes) and files
        containing null bytes.
        """
        import os
        try:
            size = os.path.getsize(path)
            if size > max_size:
                self._append_html(render_message("system",
                    f"File too large ({size // 1024} KB). Maximum is {max_size // 1024} KB."))
                return None
            with open(path, "rb") as f:
                raw = f.read()
            if _is_binary_content(raw):
                return None  # Binary file — let the hook handle it
            return raw.decode("utf-8", errors="replace")
        except OSError as e:
            self._append_html(render_message("system", f"Cannot read file: {e}"))
            return None

    def _process_file_with_hook(self, path: str, filename: str, ext: str):
        """Try to convert a file via the file_attach hook."""
        from ..hooks import fire_hook
        import mimetypes
        mime_type = mimetypes.guess_type(path)[0] or "application/octet-stream"
        result = fire_hook("file_attach", {
            "path": path,
            "filename": filename,
            "extension": ext,
            "mime_type": mime_type,
        })
        if result.get("block"):
            self._append_html(render_message("system",
                f"Attachment blocked: {result.get('reason', 'no reason given')}"))
            return
        if result.get("text"):
            self._attachment_strip.add_document(filename, result["text"])
            return
        # No hook handled it
        self._append_html(render_message("system",
            f"No converter for .{ext} files. To handle this format, either:\n"
            f"- Add a file_attach hook (see docs/hooks/file-attach-example/)\n"
            f"- Install an MCP server like markdownify-mcp for rich conversion"))

    def _capture_viewport_for_chat(self) -> dict | None:
        """Capture the viewport and return an image content block dict."""
        from ..utils.viewport import capture_viewport_image, make_image_content_block, RESOLUTION_PRESETS
        cfg = get_config()
        w, h = RESOLUTION_PRESETS.get(cfg.viewport_resolution, (800, 600))
        img_bytes = capture_viewport_image(w, h)
        if img_bytes:
            return make_image_content_block(img_bytes)
        return None

    @staticmethod
    def _codex_key(cfg):
        return (cfg.chat_backend, cfg.codex_auth_key) if cfg.uses_codex else None

    def _sync_connection_controls(self):
        cfg = get_config()
        combo = self.connection_combo
        combo.blockSignals(True)
        combo.clear()
        if cfg.subscription_enabled:
            combo.addItem("Codex · Subscription", "codex")
        for label, profile in cfg.profiles.items():
            title = label if label == profile.name else f"{label} ({profile.name})"
            combo.addItem(f"API · {title}", "provider:" + label)
        selection = cfg.chat_backend if cfg.uses_codex else "provider:" + cfg.active_profile
        combo.setCurrentIndex(combo.findData(selection))
        combo.blockSignals(False)
        self._model_row.setVisible(cfg.uses_codex)
        self._provider_model_label.setVisible(cfg.chat_backend == "provider")
        self._provider_model_label.setText(cfg.provider.model)
        key = self._codex_key(cfg)
        changed = key != self._codex_catalog_key
        if changed:
            self._codex_catalog_key = key
            self._codex_models = self._catalog.models
            self._codex_configured_model = self._catalog.configured_model
        if cfg.uses_codex:
            override = self.conversation.codex_selection
            fill_model_combo(self.codex_model_combo, self._codex_models,
                             override[0] if override else cfg.selected_codex_model)
            self._sync_codex_efforts()
            if changed:
                self._refresh_codex_models()

    def _on_connection_changed(self, index):
        selection = self.connection_combo.itemData(index)
        if not selection:
            return
        cfg = get_config()
        if selection.startswith("provider:"):
            cfg.chat_backend = "provider"
            cfg.active_profile = selection[len("provider:"):]
        elif selection == "codex" and cfg.subscription_enabled:
            cfg.chat_backend = selection
            cfg.active_profile = ""
        else:
            return
        save_current_config()
        notify_config_changed()

    def _refresh_codex_models(self, force=False):
        self._catalog.refresh(force=force)

    def _catalog_changed(self):
        busy = self._catalog.worker is not None
        self._codex_refresh_btn.setText("…" if busy else "↻")
        self._codex_refresh_btn.setEnabled(not busy and not self._turn_open)
        self.codex_model_combo.setToolTip(self._catalog.status)
        self._codex_models = self._catalog.models
        self._codex_configured_model = self._catalog.configured_model
        if get_config().uses_codex:
            self._sync_connection_controls()

    def _on_codex_model_changed(self, index):
        model = self.codex_model_combo.itemData(index) or ""
        effort = self.codex_effort_combo.currentData() if self._codex_models else ""
        self.conversation.codex_selection = (model, effort or "")
        self._sync_codex_efforts()

    def _sync_codex_efforts(self):
        cfg = get_config()
        model, effort = self.conversation.codex_selection or (
            cfg.selected_codex_model, cfg.selected_codex_effort)
        combo = self.codex_effort_combo
        selected = fill_effort_combo(combo, self._codex_models,
                                     self._codex_configured_model, model, effort)
        combo.setEnabled(not self._turn_open and combo.count() > 1)
        if selected != effort:
            self.conversation.codex_selection = (model, selected)

    def _on_codex_effort_changed(self, index):
        self.conversation.codex_selection = (
            self.codex_model_combo.currentData() or "",
            self.codex_effort_combo.itemData(index) or "")

    def _ensure_vision_fallback(self):
        """Connect non-deferred MCP servers and search for a vision fallback.

        Called on startup and after settings changes so that image controls
        can be enabled/disabled correctly without waiting for the first message.
        Non-deferred servers are connected eagerly; deferred servers wait for
        the first Act-mode message.
        """
        cfg = get_config()
        if cfg.uses_codex or cfg.supports_vision or not cfg.mcp_servers:
            return
        if self._vision_fallback_tool is not None:
            return
        # Only connect non-deferred servers at this point
        has_non_deferred = any(
            not s.get("deferred", True) and s.get("enabled", True)
            for s in cfg.mcp_servers
        )
        if has_non_deferred:
            self._connect_mcp_servers(cfg, only_deferred=False)
        # Build registry (with whatever is connected so far) and search
        from ..mcp.manager import get_mcp_manager
        manager = get_mcp_manager()
        if manager.connected_servers:
            from ..tools.setup import create_default_registry
            from ..mcp.manager import find_vision_fallback
            self._tool_registry = create_default_registry()
            self._vision_fallback_tool = find_vision_fallback(self._tool_registry)

    def _refresh_image_controls(self):
        """Enable/disable image controls based on vision capability."""
        cfg = get_config()
        # Disable only when we know there's no vision AND no fallback
        disable = (not cfg.uses_codex
                   and cfg.provider.vision_detected is not None
                   and not cfg.supports_vision
                   and self._vision_fallback_tool is None)

        self.input_edit.set_images_enabled(not disable)
        # Attach button always enabled — supports text/document files regardless of vision
        self._attach_btn.setEnabled(True)

        if disable:
            self._attach_btn.setToolTip(translate("ChatDockWidget",
                "Attach a file (text/document — image attach requires vision)"))
        else:
            self._attach_btn.setToolTip(translate("ChatDockWidget",
                "Attach a file (image, text, or document)"))

    def _open_settings(self):
        """Open the settings dialog.

        Refreshing afterwards is _on_config_changed's job: the dialog
        notifies on OK, and so does Edit → Preferences (#99).
        """
        from .settings_dialog import SettingsDialog
        try:
            import FreeCADGui as Gui
            parent = Gui.getMainWindow()
        except ImportError:
            parent = self
        SettingsDialog(parent, tabbed=True).exec()

    @staticmethod
    def _config_refresh_key(cfg):
        """What _on_config_changed compares: provider, model, MCP servers.

        A deep copy, so an MCP entry edited in place still reads as a
        change on the next comparison.
        """
        return (cfg.provider.name, cfg.provider.model,
                copy.deepcopy(cfg.mcp_servers))

    def _register_config_listener(self):
        """Listen for config saves until this panel is destroyed.

        The listener list holds a bound method, and with it the panel; without
        the removal a closed panel would stay alive there and raise on its
        deleted Qt object at the next save. The lambda, not the bound method,
        is what destroyed calls: by then the wrapper may be half gone.
        """
        self._config_seen = self._config_refresh_key(get_config())
        listener = self._config_listener = self._on_config_changed
        add_config_listener(listener)
        self.destroyed.connect(lambda *_: remove_config_listener(listener))

    def _on_config_changed(self):
        """Refresh what depends on the provider, model and MCP servers."""
        cfg = get_config()
        old_provider, old_model, old_mcp = self._config_seen
        self._config_seen = self._config_refresh_key(cfg)
        if cfg.provider.name != old_provider or cfg.provider.model != old_model:
            self._vision_fallback_tool = None
        if cfg.mcp_servers != old_mcp:
            self._vision_fallback_tool = None
            self._mcp_connected = False
            # Disconnect old MCP servers so stale connections don't linger
            from ..mcp.manager import get_mcp_manager
            get_mcp_manager().disconnect_all()
        self._sync_connection_controls()
        self._ensure_vision_fallback()
        self._refresh_image_controls()

    def _new_chat(self):
        """Start a new conversation."""
        # Clean up optimization state
        if self._optimization_active:
            try:
                from ..tools.optimize_tools import stop_optimization
                stop_optimization()
            except ImportError:
                pass
            self._optimization_active = False

        if self.conversation.messages:
            self.conversation.save()

        self.conversation = Conversation()
        self._progress.hide()
        self._sync_connection_controls()
        self._refresh_input_history()
        self.chat_display.clear()

    def _load_chat(self):
        """Show a dialog to load a previous chat session."""
        saved = Conversation.list_saved()
        if not saved:
            self._append_html(render_message("system", translate("ChatDockWidget", "No saved sessions found.")))
            return

        # Build display items with timestamps and preview
        items = []
        for conv_id in saved[:20]:  # Show last 20
            try:
                conv = Conversation.load(conv_id)
                # Get timestamp from conversation
                import time
                ts = time.strftime("%Y-%m-%d %H:%M", time.localtime(conv.created_at)) if conv.created_at else "?"
                # Get first user message as preview
                preview = ""
                for m in conv.messages:
                    text = Conversation.extract_text(m.get("content", ""))
                    if m["role"] == "user" and not text.startswith("["):
                        preview = text[:60].replace("\n", " ")
                        break
                item_text = f"{ts} | {preview or conv_id}"
                items.append((item_text, conv_id))
            except Exception:
                items.append((conv_id, conv_id))

        # Use QInputDialog to pick a session
        item_labels = [item[0] for item in items]

        try:
            import FreeCADGui as Gui
            parent = Gui.getMainWindow()
        except ImportError:
            parent = self

        from .compat import QtWidgets as _QtWidgets
        selected, ok = _QtWidgets.QInputDialog.getItem(
            parent, translate("ChatDockWidget", "Load Chat Session"),
            translate("ChatDockWidget", "Select a session to resume:"),
            item_labels, 0, False
        )

        if ok and selected:
            idx = item_labels.index(selected)
            conv_id = items[idx][1]

            # Save current conversation first
            if self.conversation.messages:
                self.conversation.save()

            # Load the selected conversation
            try:
                self.conversation = Conversation.load(conv_id)
                self._progress.hide()
                self._sync_connection_controls()
                self._refresh_input_history()
                self._rerender_chat()
                self._append_html(render_message(
                    "system",
                    translate("ChatDockWidget", "Resumed session from {}").format(
                        items[idx][0].split(' | ')[0])
                ))
            except Exception as e:
                self._append_html(render_message(
                    "system",
                    translate("ChatDockWidget", "Failed to load session: {}").format(e)
                ))

    def _compact_and_send(self):
        """Compact conversation by summarizing older messages, then continue sending."""
        self._append_html(
            '<div style="margin: 4px 0; padding: 6px 10px; '
            'background-color: #fff3e0; border-left: 3px solid #ff9800; '
            'border-radius: 0 4px 4px 0; font-size: 12px; color: #e65100;">'
            '{}</div>'.format(
                translate("ChatDockWidget", "Compacting context (~{}k tokens)...").format(
                    self.conversation.estimated_tokens() // 1000))
        )

        # Build summary of older messages (all except last 4)
        keep_recent = 4
        older = self.conversation.messages[:-keep_recent] if len(self.conversation.messages) > keep_recent else []
        if not older:
            # Nothing to compact, just send normally
            self._continue_send()
            return

        summary_text = _compaction_input(older)

        # Use a background thread to generate the summary
        self._set_loading(True)
        self._phase = "Compacting context"
        self._compaction_worker = _CompactionWorker(summary_text, parent=self)
        self._compaction_worker.finished.connect(self._on_compaction_finished)
        self._compaction_worker.start()

    def _on_compaction_finished(self):
        """Handle compaction result and continue sending."""
        compactor = self.sender()
        if compactor is not self._compaction_worker:
            self._release_detached(compactor)
            return
        summary = compactor.summary
        compactor.deleteLater()
        self._compaction_worker = None
        if summary:
            self.conversation.compact(summary, keep_recent=4)
            self._append_html(
                '<div style="margin: 4px 0; padding: 6px 10px; '
                'background-color: #e8f5e9; border-left: 3px solid #4caf50; '
                'border-radius: 0 4px 4px 0; font-size: 12px; color: #2e7d32;">'
                '{}</div>'.format(
                    translate("ChatDockWidget", "Context compacted to ~{}k tokens").format(
                        self.conversation.estimated_tokens() // 1000))
            )
        self._set_loading(False)
        # Continue with the normal send flow
        self._continue_send()

    def _continue_send(self, skill_prompt=""):
        """Continue the send flow after optional compaction."""
        from ..core.system_prompt import build_system_prompt
        mode = get_config().mode
        cfg = get_config()

        # Determine if we should use tools. cfg.supports_tools combines the
        # provider-wide flag with per-model detection from /api/show — so an
        # Ollama embedding/reranker accidentally selected as the main model
        # won't get tools sent to it.
        codex = cfg.uses_codex
        optimize_caching = not codex and cfg.optimize_prompt_caching
        use_tools = cfg.enable_tools and mode == "act" and (codex or cfg.supports_tools)
        filter_names = None
        skill_flow = None

        if use_tools:
            explicit = getattr(self, "_active_skill_name", "") if skill_prompt else ""
            skill_flow = SkillFlow.for_turn(self.conversation.messages, explicit, skill_prompt)
            if skill_flow and not explicit:
                self._active_skill_name = skill_flow.loaded[0]
            # Connect MCP servers on first tool-enabled send
            if not self._mcp_connected:
                self._connect_mcp_servers(cfg)

            from ..tools.setup import create_default_registry

            # Build extra tools for active optimization
            extra_tools = []
            if self._optimization_active:
                try:
                    from ..tools.optimize_tools import get_optimize_iteration_tool, _active_config
                    extra_tools = [get_optimize_iteration_tool()]
                    # Pass the tool executor to the active config so evaluator can dispatch
                    if _active_config is not None:
                        from ..tools.executor_utils import (
                            MainThreadToolExecutor, _HAS_QT,
                        )
                        if _HAS_QT:
                            from ..tools.executor_utils import QtMainThreadToolExecutor
                            executor = QtMainThreadToolExecutor()
                        else:
                            executor = MainThreadToolExecutor()
                        executor.set_registry(None)  # will be set after registry creation
                        _active_config["_tool_executor"] = executor
                except ImportError:
                    pass

            self._tool_registry = create_default_registry(include_mcp=True, extra_tools=extra_tools)

            # Update executor registry if optimization active
            if self._optimization_active and extra_tools:
                try:
                    from ..tools.optimize_tools import _active_config
                    if _active_config and "_tool_executor" in _active_config:
                        _active_config["_tool_executor"].set_registry(self._tool_registry)
                except ImportError:
                    pass

            # Search for vision fallback after registry (with MCP tools) is created
            if not codex and not cfg.supports_vision and self._vision_fallback_tool is None:
                from ..mcp.manager import find_vision_fallback
                self._vision_fallback_tool = find_vision_fallback(self._tool_registry)
                self._refresh_image_controls()

            # Optional tool reranking: filter schemas down to the top-N
            # relevant tools (+ pinned) based on the latest user message.
            if not codex and not skill_prompt and not skill_flow and cfg.rerank_method in ("keyword", "llm"):
                user_text = _extract_latest_user_text(self.conversation)
                pairs = self._tool_registry.list_name_description_pairs()
                ranked = _run_reranker(cfg, pairs, user_text)
                filter_names = set(ranked)
                if self._tool_registry.get("use_skill"):
                    filter_names.add("use_skill")
                try:
                    import FreeCAD as _App
                    _App.Console.PrintMessage(
                        "[FreeCAD AI] Reranker ({}): {} of {} tools -> {}\n".format(
                            cfg.rerank_method, len(filter_names), len(pairs),
                            ", ".join(ranked))
                    )
                except Exception:
                    pass

            system_prompt = build_system_prompt(
                mode=mode, tools_enabled=True,
                override=cfg.system_prompt_override,
                include_document_context=not optimize_caching)
        else:
            self._tool_registry = None
            system_prompt = build_system_prompt(
                mode=mode, override=cfg.system_prompt_override,
                include_document_context=not optimize_caching)

        # Build describe_fn for non-vision LLMs
        describe_fn = None
        if not codex and not cfg.supports_vision:
            fallback = getattr(self, '_vision_fallback_tool', None)
            if fallback and self._tool_registry:
                _reg = self._tool_registry
                _tool = fallback
                def _make_describe(reg, tool_name):
                    def describe(b64_data):
                        result = reg.execute(
                            tool_name, {"image": b64_data, "prompt": "Describe this image in detail."}
                        )
                        if result.success:
                            return result.output
                        raise RuntimeError(result.error or "describe_image failed")
                    return describe
                describe_fn = _make_describe(_reg, _tool)

        # When the model has no vision and no describe_image fallback is
        # available, drop history image blocks to a placeholder so they aren't
        # sent raw to a provider that would reject them (issue #30). When a
        # describe_fn exists, the worker renders descriptions per request.
        strip_images = not codex and not cfg.supports_vision and describe_fn is None
        # Prompt caching (#47): the document state was deliberately left out
        # of the system prompt so the prefix stays byte-identical between
        # turns. Record it on this turn instead, before rendering, so it is
        # delivered at the tail where changing it invalidates nothing ahead
        # of it -- and so every earlier turn renders the bytes it was
        # already sent with. Recording rather than grafting also means the
        # worker's vision-fallback re-render (see _LLMWorker._request) keeps it.
        if optimize_caching:
            from ..core.system_prompt import build_document_context_block
            self.conversation.attach_document_context(
                build_document_context_block())
        else:
            self.conversation.clear_document_context()

        # The window is fixed for the whole turn so later tool rounds don't
        # drop older messages from under the prompt cache (#104, #47).
        start_index = self.conversation.window_start()
        self._start_worker(
            self.conversation, system_prompt,
            registry=self._tool_registry, filter_names=filter_names, skill_prompt=skill_prompt,
            skill_flow=skill_flow,
            describe_fn=describe_fn, strip_images=strip_images,
            start_index=start_index,
            needs_vision=self._needs_vision(
                cfg, self.conversation, start_index))

    @staticmethod
    def _needs_vision(cfg, conversation, start_index) -> bool:
        """Raw images go out only when the chat profile has vision; then
        a fallback without vision must be skipped (#104)."""
        return bool(cfg.supports_vision
                    and conversation.has_images(start_index))

    def _start_worker(self, conversation, system_prompt, **worker_kwargs):
        """Open the AI bubble and start a worker on ``conversation``."""
        self._set_loading(True)
        self._turn_anchor = (self.chat_display.document().characterCount() - 1
                             if hasattr(self, "_stream_timer") else None)
        self._first_token = None
        self._flush_count = self._step_count = 0
        colors = _get_theme_colors()
        self._append_html(
            render_message_header(translate("MessageView", "AI"), colors["assistant_label"])
            + '<p style="white-space: pre-wrap;"></p>'
        )
        self._in_thinking = False
        self._tool_results_stored = False
        self._summary_rendered = False
        self._turn_notes = []
        flow = worker_kwargs.get("skill_flow")
        if flow:
            note = "Skills · " + " → ".join(flow.loaded)
            self._turn_notes.append(note)
            self._append_html(_render_note(note))
        self._turn_start = len(conversation.messages)
        self._turn_mode = get_config().mode
        self._turn_open = True
        worker_type = _CodexWorker if get_config().uses_codex else _LLMWorker
        self._worker = worker_type(conversation, system_prompt, parent=self,
                                   **worker_kwargs)
        if isinstance(self._worker, _CodexWorker) and self._worker.api_key is None:
            # The worker holds the acknowledged checkpoint. Until this turn
            # completes, the native thread may advance beyond the saved chat.
            # An interrupted or crashed turn cannot reuse that stale position.
            if conversation.codex_session is not None:
                conversation.codex_session = None
                conversation.save()
        # Bound dock methods only: a QObject receiver gets its slots queued
        # onto the GUI thread under PySide2 and PySide6 alike. Each slot
        # checks _from_current_worker() itself.
        for signal, slot in self._WORKER_SLOTS:
            getattr(self._worker, signal).connect(getattr(self, slot))
        self._worker.start()

    def _from_current_worker(self) -> bool:
        """Whether the signal being handled comes from the current worker.

        Qt still delivers signals queued before a disconnect(), so a
        detached or replaced worker's last signals must change nothing
        (#104). A direct call (no sender) is always handled."""
        sender = self.sender()
        return sender is None or sender is self._worker

    def _save_session_log(self):
        """Save the current session log as JSON for debugging."""
        import os
        from datetime import datetime

        os.makedirs(LOGS_DIR, exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        filepath = os.path.join(LOGS_DIR, f"session_{timestamp}.json")

        # Build the log from conversation messages
        log_data = {
            "timestamp": datetime.now().isoformat(),
            "messages": [],
        }

        for msg in self.conversation.messages:
            entry = {"role": msg["role"]}
            if "content" in msg and msg["content"]:
                entry["content"] = msg["content"]
            if "tool_calls" in msg:
                entry["tool_calls"] = msg["tool_calls"]
            if "tool_call_id" in msg:
                entry["tool_call_id"] = msg["tool_call_id"]
            log_data["messages"].append(entry)

        # Also include the last worker's tool results if available; after
        # a Stop detached it, the detached worker still has them (#104).
        worker = self._worker or getattr(self, "_last_worker", None)
        if worker and hasattr(worker, "_tool_results") and worker._tool_results:
            log_data["tool_trace"] = worker._tool_results
        if worker and getattr(worker, "fallback_attempts", None):
            log_data["fallback_attempts"] = worker.fallback_attempts

        try:
            with open(filepath, "w") as f:
                json.dump(log_data, f, indent=2, default=str)

            cfg = get_config()
            prune_oldest_files(
                LOGS_DIR,
                lambda n: n.startswith("session_") and n.endswith(".json"),
                cfg.max_session_logs,
                cfg.max_retention_age_days,
            )

            self._append_html(render_message(
                "system",
                translate("ChatDockWidget", "Session log saved to: {}").format(filepath)
            ))
        except Exception as e:
            self._append_html(render_message(
                "system",
                translate("ChatDockWidget", "Failed to save log: {}").format(e)
            ))

    def _auto_save_log(self):
        """Auto-save tool trace after each tool-using response."""
        import os
        from datetime import datetime

        os.makedirs(LOGS_DIR, exist_ok=True)

        filepath = os.path.join(LOGS_DIR, "latest_session.json")

        log_data = {
            "timestamp": datetime.now().isoformat(),
            "tool_trace": [],
        }

        if self._worker and hasattr(self._worker, "_tool_results"):
            for turn_idx, turn in enumerate(self._worker._tool_results):
                turn_data = {
                    "turn": turn_idx + 1,
                    "assistant_text": turn["assistant_text"],
                    "tool_calls": [],
                }
                for tc, result in zip(turn["tool_calls"], turn["results"]):
                    turn_data["tool_calls"].append({
                        "name": tc["name"],
                        "arguments": tc["arguments"],
                        "result": result["content"],
                    })
                log_data["tool_trace"].append(turn_data)

        try:
            with open(filepath, "w") as f:
                json.dump(log_data, f, indent=2, default=str)
        except Exception:
            pass  # Don't disrupt the UI for auto-save failures

    # ── Streaming handlers ──────────────────────────────────

    @contextmanager
    def _chat_end(self):
        """Follow new text only while the reader is at the bottom."""
        display = self.chat_display
        bar = display.verticalScrollBar()
        follow = bar.maximum() - bar.value() <= 3 and not display.textCursor().hasSelection()
        cursor = QTextCursor(display.document())
        cursor.movePosition(QTextCursor.End)
        yield cursor
        if follow:
            display.setTextCursor(cursor)
            display.ensureCursorVisible()

    @Slot(str)
    def _on_thinking(self, chunk):
        """Handle a thinking/reasoning delta — render dimmed."""
        if not self._from_current_worker():
            return
        if getattr(self, "_pending_chunks", None):
            self._flush_stream()
        colors = _get_theme_colors()
        if not self._in_thinking:
            self._in_thinking = True
            self._append_html(
                render_message_header(translate("ChatDockWidget", "Thinking..."),
                                      colors["thinking_label"])
                + '<p style="white-space: pre-wrap;"></p>'
            )

        with self._chat_end() as cursor:
            text_format = QtGui.QTextCharFormat()
            text_format.setFont(self.chat_display.font())
            text_format.setFontPointSize(10)
            text_format.setFontItalic(True)
            text_format.setForeground(QtGui.QColor(colors["thinking_text"]))
            cursor.insertText(chunk, text_format)

    @Slot(str)
    def _on_token(self, chunk):
        """Append streamed text without moving the reader's selection."""
        if not self._from_current_worker():
            return
        if getattr(self, "_turn_open", False) and hasattr(self, "_stream_timer"):
            if self._first_token is None:
                self._first_token = time.monotonic() - self._started_at
            self._pending_chunks.append(chunk)
            if not self._stream_timer.isActive():
                self._stream_timer.start(35)
            return
        self._insert_stream(chunk)

    def _flush_stream(self):
        if self._pending_chunks:
            self._stream_timer.stop()
            chunk = "".join(self._pending_chunks)
            self._pending_chunks.clear()
            self._flush_count += 1
            self._insert_stream(chunk)

    def _insert_stream(self, chunk):
        with self._chat_end() as cursor:
            if self._in_thinking:
                self._in_thinking = False
                cursor.insertBlock()
            text_format = QtGui.QTextCharFormat()
            text_format.setFont(self.chat_display.font())
            text_format.setForeground(QtGui.QColor(_get_theme_colors()["chat_text"]))
            cursor.insertText(chunk, text_format)

    def _store_tool_results(self, full_response=""):
        """Store tool results from worker into conversation. Idempotent — skips if already stored."""
        try:
            final_reasoning = getattr(self._worker, "_final_reasoning", "")
            if not (self._worker and self._worker._tool_results):
                if full_response:
                    self.conversation.add_assistant_message(
                        full_response, reasoning_content=final_reasoning)
                return

            # Guard against double-storage (e.g., if both response_finished and error fire)
            if getattr(self, '_tool_results_stored', False):
                return
            self._tool_results_stored = True

            try:
                for turn_info in self._worker._tool_results:
                    tc_dicts = turn_info["tool_calls"]
                    self.conversation.add_assistant_message(
                        turn_info["assistant_text"], tool_calls=tc_dicts,
                        reasoning_content=turn_info.get("reasoning"),
                    )
                    for r in turn_info["results"]:
                        self.conversation.add_tool_result(r["tool_call_id"], r["content"])
                # Store the final text-only response
                # Extract just the final part (after last tool round)
                last_tool_end = sum(
                    len(t["assistant_text"]) for t in self._worker._tool_results
                )
                final_text = full_response[last_tool_end:] if last_tool_end < len(full_response) else full_response
                if final_text.strip():
                    self.conversation.add_assistant_message(
                        final_text, reasoning_content=final_reasoning)
            except Exception as e:
                try:
                    import FreeCAD
                    FreeCAD.Console.PrintError(f"_store_tool_results error: {e}\n")
                except Exception:
                    pass
                # Fallback: store at least the full response text
                if full_response.strip():
                    self.conversation.add_assistant_message(full_response)
        finally:
            # Every exit, including the double-storage guard: idempotent.
            _attach_turn_notes(self.conversation.messages,
                               getattr(self, "_turn_start", None),
                               getattr(self, "_turn_notes", None))

    @Slot(str)
    def _on_response_finished(self, full_response):
        """Handle completion of LLM response."""
        if not self._from_current_worker():
            return
        self._turn_open = False
        self._store_tool_results(full_response)
        self._set_loading(False)
        if isinstance(self._worker, _CodexWorker) and self._worker.api_key is None:
            if self._worker.completed_thread_id:
                self.conversation.codex_session = CodexSession(
                    self._worker.completed_thread_id, len(self.conversation.messages),
                    self._worker.tools_digest)
            else:
                self.conversation.codex_session = self._worker.retry_checkpoint

        # Auto-save conversation for resume capability
        self.conversation.save()

        # Post-response hook
        from ..hooks import fire_hook
        fire_hook("post_response", {
            "response_text": full_response,
            "tool_calls_count": len(self._worker._tool_results) if self._worker and self._worker._tool_results else 0,
            "mode": getattr(self, "_turn_mode", get_config().mode),
        })

        # Auto-save session log when tool calls were used
        if self._worker and self._worker._tool_results:
            self._auto_save_log()

        started = time.monotonic()
        anchor = getattr(self, "_turn_anchor", None)
        self._rerender_chat(anchor=anchor)
        if anchor is not None:
            first = f"{self._first_token:.2f}s" if self._first_token is not None else "—"
            stats = (f"First text {first} · {self._flush_count} updates · "
                     f"{self._step_count} tools · render {(time.monotonic()-started)*1000:.1f} ms"
                     f" · total {time.monotonic()-self._started_at:.2f}s")
            self._progress.setToolTip(stats)
            logger.info("Chat timings: %s", stats)

        # Warn when the model ran out of output budget mid-answer. Without this
        # the plan just stops mid-line with no explanation (issue #50).
        if self._worker and self._worker._response_truncated:
            self._append_html(render_truncation_warning(
                self._worker._response_max_tokens or get_config().max_tokens))

        # Tool call summary (after re-render so it's not wiped)
        if self._worker and self._worker._tool_timeline and not getattr(self, '_summary_rendered', False):
            self._summary_rendered = True
            from .message_view import render_tool_summary
            self._append_html(render_tool_summary(self._worker._tool_timeline))

        # Handle code execution based on the mode used for this turn.
        mode = getattr(self, "_turn_mode", get_config().mode)
        if not (self._worker and (self._worker._tool_results or
                                 getattr(self._worker, "_codex_stopped", False))):
            code_blocks = extract_code_blocks(full_response)
            if code_blocks and mode == "act":
                if getattr(self._worker, "_isolated_only", False):
                    self._append_html(render_message("system", _ISOLATION_ERROR))
                else:
                    self._handle_act_mode(code_blocks)

        # After-changes viewport capture: queue screenshot for next message
        capture_mode = get_config().viewport_capture
        if capture_mode == "after_changes" and self._worker and self._worker._tool_results:
            vp_img = self._capture_viewport_for_chat()
            if vp_img:
                self._pending_viewport_image = vp_img

        # Run geometry validation if --validate was requested
        if getattr(self, "_validate_pending", False):
            self._validate_pending = False
            self._run_post_validation()

    def _run_post_validation(self):
        """Run geometry validation after skill completes."""
        from .message_view import render_message

        skill_name = getattr(self, "_active_skill_name", "")
        if not skill_name:
            self._append_html(render_message("system",
                "No skill detected \u2014 cannot validate without VALIDATION.md."))
            return

        try:
            from ..extensions.skills import SkillsRegistry
            registry = SkillsRegistry()
            skill = registry.get_skill(skill_name)
        except Exception:
            self._append_html(render_message("system",
                f"Could not load skill '{skill_name}'."))
            return

        if not skill or not skill.validation_path:
            self._append_html(render_message("system",
                f"Skill '{skill_name}' has no VALIDATION.md \u2014 skipping validation."))
            return

        try:
            with open(skill.validation_path) as f:
                validation_content = f.read()
        except OSError as e:
            self._append_html(render_message("system",
                f"Could not read VALIDATION.md: {e}"))
            return

        # Get params from report_skill_params tool
        from ..tools.freecad_tools import (
            get_reported_skill_params, clear_reported_skill_params,
        )
        params = get_reported_skill_params() or {}
        clear_reported_skill_params()

        if not params:
            self._append_html(render_message("system",
                "No parameters reported \u2014 LLM did not call report_skill_params. "
                "Cannot validate."))
            return

        try:
            import FreeCAD as App
            doc = App.ActiveDocument
        except ImportError:
            self._append_html(render_message("system",
                "FreeCAD not available \u2014 cannot validate."))
            return

        if not doc:
            self._append_html(render_message("system",
                "No active document \u2014 cannot validate."))
            return

        from ..extensions.skill_validator import validate_skill, compute_pass_rate
        results = validate_skill(doc, params, validation_content)

        if not results:
            self._append_html(render_message("system",
                "No validation checks found."))
            return

        # Format results
        passed = sum(1 for r in results if r.passed)
        lines = [f"Validation: {passed}/{len(results)} checks passed"]
        for r in results:
            icon = "\u2713" if r.passed else "\u2717"
            lines.append(f"  {icon}  {r.message}")

        self._append_html(render_message("system", "\n".join(lines)))

    @Slot(str)
    def _on_error(self, error_msg):
        """Handle LLM communication error.

        Preserves any tool results from earlier turns, then appends the error
        without re-rendering (to keep the streaming HTML intact).
        """
        if not self._from_current_worker():
            return
        self._turn_open = False
        self._set_loading(False)

        # Store any tool results that were collected before the error
        self._store_tool_results()
        if isinstance(self._worker, _CodexWorker) and self._worker.api_key is None:
            self.conversation.codex_session = self._worker.retry_checkpoint

        # Save conversation so tool results aren't lost
        if len(self.conversation.messages) > 1:
            self.conversation.save()
            if self._worker and self._worker._tool_results:
                self._auto_save_log()

        # Preserve the tool trace and the actual failure if a turn ends early.
        if self._worker and self._worker._tool_results:
            summary_parts = []
            for turn in self._worker._tool_results:
                for tc, r in zip(turn["tool_calls"], turn["results"]):
                    summary_parts.append(f"- **{tc['name']}**: {r['content']}")
            summary = "\n".join(summary_parts)
            error_summary = (
                translate("ChatDockWidget", "Error: ") + error_msg + "\n\n" + summary
            )
            self._append_html(render_message(
                "assistant", error_summary
            ))
            # Store the summary in conversation
            self.conversation.add_assistant_message(error_summary)
            _attach_turn_notes(self.conversation.messages,
                               getattr(self, "_turn_start", None),
                               getattr(self, "_turn_notes", None))
            self.conversation.save()
        else:
            # No tool results — show the raw error
            self._append_html(render_message("system", translate("ChatDockWidget", "Error: ") + error_msg))

    # ── Tool call handlers ──────────────────────────────────

    @Slot(str, str)
    def _on_tool_call_started(self, tool_name, call_id):
        """Render tool call start in the chat."""
        if not self._from_current_worker():
            return
        self._step_count = getattr(self, "_step_count", 0) + 1
        self._phase = f"Step {self._step_count} · {tool_name}"
        if hasattr(self, "_progress"):
            self._update_progress()
        self._append_html(render_tool_call(tool_name, call_id, started=True))

    @Slot(str, str, bool, str)
    def _on_tool_call_finished(self, tool_name, call_id, success, output):
        """Render tool call result in the chat."""
        if not self._from_current_worker():
            return
        self._phase = "Thinking"
        self._append_html(render_tool_call(
            tool_name, call_id, started=False, success=success, output=output
        ) + '<p style="white-space: pre-wrap;"></p>')

    def _on_vision_note(self, message: str):
        """Show a subtle note when images are auto-described."""
        if not self._from_current_worker():
            return
        self._append_html(
            f'<div style="color: #888; font-size: 9pt; margin: 2px 12px;">'
            f'{message}</div>'
        )

    def _on_fallback_note(self, text: str):
        """Show which profile answered after a failover (#104). Display
        only: kept on the turn's reply for the re-render, never sent to a
        model."""
        if not self._from_current_worker():
            return
        self._turn_notes.append(text)
        self._append_html(_render_note(text))

    def _on_context_note(self, key: str, text: str):
        """Show a context warning, once per chat and model/window (#158)."""
        if not self._from_current_worker():
            return
        shown = (self.conversation.conversation_id, key)
        if shown in self._context_warned:
            return
        self._context_warned.add(shown)
        self._turn_notes.append(text)
        self._append_html(_render_note(text))

    @Slot(str, str)
    def _execute_tool_call(self, tool_name, arguments_json):
        """Execute a tool call on the main thread. Connected to worker's tool_exec_requested signal."""
        if not self._from_current_worker():
            return
        worker = self._worker
        if worker.isInterruptionRequested():
            return
        if not self._tool_registry:
            result = {"success": False, "output": "", "error": "No tool registry"}
        else:
            try:
                arguments = json.loads(arguments_json)
            except json.JSONDecodeError:
                arguments = {}
            from ..core.executor import modeling_worker
            token = modeling_worker.set(worker)
            try:
                tool_result = self._tool_registry.execute(tool_name, arguments)
                if getattr(worker, "_skill_flow", None):
                    SkillFlow.check_result(tool_name, arguments, tool_result)
            finally:
                modeling_worker.reset(token)
            result = {
                "success": tool_result.success,
                "output": tool_result.output,
                "error": tool_result.error,
            }

        # Signal the worker thread that the result is ready
        if worker is self._worker:
            worker.set_tool_result(result)

    # ── Code execution ──────────────────────────────────────

    def _handle_act_mode(self, code_blocks):
        """Execute code blocks in Act mode."""
        cfg = get_config()

        for code in code_blocks:
            if cfg.auto_execute:
                result = execute_code(code)
            else:
                try:
                    import FreeCADGui as Gui
                    parent = Gui.getMainWindow()
                except ImportError:
                    parent = self
                dlg = CodeReviewDialog(code, parent)
                dlg.exec()
                if dlg.fix_requested and dlg.last_error_result:
                    self._handle_execution_error(dlg.last_error_result)
                    return
                result = dlg.get_result()
                if not result:
                    continue

            self._append_html(render_execution_result(
                result.success, result.stdout, result.stderr
            ))

            if result.success:
                # Reset retry counter on success
                self._retry_count = 0
            else:
                self._handle_execution_error(result)
                break

    def _handle_execution_error(self, result):
        """Handle code execution failure — send error back to LLM for self-correction."""
        if self._retry_count >= get_config().max_retries:
            self._append_html(render_message(
                "system",
                translate("ChatDockWidget",
                          "Max retries ({}) reached. "
                          "Please review the error and provide guidance.").format(
                    get_config().max_retries)
            ))
            self._retry_count = 0
            return

        self._retry_count += 1
        error_msg = translate(
            "ChatDockWidget",
            "The code failed with the following error:\n\n"
            "{}\n\n"
            "Please fix the code and try again. (Attempt {}/{})").format(
                result.stderr, self._retry_count, get_config().max_retries)

        # Attach a viewport snapshot so vision-capable LLMs can see the state
        # that produced the error — especially useful for "runs but result is
        # wrong" cases the user flagged via the Fix-with-AI composer.
        capture_mode = get_config().viewport_capture
        vp_img = (self._capture_viewport_for_chat()
                  if capture_mode != "off" else None)
        self.conversation.add_system_message(
            error_msg, images=[vp_img] if vp_img else None)
        self._append_html(render_message("system", error_msg))

        from ..core.system_prompt import build_system_prompt
        mode = get_config().mode
        cfg = get_config()
        codex = cfg.uses_codex
        optimize_caching = not codex and cfg.optimize_prompt_caching
        system_prompt = build_system_prompt(
            mode=mode, override=cfg.system_prompt_override,
            include_document_context=not optimize_caching)
        # Same tail delivery as the main send path (#47). The turn being
        # re-sent is the [System] error message added just above.
        if optimize_caching:
            from ..core.system_prompt import build_document_context_block
            self.conversation.attach_document_context(
                build_document_context_block())
        else:
            self.conversation.clear_document_context()

        # This retry attached a viewport snapshot above; drop history images
        # for non-vision models so they aren't sent raw (issue #30). The
        # worker renders the turn for whichever profile answers, like the
        # main send path -- this used to render OpenAI style from
        # cfg.provider.model whatever the vendor (#104).
        start_index = self.conversation.window_start()
        self._start_worker(
            self.conversation, system_prompt,
            strip_images=not codex and not cfg.supports_vision, start_index=start_index,
            needs_vision=self._needs_vision(
                cfg, self.conversation, start_index))

    def execute_code_from_plan(self, code):
        """Execute a code block from Plan mode (called from Execute button)."""
        try:
            import FreeCADGui as Gui
            parent = Gui.getMainWindow()
        except ImportError:
            parent = self
        dlg = CodeReviewDialog(code, parent)
        dlg.exec()
        if dlg.fix_requested and dlg.last_error_result:
            self._handle_execution_error(dlg.last_error_result)
            return
        result = dlg.get_result()

        if result:
            self._append_html(render_execution_result(
                result.success, result.stdout, result.stderr
            ))
            if result.success:
                self.conversation.add_system_message(
                    translate("ChatDockWidget", "Code executed successfully.") + "\n" + result.stdout
                )
            else:
                self.conversation.add_system_message(
                    translate("ChatDockWidget", "Code execution failed:") + "\n" + result.stderr
                )

    # ── Skill commands ──────────────────────────────────────

    def _handle_skill_command(self, text):
        """Handle /command-style skill invocations. Returns True if handled."""
        from ..extensions.skills import SkillsRegistry
        registry = SkillsRegistry()
        result = registry.match_command(text)
        if not result:
            return False

        skill_name, args = result
        skill = registry.get_skill(skill_name)
        if not skill:
            return False

        # Collect attachments (images/documents) from the strip and attach
        # them to the visible user message, same as a regular send.
        pending_images = self._attachment_strip.get_images() or None
        pending_docs = self._attachment_strip.get_documents() or None
        pending_refs = self._attachment_strip.get_references() or None

        # Display the command (with any attachments)
        self.conversation.add_user_message(text, images=pending_images,
                                           documents=pending_docs,
                                           references=pending_refs)
        display_content = self.conversation.messages[-1]["content"]
        self._append_html(render_message("user", display_content))
        self._attachment_strip.clear()

        # Execute the skill
        exec_result = registry.execute_skill(skill_name, args)

        # Check if this is the optimize-skill handler
        if skill_name == "optimize-skill" and exec_result.get("inject_prompt"):
            self._optimization_active = True

        self._active_skill_name = skill_name

        if exec_result.get("inject_prompt"):
            self._continue_send(skill_prompt=exec_result["inject_prompt"])
        elif exec_result.get("output"):
            self._append_html(render_message("system", exec_result["output"]))
            self.conversation.add_system_message(exec_result["output"])
        elif exec_result.get("error"):
            self._append_html(render_message(
                "system", translate("ChatDockWidget", "Error: ") + exec_result["error"]))

        return True

    # ── UI helpers ──────────────────────────────────────────

    def _append_html(self, html_str):
        """Append a message without interrupting scrollback."""
        if getattr(self, "_pending_chunks", None):
            self._flush_stream()
        with self._chat_end() as cursor:
            if cursor.block().length() > 1:
                cursor.insertBlock(QtGui.QTextBlockFormat(), QtGui.QTextCharFormat())
            cursor.insertHtml(html_str)

    def _rerender_chat(self, anchor=None):
        """Format only the completed turn, or rebuild on history changes."""
        self._turn_anchor = None
        try:
            messages = self.conversation.messages
            if anchor is not None and 0 <= anchor < self.chat_display.document().characterCount():
                messages = messages[self._turn_start:]
            else:
                anchor = None
            html_parts = []
            mode = get_config().mode
            tool_results = {
                msg["tool_call_id"]: msg.get("content", "")
                for msg in messages
                if msg["role"] == "tool_result"
            }

            for msg in messages:
                for note in msg.get("notes", ()):
                    html_parts.append(_render_note(note))
                if msg["role"] == "tool_result":
                    # Results are rendered alongside the matching tool call.
                    continue
                elif msg["role"] == "assistant" and msg.get("tool_calls"):
                    # Render assistant text + tool call indicators
                    if msg.get("content"):
                        html_parts.append(render_message("assistant", msg["content"]))
                    for tc in msg["tool_calls"]:
                        output = tool_results.get(tc["id"])
                        html_parts.append(render_tool_call(
                            tc["name"], tc["id"], started=output is None,
                            success=not (output or "").startswith("Error: "),
                            output=output or "",
                        ))
                else:
                    html_parts.append(render_message(msg["role"], msg.get("content", "")))

                if mode == "plan" and msg["role"] == "assistant":
                    content = Conversation.extract_text(msg.get("content", ""))
                    for code in extract_code_blocks(content):
                        html_parts.append(render_plan_buttons(code))
                    # A block cut off at max_tokens gets Copy but not Execute —
                    # running a half-written script would fail or leave partial
                    # geometry behind (issue #50).
                    partial = extract_truncated_block(content)
                    if partial:
                        html_parts.append(render_plan_buttons(partial, allow_execute=False))

            full_html = "".join(html_parts)
            scrollbar = self.chat_display.verticalScrollBar()
            old_position = scrollbar.value()
            follow = old_position == scrollbar.maximum()
            if anchor is None:
                self.chat_display.setHtml(full_html)
            else:
                with self._chat_end() as cursor:
                    cursor.beginEditBlock()
                    try:
                        cursor.setPosition(anchor)
                        cursor.movePosition(QTextCursor.End, QTextCursor.KeepAnchor)
                        cursor.removeSelectedText()
                        if cursor.block().length() > 1:
                            cursor.insertBlock(QtGui.QTextBlockFormat(), QtGui.QTextCharFormat())
                        cursor.insertHtml(full_html)
                    finally:
                        cursor.endEditBlock()
            scrollbar.setValue(scrollbar.maximum() if follow else old_position)
        except Exception:
            logger.exception("Failed to render chat history")

    def _handle_anchor_click(self, url):
        """Handle clicks on anchor links in the chat (Execute/Copy/Image buttons)."""
        import base64
        url_str = url.toString() if hasattr(url, "toString") else str(url)

        if url_str.startswith("image:"):
            self._show_image_dialog(url_str)
            return
        elif url_str.startswith("execute:"):
            encoded = url_str[8:]
            try:
                code = base64.b64decode(encoded).decode()
                self.execute_code_from_plan(code)
            except Exception:
                pass
        elif url_str.startswith("copy:"):
            encoded = url_str[5:]
            try:
                code = base64.b64decode(encoded).decode()
                clipboard = QApplication.clipboard()
                clipboard.setText(code)
            except Exception:
                pass

    def _show_image_dialog(self, url_str: str):
        """Show a full-size image in a dialog when a thumbnail is clicked."""
        import base64 as b64
        try:
            block_idx = int(url_str.split(":", 1)[1])
        except (ValueError, IndexError):
            return

        # Find the most recent message with content blocks containing this index
        for msg in reversed(self.conversation.messages):
            content = msg.get("content")
            if isinstance(content, list) and block_idx < len(content):
                block = content[block_idx]
                if block.get("type") == "image":
                    img_data = b64.b64decode(block["data"])
                    pixmap = QtGui.QPixmap()
                    pixmap.loadFromData(img_data)
                    if pixmap.isNull():
                        return

                    dlg = QtWidgets.QDialog(self)
                    dlg.setWindowTitle("Image")
                    dlg_layout = QVBoxLayout(dlg)
                    label = QLabel()
                    # Scale down if very large
                    try:
                        screen_size = QtWidgets.QApplication.primaryScreen().availableGeometry()
                        max_w = int(screen_size.width() * 0.8)
                        max_h = int(screen_size.height() * 0.8)
                    except Exception:
                        max_w, max_h = 1024, 768
                    if pixmap.width() > max_w or pixmap.height() > max_h:
                        pixmap = pixmap.scaled(max_w, max_h, Qt.KeepAspectRatio,
                                               Qt.SmoothTransformation)
                    label.setPixmap(pixmap)
                    dlg_layout.addWidget(label)
                    dlg.show()
                    return

    def _update_progress(self):
        elapsed = int(time.monotonic() - self._started_at)
        self._progress.setText(f"{self._phase} · {elapsed}s")

    def _set_loading(self, loading):
        """Enable/disable input while LLM is processing."""
        if getattr(self, "_pending_chunks", None):
            self._flush_stream()
        colors = _get_theme_colors()
        if loading:
            self._phase = "Thinking"
            self._progress.setToolTip("")
            self._progress.show()
            self._started_at = time.monotonic()
            self._progress_timer.start(1000)
            self._update_progress()
        elif self._progress_timer.isActive():
            self._progress_timer.stop()
            usage = getattr(self._worker, "token_usage", {})
            tokens = (usage.get("last") or {}).get("totalTokens") if isinstance(usage, dict) else None
            window = usage.get("modelContextWindow") if tokens is not None else None
            self._phase = (f"{tokens:,}" + (f" / {window:,}" if window else "") + " tokens"
                           if isinstance(tokens, int) else
                           f"~{self.conversation.estimated_tokens():,} local tokens")
            self._update_progress()
        self.send_btn.setEnabled(True)
        self.input_edit.setReadOnly(loading)
        self._settings_btn.setEnabled(not loading)
        self._new_chat_btn.setEnabled(not loading)
        self._load_chat_btn.setEnabled(not loading)
        self.connection_combo.setEnabled(not loading)
        self.codex_model_combo.setEnabled(not loading)
        self.codex_effort_combo.setEnabled(not loading and self.codex_effort_combo.count() > 1)
        self._codex_refresh_btn.setEnabled(not loading and self._catalog.worker is None)
        if loading:
            self.send_btn.setText("Stop")
            self.send_btn.setStyleSheet(
                f"QPushButton {{ background-color: {colors['system_label']}; color: white; "
                f"font-weight: bold; padding: 8px 16px; }}"
            )
        else:
            self.send_btn.setText(translate("ChatDockWidget", "Send"))
            self.send_btn.setStyleSheet(
                f"QPushButton {{ background-color: {colors['tool_success_border']}; color: white; "
                f"font-weight: bold; padding: 8px 16px; }}"
            )

    def _connect_mcp_servers(self, cfg, *, only_deferred=None):
        """Connect to configured MCP servers.

        Args:
            only_deferred: If True, connect only deferred servers.
                If False, connect only non-deferred servers.
                If None, connect all servers.
        """
        if not cfg.mcp_servers:
            self._mcp_connected = True
            return
        try:
            from ..mcp.manager import get_mcp_manager
            manager = get_mcp_manager()
            prev_servers = set(manager.connected_servers)
            manager.connect_all(cfg.mcp_servers, only_deferred=only_deferred)
            if only_deferred is None or only_deferred is True:
                self._mcp_connected = True
            new_servers = set(manager.connected_servers) - prev_servers
            if new_servers:
                self._append_html(
                    '<div style="margin: 4px 0; padding: 4px 8px; '
                    'background-color: #e8f5e9; border-left: 3px solid #4caf50; '
                    'border-radius: 0 4px 4px 0; font-size: 11px; color: #2e7d32;">'
                    '{}</div>'.format(
                        translate("ChatDockWidget", "MCP: connected to {}").format(
                            ", ".join(sorted(new_servers))))
                )
        except Exception as e:
            if only_deferred is None or only_deferred is True:
                self._mcp_connected = True  # Don't retry on failure
            self._append_html(
                '<div style="margin: 4px 0; padding: 4px 8px; '
                'background-color: #fff3e0; border-left: 3px solid #ff9800; '
                'border-radius: 0 4px 4px 0; font-size: 11px; color: #e65100;">'
                '{}</div>'.format(
                    translate("ChatDockWidget", "MCP connection error: {}").format(str(e)))
            )

    def closeEvent(self, event):
        """Save conversation, dock layout, and disconnect MCP when widget is closed."""
        if self.conversation.messages:
            self.conversation.save()
        # Snapshot final dock layout — dockLocationChanged/topLevelChanged
        # don't always fire for tabify-by-drag, so closeEvent is our backstop.
        self._save_dock_state()
        # Disconnect MCP servers
        if self._mcp_connected:
            try:
                from ..mcp.manager import get_mcp_manager
                get_mcp_manager().disconnect_all()
            except Exception:
                pass
        super().closeEvent(event)


# ── Dock layout persistence helpers ─────────────────────────

def _area_to_str(area):
    """Convert Qt.DockWidgetArea to a JSON-friendly string."""
    mapping = {
        Qt.LeftDockWidgetArea: "left",
        Qt.RightDockWidgetArea: "right",
        Qt.TopDockWidgetArea: "top",
        Qt.BottomDockWidgetArea: "bottom",
    }
    return mapping.get(area, "")


def _str_to_area(s):
    """Inverse of _area_to_str. Defaults to right on unknown."""
    mapping = {
        "left": Qt.LeftDockWidgetArea,
        "right": Qt.RightDockWidgetArea,
        "top": Qt.TopDockWidgetArea,
        "bottom": Qt.BottomDockWidgetArea,
    }
    return mapping.get(s, Qt.RightDockWidgetArea)


def _apply_saved_dock_state(mw, dock):
    """Reposition dock per saved AppConfig fields.

    Must be called after mw.addDockWidget. Prefers the full mw.saveState()
    blob (captures tabification); falls back to the surgical fields if the
    blob is absent or restoreState rejects it.
    """
    cfg = get_config()

    restored_via_state = False
    if cfg.chat_dock_mw_state:
        try:
            import base64
            raw = base64.b64decode(cfg.chat_dock_mw_state.encode("ascii"))
            ba = QtCore.QByteArray(raw)
            restored_via_state = bool(mw.restoreState(ba))
        except Exception:
            restored_via_state = False

    if restored_via_state:
        # Qt handled area, tabification, and splitter sizes. Apply floating
        # geometry only — restoreState sometimes loses the exact window rect
        # for floating docks.
        if cfg.chat_dock_floating and len(cfg.chat_dock_geometry) == 4:
            try:
                dock.setFloating(True)
                x, y, w, h = cfg.chat_dock_geometry
                dock.setGeometry(int(x), int(y), int(w), int(h))
            except Exception:
                pass
        return

    # Fallback path: surgical fields used only when mw.saveState blob is
    # absent (first run) or restoreState fails.
    try:
        for name in cfg.chat_dock_tabified_with or []:
            if not name:
                continue
            sibling = mw.findChild(QDockWidget, name)
            if sibling is not None and sibling is not dock:
                mw.tabifyDockWidget(sibling, dock)
        if cfg.chat_dock_floating and len(cfg.chat_dock_geometry) == 4:
            dock.setFloating(True)
            x, y, w, h = cfg.chat_dock_geometry
            dock.setGeometry(int(x), int(y), int(w), int(h))
    except Exception:
        pass


# ── Singleton access ────────────────────────────────────────

_dock_widget = None


def get_chat_dock(create=True):
    """Get or create the singleton chat dock widget."""
    global _dock_widget

    if _dock_widget is not None:
        return _dock_widget

    if not create:
        return None

    try:
        import FreeCADGui as Gui
        mw = Gui.getMainWindow()
    except ImportError:
        mw = None

    _dock_widget = ChatDockWidget(mw)

    if mw:
        cfg = get_config()
        area = _str_to_area(cfg.chat_dock_area)
        mw.addDockWidget(area, _dock_widget)
        _apply_saved_dock_state(mw, _dock_widget)
        # Enable state persistence now that restore has finished. Prevents
        # the addDockWidget-triggered signal avalanche from overwriting the
        # previous session's saved state before we've had a chance to read it.
        _dock_widget._saves_enabled = True

    return _dock_widget
