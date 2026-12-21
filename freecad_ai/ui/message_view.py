"""Message rendering helpers for the chat widget.

Converts chat messages (with markdown-ish formatting and code blocks)
into HTML suitable for display in a QTextBrowser.
"""

import base64
import html
import re

from ..i18n import translate

# Match ```python ... ``` code blocks
CODE_BLOCK_RE = re.compile(r"```(\w*)\n(.*?)```", re.DOTALL)

# Match a trailing fence that was opened but never closed (truncated response)
UNCLOSED_BLOCK_RE = re.compile(r"```(\w*)[ \t]*\n((?:(?!```).)*)\Z", re.DOTALL)

# Match <think>...</think> blocks
THINK_BLOCK_RE = re.compile(r"<think>(.*?)</think>", re.DOTALL)

# Match inline `code`
INLINE_CODE_RE = re.compile(r"`([^`]+)`")

# Match **bold**
BOLD_RE = re.compile(r"\*\*(.+?)\*\*")

# Match *italic*
ITALIC_RE = re.compile(r"\*(.+?)\*")

_CACHED_THEME_NAME = None
_CACHED_THEME_COLORS = None

_LIGHT_THEME_COLORS = {
    "chat_bg": "#ffffff",
    "panel_bg": "#f4f5f7",
    "chat_text": "#202b3a",
    "chat_border": "#d6dbe1",
    "user_bg": "#edf4ff",
    "user_label": "#1565c0",
    "assistant_bg": "#ffffff",
    "assistant_label": "#465568",
    "system_bg": "#fff5e8",
    "system_label": "#e65100",
    "code_bg": "#f5f7fa",
    "code_border": "#d6dde8",
    "code_lang_bg": "#e9eef5",
    "code_lang": "#475569",
    "code_text": "#384454",
    "result_bg": "#fafafa",
    "stdout_bg": "#f0f0f0",
    "stdout_text": "#333333",
    "stderr_bg": "#fce4ec",
    "stderr_text": "#b71c1c",
    "tool_success_bg": "#e8f5e9",
    "tool_success_border": "#4caf50",
    "tool_success_text": "#2e7d32",
    "tool_error_bg": "#fce4ec",
    "tool_error_border": "#ef5350",
    "tool_error_text": "#c62828",
    "tool_output_bg": "#f3f5f7",
    "thinking_bg": "#f0f0f0",
    "thinking_border": "#cccccc",
    "thinking_text": "#667085",
    "thinking_label": "#64748b",
    "inline_code_bg": "#eaf0f7",
    "inline_code_text": "#214e79",
}

_DARK_THEME_COLORS = {
    "chat_bg": "#252525",
    "panel_bg": "#292b2e",
    "chat_text": "#ffffff",
    "chat_border": "#020202",
    "user_bg": "#163142",
    "user_label": "#8cc8ff",
    "assistant_bg": "#252525",
    "assistant_label": "#c0ccd9",
    "system_bg": "#3d2f1f",
    "system_label": "#ffcb88",
    "code_bg": "#141414",
    "code_border": "#2a2a2a",
    "code_lang_bg": "#525252",
    "code_lang": "#ffffff",
    "code_text": "#aaaaaa",
    "result_bg": "#242424",
    "stdout_bg": "#1f1f1f",
    "stdout_text": "#dddddd",
    "stderr_bg": "#3a2028",
    "stderr_text": "#ff9aa2",
    "tool_success_bg": "#1f3323",
    "tool_success_border": "#4caf50",
    "tool_success_text": "#9de7a7",
    "tool_error_bg": "#3a2028",
    "tool_error_border": "#ef5350",
    "tool_error_text": "#ff9aa2",
    "tool_output_bg": "#303338",
    "thinking_bg": "#242424",
    "thinking_border": "#555555",
    "thinking_text": "#b0b0b0",
    "thinking_label": "#c0c0c0",
    "inline_code_bg": "#3a3a3a",
    "inline_code_text": "#f2f2f2",
}


def _read_freecad_mode_name() -> str:
    """Read FreeCAD's current UI mode/theme name from preferences.

    Typical values (from PreferencePacks) are:
      - "FreeCAD Dark"
      - "FreeCAD Light"
      - "FreeCAD Classic"

    A user can also run a dark/light UI by setting only the `StyleSheet`
    preference (e.g. "OpenDark.qss") without selecting a PreferencePack,
    leaving `Theme` empty. We consult `StyleSheet` as a secondary signal
    so those sessions don't fall through to the unreliable QPalette probe
    and render unreadable light-on-dark text (issue #16).

    Returns:
        The theme name string, or a sensible fallback like "Custom/Unknown".
    """
    try:
        import FreeCAD as App

        hgrp = App.ParamGet("User parameter:BaseApp/Preferences/MainWindow")
        theme = hgrp.GetString("Theme", "").strip()

        if theme:
            return theme

        stylesheet = hgrp.GetString("StyleSheet", "").strip()
        if stylesheet:
            return stylesheet

        return "Custom/Unknown"
    except Exception:
        return "Custom/Unknown"


def get_freecad_mode_name(force_refresh: bool = False) -> str:
    """Return cached FreeCAD mode name.
    Args:
        force_refresh: Re-read FreeCAD preferences instead of using cached value.
    """
    global _CACHED_THEME_NAME

    if force_refresh or _CACHED_THEME_NAME is None:
        _CACHED_THEME_NAME = _read_freecad_mode_name()
    return _CACHED_THEME_NAME


_LIGHT_THEME_HINTS = ("light", "classic", "default")
_DARK_THEME_HINTS = ("dark",)


def _is_dark_mode(theme_name: str) -> bool:
    """Return True when FreeCAD is using a dark color scheme.

    The user's `Theme` preference (from preference packs like
    "FreeCAD Light", "FreeCAD Dark", "OpenLight", "OpenDark") is the
    most reliable signal: it reflects the choice the user made, and
    won't be misled by Qt palette quirks.

    Why we don't lead with the palette: FreeCAD 1.1+ applies themes
    via QSS stylesheets, which override visual appearance but do NOT
    update QPalette on Linux when the system Qt theme is dark. A
    "FreeCAD Light" workbench on a KDE-dark host renders light but
    `widget.palette().color(Base)` still reports dark — the previous
    palette-first logic flipped to dark mode incorrectly.

    Palette probing remains as a fallback for the unnamed/custom case.
    Note: switching themes mid-session requires restarting FreeCAD.
    """
    name = (theme_name or "").strip().lower()
    if any(hint in name for hint in _DARK_THEME_HINTS):
        return True
    if any(hint in name for hint in _LIGHT_THEME_HINTS):
        return False
    # No name match — fall back to palette introspection.
    try:
        import FreeCADGui as Gui
        from .compat import QtWidgets, QtGui
        mw = Gui.getMainWindow()
        if mw:
            trees = mw.findChildren(QtWidgets.QTreeView)
            if trees:
                bg = trees[0].palette().color(QtGui.QPalette.Base)
                return bg.lightness() < 128
    except Exception:
        pass
    return False


def _colors_for_theme(theme_name: str) -> dict:
    """Return color palette matching a theme name."""
    if _is_dark_mode(theme_name):
        return _DARK_THEME_COLORS
    # Unknown/custom theme names intentionally fall back to light for readability.
    return _LIGHT_THEME_COLORS


def refresh_theme_cache() -> str:
    """Force refresh theme name and colors, then return the current theme name."""
    global _CACHED_THEME_NAME
    global _CACHED_THEME_COLORS

    _CACHED_THEME_NAME = _read_freecad_mode_name()
    _CACHED_THEME_COLORS = _colors_for_theme(_CACHED_THEME_NAME)
    return _CACHED_THEME_NAME


def _get_theme_colors(force_refresh: bool = False) -> dict:
    """Return cached colors selected by FreeCAD mode."""
    global _CACHED_THEME_COLORS

    if force_refresh:
        refresh_theme_cache()
    elif _CACHED_THEME_COLORS is None:
        _CACHED_THEME_COLORS = _colors_for_theme(get_freecad_mode_name())

    return _CACHED_THEME_COLORS


def get_chat_display_stylesheet() -> str:
    """Return QTextBrowser stylesheet based on current FreeCAD mode."""
    colors = _get_theme_colors()
    return (
        "QTextBrowser { "
        f"border: 1px solid {colors['chat_border']}; "
        f"background-color: {colors['chat_bg']}; "
        f"color: {colors['chat_text']}; "
        "font-weight: normal; border-radius: 5px; "
        "}"
    )


def render_message(role: str, content) -> str:
    """Render a single chat message as an HTML block.

    Args:
        role: "user", "assistant", or "system"
        content: The message text (str) or list of content blocks

    Returns:
        HTML string for insertion into QTextBrowser
    """
    colors = _get_theme_colors()

    if role == "user":
        label = translate("MessageView", "You")
        bg_color = colors["user_bg"]
        label_color = colors["user_label"]
    elif role == "assistant":
        label = translate("MessageView", "AI")
        bg_color = colors["assistant_bg"]
        label_color = colors["assistant_label"]
    else:
        label = translate("MessageView", "System")
        bg_color = colors["system_bg"]
        label_color = colors["system_label"]

    if isinstance(content, list):
        formatted_content = _format_content_blocks(content)
    else:
        formatted_content = _format_content(content)

    return (
        render_message_header(label, label_color)
        + f'<div style="background-color: {bg_color};">{formatted_content}</div>'
    )


def render_message_header(label: str, color: str) -> str:
    """Render the role label with consistent spacing in streamed and saved messages."""
    return (
        f'<p style="margin: 12px 0 5px; font-weight: bold; '
        f'font-size: 11pt; color: {color};">{html.escape(label)}</p>'
    )


def render_code_block(code: str, language: str = "python") -> str:
    """Render wrapping code without changing its whitespace."""
    colors = _get_theme_colors()
    return (
        f'<p style="margin: 8px 0 0; font-size: 10pt; color: {colors["code_lang"]}; '
        f'background-color: {colors["code_lang_bg"]};">{html.escape(language)}</p>'
        f'<p style="margin: 0 0 9px; background-color: {colors["code_bg"]}; '
        f'color: {colors["code_text"]}; font-family: monospace; font-weight: normal; font-size: 11pt; line-height: 130%; '
        f'white-space: pre-wrap;">{html.escape(code.rstrip())}</p>'
    )


def render_plan_buttons(code: str, allow_execute: bool = True) -> str:
    """Render the Plan-mode Execute/Copy buttons for a code block.

    ``allow_execute=False`` withholds Execute for a truncated block: a script cut
    off mid-expression would raise a SyntaxError or leave half-built geometry, so
    the user gets Copy only (issue #50).
    """
    encoded = base64.b64encode(code.encode()).decode()
    buttons = []
    if allow_execute:
        buttons.append(
            f'<a href="execute:{encoded}" style="text-decoration: none; '
            f'background-color: #2e7d32; color: white; padding: 3px 12px; '
            f'font-size: 11pt; font-weight: bold;">&nbsp;'
            f'{translate("ChatDockWidget", "Execute")}&nbsp;</a>'
        )
    buttons.append(
        f'<a href="copy:{encoded}" style="text-decoration: none; '
        f'background-color: #666; color: white; padding: 3px 12px; '
        f'font-size: 11pt; font-weight: bold;">&nbsp;'
        f'{translate("ChatDockWidget", "Copy")}&nbsp;</a>'
    )
    return '<p style="margin: 5px 0 8px;">{}</p>'.format(" &nbsp; ".join(buttons))


def render_truncation_warning(max_tokens: int) -> str:
    """Warn that the response was cut off at the output-token limit.

    Without this the truncation is silent: the plan simply stops mid-line and the
    user has no way to tell why it looks unfinished (issue #50).
    """
    colors = _get_theme_colors()
    msg = translate(
        "MessageView",
        "Response was cut off at the output limit ({max_tokens} tokens). "
        "Raise Max Output Tokens in Settings → Behavior, "
        "or this profile's max_tokens row, "
        "or ask the model to continue."
    ).replace("{max_tokens}", str(max_tokens))
    return (
        f'<div style="margin: 6px 0; padding: 6px 10px; '
        f'border-left: 3px solid {colors["tool_error_border"]}; '
        f'background-color: {colors["system_bg"]}; border-radius: 0 4px 4px 0; '
        f'color: {colors["stdout_text"]}; font-size: 10pt;">'
        f'&#9888; {html.escape(msg)}</div>'
    )


def render_execution_result(success: bool, stdout: str, stderr: str) -> str:
    """Render code execution results."""
    colors = _get_theme_colors()

    if success:
        icon = "&#10003;"  # checkmark
        color = colors["tool_success_text"]
        status = translate("MessageView", "Code executed successfully")
    else:
        icon = "&#10007;"  # X
        color = colors["tool_error_text"]
        status = translate("MessageView", "Execution failed")

    parts = [
        f'<div style="margin: 6px 0; padding: 8px 12px; '
        f'border-left: 3px solid {color}; background-color: {colors["result_bg"]}; '
        f'border-radius: 0 4px 4px 0;">'
        f'<span style="color: {color}; font-weight: bold;">'
        f'{icon} {status}</span>'
    ]

    if stdout.strip():
        escaped_out = html.escape(stdout.strip())
        parts.append(
            f'<p style="margin: 4px 0 6px; white-space: pre-wrap; '
            f'background-color: {colors["stdout_bg"]}; font-size: 10pt; '
            f'font-family: monospace; font-weight: normal; color: {colors["stdout_text"]};">{escaped_out}</p>'
        )

    if stderr.strip():
        escaped_err = html.escape(stderr.strip())
        parts.append(
            f'<p style="margin: 4px 0 6px; white-space: pre-wrap; '
            f'background-color: {colors["stderr_bg"]}; font-size: 10pt; '
            f'font-family: monospace; font-weight: normal; color: {colors["stderr_text"]};">{escaped_err}</p>'
        )

    parts.append('</div>')
    return "".join(parts)


def render_tool_call(tool_name: str, call_id: str, started: bool = True,
                     success: bool = True, output: str = "") -> str:
    """Render a tool call indicator in the chat.

    Args:
        tool_name: Name of the tool being called
        call_id: Unique ID of the tool call
        started: True for "calling..." state, False for completed
        success: Whether the tool call succeeded (only used when started=False)
        output: Tool result output (only used when started=False)
    """
    colors = _get_theme_colors()

    if started:
        calling_text = translate("MessageView", "Calling {}...").format(
            '<b>{}</b>'.format(html.escape(tool_name)))
        return (
            f'<div style="margin: 4px 0; padding: 6px 10px; '
            f'background-color: {colors["tool_success_bg"]}; '
            f'border-left: 3px solid {colors["tool_success_border"]}; '
            f'border-radius: 0 4px 4px 0; font-size: 10pt;">'
            f'<span style="color: {colors["tool_success_text"]};">&#9881; {{}}</span>'
            '</div>'.format(calling_text)
        )
    else:
        if success:
            icon = "&#10003;"
            color = colors["tool_success_text"]
            bg = colors["tool_success_bg"]
            border_color = colors["tool_success_border"]
        else:
            icon = "&#10007;"
            color = colors["tool_error_text"]
            bg = colors["tool_error_bg"]
            border_color = colors["tool_error_border"]

        parts = [
            f'<div style="margin: 4px 0; padding: 6px 10px; '
            f'background-color: {bg}; border-left: 3px solid {border_color}; '
            f'border-radius: 0 4px 4px 0; font-size: 10pt;">'
            f'<span style="color: {color};">{icon} <b>{html.escape(tool_name)}</b></span>'
        ]

        if output:
            preview = output.strip()
            if len(preview) > 500:
                preview = preview[:500] + "…"
            escaped_output = html.escape(preview)
            parts.append(
                f'<p style="margin: 4px 0 6px; white-space: pre-wrap; '
                f'background-color: {colors["tool_output_bg"]}; font-size: 9pt; '
                f'font-family: monospace; font-weight: normal; color: {colors["stdout_text"]};">{escaped_output}</p>'
            )

        parts.append('</div>')
        return "".join(parts)


def render_tool_summary(timeline: list[dict]) -> str:
    """Render a compact summary of tool calls after the agentic loop.

    Args:
        timeline: List of dicts with keys: name, success, elapsed, turn.

    Returns HTML for a summary panel showing tool flow, counts, and timing.
    """
    if not timeline:
        return ""

    colors = _get_theme_colors()
    total = len(timeline)
    succeeded = sum(1 for t in timeline if t["success"])
    failed = total - succeeded
    total_time = sum(t["elapsed"] for t in timeline)

    # Build flow diagram: tool1 → tool2 → tool3
    flow_parts = []
    for t in timeline:
        name = html.escape(t["name"])
        if t["success"]:
            flow_parts.append(
                f'<span style="color: {colors["tool_success_text"]};">{name}</span>')
        else:
            flow_parts.append(
                f'<span style="color: {colors["tool_error_text"]};">{name}</span>')
    flow_html = ' <span style="color: {col};">&rarr;</span> '.format(
        col=colors["thinking_text"]).join(flow_parts)

    # Stats line
    if failed:
        stats = translate("MessageView",
                          "{total} tools ({succeeded} ok, {failed} failed) in {time:.1f}s"
                          ).format(total=total, succeeded=succeeded,
                                   failed=failed, time=total_time)
    else:
        stats = translate("MessageView",
                          "{total} tools in {time:.1f}s"
                          ).format(total=total, time=total_time)

    # Per-tool timing (compact)
    timing_parts = []
    for t in timeline:
        name = html.escape(t["name"])
        ms = t["elapsed"] * 1000
        if ms >= 1000:
            time_str = f"{t['elapsed']:.1f}s"
        else:
            time_str = f"{ms:.0f}ms"
        icon = "&#10003;" if t["success"] else "&#10007;"
        col = colors["tool_success_text"] if t["success"] else colors["tool_error_text"]
        timing_parts.append(
            f'<span style="color: {col};">{icon}</span> {name} '
            f'<span style="color: {colors["thinking_text"]};">{time_str}</span>')
    timing_html = " &middot; ".join(timing_parts)

    return (
        f'<div style="margin: 8px 0 4px 0; padding: 8px 10px; '
        f'background-color: {colors["code_bg"]}; '
        f'border: 1px solid {colors["code_border"]}; '
        f'border-radius: 4px; font-size: 9pt;">'
        f'<div style="margin-bottom: 4px; color: {colors["thinking_label"]};">'
        f'&#9881; {stats}</div>'
        f'<div style="margin-bottom: 4px; line-height: 1.6;">{flow_html}</div>'
        f'<div style="color: {colors["code_text"]}; line-height: 1.6;">{timing_html}</div>'
        f'</div>'
    )


def _render_thinking_block(thinking_text: str) -> str:
    """Render a <think> block as a dimmed, collapsible-style block."""
    colors = _get_theme_colors()

    preview = thinking_text.strip()
    if len(preview) > 2000:
        preview = preview[:2000] + "…"
    escaped = html.escape(preview)
    return (
        f'<div style="margin: 4px 0; padding: 4px 8px; '
        f'background-color: {colors["thinking_bg"]}; '
        f'border-left: 2px solid {colors["thinking_border"]}; '
        f'font-size: 9pt; color: {colors["thinking_text"]}; font-style: italic; white-space: pre-wrap;">'
        f'<span style="color: {colors["thinking_label"]};">{{label}}</span><br>'
        '{text}</div>'.format(
            label=translate("MessageView", "Thinking"),
            text=escaped)
    )


def _format_content_blocks(blocks: list) -> str:
    """Convert a list of content blocks (text + images) to HTML."""
    parts = []
    for i, block in enumerate(blocks):
        if block.get("type") == "text":
            parts.append(_format_content(block["text"]))
        elif block.get("type") == "image":
            data_uri = f"data:{block['media_type']};base64,{block['data']}"
            parts.append(
                f'<a href="image:{i}">'
                f'<img src="{data_uri}" '
                f'{_image_size_attributes(block["data"])} '
                f'title="Click to enlarge" />'
                f'</a>'
            )
    return "".join(parts)


def _image_size_attributes(data: str) -> str:
    """Supply actual image dimensions because Qt rich text ignores CSS max-width."""
    try:
        from .compat import QtGui

        image = QtGui.QImage.fromData(base64.b64decode(data))
        if not image.isNull():
            scale = min(1.0, 150 / max(image.width(), image.height()))
            width = max(1, round(image.width() * scale))
            height = max(1, round(image.height() * scale))
            return f'width="{width}" height="{height}"'
    except (ImportError, ValueError):
        pass
    return 'width="150"'


def _format_content(text: str) -> str:
    """Convert markdown-ish text to HTML, handling code blocks and think blocks."""
    # First strip <think> blocks
    parts = []
    last_end = 0

    # Combine code blocks and think blocks into a single pass
    # by finding all special blocks and processing in order
    code_matches = list(CODE_BLOCK_RE.finditer(text))
    think_matches = list(THINK_BLOCK_RE.finditer(text))

    # Merge and sort all matches by start position
    all_matches = [(m, "code") for m in code_matches] + [(m, "think") for m in think_matches]
    all_matches.sort(key=lambda x: x[0].start())

    for match, match_type in all_matches:
        if match.start() < last_end:
            continue  # Skip overlapping matches

        # Process text before this block
        before = text[last_end:match.start()]
        if before:
            parts.append(_format_prose(before))

        if match_type == "code":
            language = match.group(1) or "python"
            code = match.group(2)
            parts.append(render_code_block(code, language))
        elif match_type == "think":
            parts.append(_render_thinking_block(match.group(1)))

        last_end = match.end()

    # Process remaining text after last block. A trailing fence that was never
    # closed means the response was cut off mid-block (issue #50) — still render
    # it as code rather than dumping a wall of unformatted source on the user.
    remaining = text[last_end:]
    if remaining:
        truncated = UNCLOSED_BLOCK_RE.search(remaining)
        if truncated:
            before = remaining[:truncated.start()]
            if before:
                parts.append(_format_prose(before))
            parts.append(render_code_block(truncated.group(2), truncated.group(1) or "python"))
        else:
            parts.append(_format_prose(remaining))

    return "".join(parts)


def _table_cells(line):
    # Ignore escaped pipes and pipes inside inline code.
    cells = re.split(r"(?<!\\)\|(?=(?:[^`]*`[^`]*`)*[^`]*$)", line.strip())
    if cells and not cells[0]:
        cells.pop(0)
    if cells and not cells[-1]:
        cells.pop()
    return [c.strip().replace(r"\|", "|") for c in cells]


def _format_table_row(headers, values):
    """Use wrapping labeled rows instead of fixed columns in a narrow dock."""
    def inline(value):
        return _format_inline(html.escape(value))

    title = inline(headers[0]) + ": " + inline(values[0])
    fields = [f"{inline(key)}: {inline(value)}"
              for key, value in zip(headers[1:], values[1:]) if value]
    return (f'<p style="margin: 5px 0 7px; line-height: 140%;">'
            f'<b>{title}</b><br>{" &nbsp;·&nbsp; ".join(fields)}</p>')


def _format_prose(text: str) -> str:
    """Lay out paragraphs, headings, lists and quotes using Qt rich text blocks."""
    colors = _get_theme_colors()
    parts = []
    paragraph = []

    def flush():
        if paragraph:
            content = "<br>".join(_format_inline(html.escape(line)) for line in paragraph)
            parts.append(f'<p style="margin: 0 0 8px; line-height: 140%;">{content}</p>')
            paragraph.clear()

    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        if "|" in line and i < len(lines) and "|" in lines[i] and "---" in lines[i]:
            headers = _table_cells(line)
            rule = _table_cells(lines[i])
            if (len(headers) == len(rule) >= 2
                    and all(re.fullmatch(r":?-{3,}:?", cell) for cell in rule)):
                flush()
                i += 1
                while i < len(lines) and "|" in lines[i]:
                    cells = _table_cells(lines[i])
                    if len(cells) != len(headers):
                        break
                    parts.append(_format_table_row(headers, cells))
                    i += 1
                continue
        if not line.strip():
            flush()
            continue
        heading = re.match(r"^ {0,3}(#{1,6}) +(.+)$", line)
        item = re.match(r"^( *)([-*+]|\d+[.)]) +(.+)$", line)
        quote = re.match(r"^ {0,3}> ?(.*)$", line)
        if heading:
            flush()
            content = _format_inline(html.escape(heading.group(2)))
            size = 15 if len(heading.group(1)) <= 2 else 13
            parts.append(
                f'<p style="margin: 10px 0 6px; font-size: {size}pt; '
                f'font-weight: bold;">{content}</p>'
            )
        elif item:
            flush()
            marker = "•" if item.group(2) in ("-", "*", "+") else item.group(2)
            content = _format_inline(html.escape(item.group(3)))
            indent = min(len(item.group(1)), 8) * 4 + 17
            parts.append(
                f'<p style="margin: 2px 0 4px {indent}px; text-indent: -14px; '
                f'line-height: 140%;">{marker} {content}</p>'
            )
        elif quote:
            flush()
            content = _format_inline(html.escape(quote.group(1)))
            parts.append(
                f'<p style="margin: 3px 0 5px 12px; color: {colors["thinking_text"]}; '
                f'line-height: 140%;">{content}</p>'
            )
        else:
            paragraph.append(line)
    flush()
    return "".join(parts)


def _format_inline(text: str) -> str:
    """Apply inline formatting (bold, italic, inline code) to already-escaped HTML text."""
    colors = _get_theme_colors()

    # Keep multiplication, powers and literal asterisks intact in code.
    parts = INLINE_CODE_RE.split(text)
    for i, part in enumerate(parts):
        if i % 2:
            parts[i] = (
                f'<code style="background-color: {colors["inline_code_bg"]}; '
                f'color: {colors["inline_code_text"]}; font-family: monospace;">'
                f'{part}</code>'
            )
        else:
            part = BOLD_RE.sub(r"<b>\1</b>", part)
            parts[i] = ITALIC_RE.sub(r"<i>\1</i>", part)
    return "".join(parts)
