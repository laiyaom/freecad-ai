"""Codex App Server transport for the chat dock."""

from contextlib import contextmanager
import json
import os
import queue
import shutil
import subprocess
import tempfile
import threading
import time


class CodexInterrupted(Exception):
    """The user stopped the running turn."""


class CodexRequestError(RuntimeError):
    """A request rejected by the native app server."""


def _codex_executable():
    # Match the Codex Desktop catalog when ChatGPT ships its own CLI on macOS.
    bundle_cli = "ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
    for applications in ("/Applications", os.path.expanduser("~/Applications")):
        path = os.path.join(applications, bundle_cli)
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    # FreeCAD launched from Finder does not inherit the interactive shell PATH.
    path = shutil.which("codex")
    if path:
        return path
    for path in ("/opt/homebrew/bin/codex", "/usr/local/bin/codex",
                 os.path.expanduser("~/.local/bin/codex")):
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    raise RuntimeError("Codex CLI was not found. Install Codex and run 'codex login'.")


def conversation_input(messages):
    """Render saved history or new messages for the native Codex thread."""
    items = []
    for message in messages:
        role = message["role"]
        content = message.get("content") or ""
        items.append({"type": "text", "text": f"[{role}]"})
        if isinstance(content, str):
            if content:
                items.append({"type": "text", "text": content})
        else:
            for block in content:
                if block["type"] == "text":
                    items.append({"type": "text", "text": block["text"]})
                elif block["type"] == "image_url":
                    items.append({"type": "image", "url": block["image_url"]["url"]})
        if message.get("tool_calls"):
            items.append({"type": "text", "text": json.dumps(message["tool_calls"], ensure_ascii=False)})
    return items


class CodexAppServer:
    """One isolated, cancellable stdio session per FreeCAD chat turn."""

    def __init__(self, interrupted, *, api_key=None):
        self.interrupted = interrupted
        self._api_key = api_key
        self._api_home = None
        self._incoming = queue.Queue()
        self._next_id = 0
        self._process = None
        self._workspace = None
        self.turn_dispatched = False

    def __enter__(self):
        executable = _codex_executable()
        self._workspace = tempfile.TemporaryDirectory(prefix="freecad-codex-")
        try:
            args = [executable, "app-server", "-c", "mcp_servers={}",
                    "-c", "features.shell_tool=false", "-c", "features.plugins=false",
                    "-c", 'web_search="disabled"']
            env = os.environ.copy()
            api_key = None
            if self._api_key is not None:
                from ..utils.secret_source import resolve_secret
                api_key = resolve_secret(self._api_key)
                if not api_key:
                    raise RuntimeError("Configure a Codex API key in Settings → API Providers.")
                # Never overwrite the user's subscription login or shared keyring.
                self._api_home = tempfile.TemporaryDirectory(prefix="freecad-codex-api-")
                env["CODEX_HOME"] = self._api_home.name
                for name in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "CODEX_API_KEY",
                             "CODEX_ACCESS_TOKEN"):
                    env.pop(name, None)
                args += ["-c", 'cli_auth_credentials_store="file"']
            self._process = subprocess.Popen(
                args, env=env, cwd=self._workspace.name, stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, encoding="utf-8", bufsize=1,
            )
            threading.Thread(target=self._read_stdout, daemon=True).start()
            self._request("initialize", {
                "clientInfo": {"name": "freecad_ai", "version": "0.1.0"},
                "capabilities": {"experimentalApi": True},
            })
            self._send({"method": "initialized"})
            if api_key is not None:
                try:
                    self._request("account/login/start", {"type": "apiKey", "apiKey": api_key})
                except RuntimeError:
                    raise RuntimeError("Codex API key login failed.") from None
            account = self._request("account/read", {"refreshToken": False}).get("account")
            expected = "apiKey" if api_key is not None else "chatgpt"
            if not account or account.get("type") != expected:
                if api_key is not None:
                    raise RuntimeError("Codex API key authentication failed.")
                raise RuntimeError("Codex is not signed in with ChatGPT. Run 'codex login' and choose ChatGPT sign-in.")
            self.account = account
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def __exit__(self, *_):
        if self._process is not None:
            if self._process.poll() is None:
                # Closing stdin gives the server a chance to flush its
                # persistent thread rollout before the process goes away.
                self._process.stdin.close()
                try:
                    self._process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    self._process.terminate()
                    try:
                        self._process.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        self._process.kill()
                        self._process.wait()
            self._process.stdin.close()
            self._process.stdout.close()
        if self._workspace is not None:
            self._workspace.cleanup()
        if self._api_home is not None:
            self._api_home.cleanup()

    def _read_stdout(self):
        try:
            for line in self._process.stdout:
                self._incoming.put(json.loads(line))
        except (ValueError, OSError):
            pass
        finally:
            self._incoming.put(None)

    def _send(self, message):
        self._process.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
        self._process.stdin.flush()

    def _receive(self, deadline):
        while True:
            if self.interrupted():
                raise CodexInterrupted()
            if time.monotonic() >= deadline:
                raise RuntimeError("Codex App Server timed out.")
            try:
                message = self._incoming.get(timeout=0.2)
            except queue.Empty:
                continue
            if message is None:
                raise RuntimeError("Codex App Server exited unexpectedly.")
            return message

    def _request(self, method, params):
        self._next_id += 1
        request_id = self._next_id
        self._send({"id": request_id, "method": method, "params": params})
        deadline = time.monotonic() + 60
        while True:
            message = self._receive(deadline)
            if "method" in message and "id" in message:
                self._reject(message)
            elif message.get("id") == request_id:
                if "error" in message:
                    raise CodexRequestError(f"Codex {method}: {message['error'].get('message', 'Request failed')}")
                return message["result"]

    def _reject(self, message):
        self._send({"id": message["id"], "error": {
            "code": -32601, "message": "This operation is unavailable in the FreeCAD chat panel."}})

    def list_models(self):
        models = []
        cursor = None
        while True:
            page = self._request("model/list", {
                "modelProvider": "openai", "includeHidden": False, "cursor": cursor,
            })
            models.extend(model for model in page["data"] if not model.get("hidden"))
            cursor = page.get("nextCursor")
            if not cursor:
                return models

    def configured_model(self):
        return self._request("config/read", {"includeLayers": False})["config"].get("model") or ""

    def turn(self, instructions, messages, tools, on_text, on_tool, *, model="", effort="",
             thread_id="", new_messages=None, on_compacted=None, on_restarted=None):
        """Run one turn and return the native thread ID after it completes.

        Subscription threads retain the native history, including compacted
        context. API-key sessions use an isolated, temporary Codex home.
        """
        dynamic_tools = [{"type": "function", "name": tool["name"],
                          "description": tool["description"], "inputSchema": tool["inputSchema"]}
                         for tool in tools]
        allowed = {tool["name"] for tool in dynamic_tools}
        if "create_document" in allowed:
            instructions += (
                "\nIf no FreeCAD document is open and the user asks to create a model, "
                "call create_document before inspecting or modifying the document. "
                "If a tool reports no active document, recover by creating a document "
                "for new geometry or opening the requested file. "
                "General questions do not require creating a document."
            )
        options = {
            "cwd": self._workspace.name,
            "modelProvider": "openai",
            "model": model or None,
            "approvalPolicy": "never",
            "sandbox": "read-only",
            "baseInstructions": instructions + "\nUse only the FreeCAD tools supplied by this client. "
                "The conversation input includes historical messages marked by role. "
                "Respond to the latest user message; do not repeat past operations.",
        }
        persistent = self._api_key is None
        thread_start = None
        if persistent and thread_id and new_messages is not None:
            try:
                thread_start = self._request("thread/resume", {
                    **options, "threadId": thread_id, "excludeTurns": True,
                })
                if thread_start["thread"]["id"] != thread_id:
                    raise RuntimeError("Codex resumed a different thread than requested.")
                messages = new_messages
            except CodexRequestError as exc:
                # Only a missing rollout permits a new thread. Transport
                # errors must not silently replace a valid native history.
                if "no rollout found" not in str(exc).lower():
                    raise
                if on_restarted is not None:
                    on_restarted()
        if thread_start is None:
            thread_start = self._request("thread/start", {
                **options, "ephemeral": not persistent,
                "allowProviderModelFallback": False, "environments": [],
                "dynamicTools": dynamic_tools,
            })
        if model and thread_start["model"] != model:
            raise RuntimeError(f"Codex selected {thread_start['model']} instead of {model}.")
        thread = thread_start["thread"]["id"]
        self._next_id += 1
        start_id = self._next_id
        params = {"threadId": thread, "input": conversation_input(messages)}
        if effort:
            params["effort"] = effort
        self.turn_dispatched = True
        self._send({"id": start_id, "method": "turn/start", "params": params})
        compacted = False
        while True:
            # The deadline is an inactivity timeout, not a limit on multi-tool turns.
            message = self._receive(time.monotonic() + 300)
            method = message.get("method")
            params = message.get("params", {})
            if method == "item/tool/call" and "id" in message:
                name, arguments = params.get("tool"), params.get("arguments")
                if (params.get("threadId") == thread and name in allowed
                        and isinstance(arguments, dict)):
                    success, output = on_tool(name, arguments, params["callId"])
                else:
                    success, output = False, "Invalid or unavailable FreeCAD tool."
                self._send({"id": message["id"], "result": {
                    "success": success, "contentItems": [{"type": "inputText", "text": str(output)}],
                }})
            elif method and "id" in message:
                self._reject(message)
            elif method == "thread/tokenUsage/updated" and params.get("threadId") == thread:
                self.token_usage = params.get("tokenUsage") or {}
            elif method == "item/agentMessage/delta" and params.get("threadId") == thread:
                on_text(params["delta"])
            elif (params.get("threadId") == thread and
                  (method == "thread/compacted" or
                   (method == "item/completed" and
                    params.get("item", {}).get("type") == "contextCompaction"))):
                if not compacted and on_compacted is not None:
                    on_compacted()
                compacted = True
            elif method == "turn/completed" and params.get("threadId") == thread:
                turn = params["turn"]
                if turn["status"] == "interrupted":
                    raise CodexInterrupted()
                if turn["status"] != "completed":
                    raise RuntimeError((turn.get("error") or {}).get("message", "Codex turn failed."))
                self.completed_thread = thread
                return thread if persistent else ""
            elif message.get("id") == start_id and "error" in message:
                raise RuntimeError(message["error"].get("message", "Codex could not start the turn."))


class SubscriptionConnection:
    """Keep one idle ChatGPT server per dock. Never share an in-flight RPC."""
    def __init__(self):
        self._lock = threading.Lock()
        self._idle = None
        self._closed = False

    def close(self):
        with self._lock:
            self._closed = True
            server, self._idle = self._idle, None
        if server:
            threading.Thread(target=server.__exit__, args=(None,) * 3, daemon=True).start()

    @contextmanager
    def acquire(self, interrupted):
        with self._lock:
            if self._closed:
                raise CodexInterrupted()
            server, self._idle = self._idle, None
        if server and server._process.poll() is not None:
            server.__exit__(None, None, None)
            server = None
        fresh = server is None
        if fresh:
            server = CodexAppServer(interrupted).__enter__()
        try:
            server.interrupted = interrupted
            server.completed_thread = ""
            server.turn_dispatched = False
            server.token_usage = {}
            if not fresh:
                account = server._request("account/read", {"refreshToken": False}).get("account")
                if not account or account.get("type") != "chatgpt" or account != server.account:
                    raise RuntimeError("ChatGPT account changed. Check your login and retry.")
            if interrupted():
                raise CodexInterrupted()
            yield server
            # Release the loaded thread so resume applies the next turn's
            # model and instructions. Cleanup must never replay a finished turn.
            if server.completed_thread:
                try:
                    server._request("thread/unsubscribe", {"threadId": server.completed_thread})
                except (OSError, RuntimeError, CodexInterrupted):
                    return
            server.interrupted = lambda: False
            with self._lock:
                if not self._closed and self._idle is None:
                    self._idle, server = server, None
        finally:
            if server is not None:
                server.__exit__(None, None, None)
