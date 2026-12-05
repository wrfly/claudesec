"""Path B: Model-agnostic Direct API Lightweight Secretary Engine (Phase 1).

Implements design.md §6.3:
- Thin `ModelProvider` abstraction with built-in zero-dependency REST adapters:
  - `GeminiProvider` (`GEMINI_API_KEY`, with Context Caching support)
  - `AnthropicProvider` (`ANTHROPIC_API_KEY`, with ephemeral prompt caching)
  - `OpenAICompatibleProvider` (`OPENAI_API_KEY` / DeepSeek / Ark / custom base_url)
- Hot-switchable model & provider (`switch_model`) without losing conversation state
- Minimal Secretary Control Toolset (`exec_claudesec`, `read_state_file`, `write_memory`,
  `ask_user`, `search_history`) strictly enforcing the Secretary iron rule
- 0ms UMB event-driven wakeup loop (subscribes directly to `UmbSqliteStore`, zero watch/paste)
- Atomic conversation & decision persistence/recovery under `<home>/direct-secretary/`
"""
from __future__ import annotations

from abc import ABC, abstractmethod
import contextlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import queue
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, Callable, Mapping, Optional, Sequence

from core.secretary_runtime import (
    DirectApiSecretaryRuntimeBase,
    register_secretary_runtime,
)
from core.umb_store import UmbSqliteStore

HttpClient = Callable[[str, str, Mapping[str, str], Optional[dict[str, Any]], float], dict[str, Any]]
UiListener = Callable[[str, dict[str, Any]], None]

ALLOWED_CLAUDESEC_SUBCOMMANDS = frozenset({
    "spawn", "send", "status", "log", "peek", "queue", "notice", "remind",
    "shelve", "wake", "close", "interrupt", "model", "cost", "budget",
    "show", "stale", "dnd", "discuss", "sessions", "leftovers",
})

DEFAULT_SYSTEM_PROMPT = (
    "You are the Agent Secretary (Path B Direct API Engine). "
    "You manage coding workers on behalf of the user, protect the user's attention, "
    "compress worker reports, route tasks, and present crisp structured decisions via `ask_user`. "
    "Never read or edit project source code directly; delegate coding work to workers via `exec_claudesec`."
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def default_http_json(
    method: str,
    url: str,
    headers: Mapping[str, str],
    body: Optional[dict[str, Any]] = None,
    timeout: float = 60.0,
) -> dict[str, Any]:
    """Minimal stdlib JSON HTTP client (injectable in tests)."""
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req_headers = {"Content-Type": "application/json", "Accept": "application/json"}
    req_headers.update({str(k): str(v) for k, v in headers.items()})
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        err_body = ""
        with contextlib.suppress(Exception):
            err_body = exc.read().decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"HTTP {exc.code} from {url}: {err_body}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Network error calling {url}: {exc.reason}") from exc


# ---------- ModelProvider Abstraction ----------


@dataclass
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)


@dataclass
class ModelResponse:
    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: dict[str, int] = field(default_factory=dict)
    model: str = ""
    provider: str = ""
    cached_tokens: int = 0
    raw: Optional[dict[str, Any]] = None


class ModelProvider(ABC):
    """Thin model-agnostic LLM completion & tool-calling provider."""

    provider_name: str = "generic"

    def __init__(
        self,
        *,
        model: str,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        timeout: float = 60.0,
        http_client: Optional[HttpClient] = None,
    ):
        self.model = model
        self.api_key = api_key
        self.base_url = (base_url or "").rstrip("/")
        self.timeout = float(timeout)
        self._http = http_client or default_http_json

    @abstractmethod
    def complete(
        self,
        messages: Sequence[dict[str, Any]],
        tools: Sequence[ToolSpec],
        system_prompt: str,
        *,
        max_tokens: int = 4096,
    ) -> ModelResponse:
        """Run one model turn and return text + optional tool calls."""


class GeminiProvider(ModelProvider):
    """Direct Gemini REST API provider with optional Context Caching."""

    provider_name = "gemini"
    DEFAULT_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"

    def __init__(
        self,
        *,
        model: str = "gemini-2.5-pro",
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        enable_context_cache: bool = True,
        cache_ttl_seconds: int = 1800,
        min_cache_chars: int = 4096,
        timeout: float = 60.0,
        http_client: Optional[HttpClient] = None,
    ):
        super().__init__(
            model=model,
            api_key=api_key or os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY"),
            base_url=base_url or self.DEFAULT_BASE_URL,
            timeout=timeout,
            http_client=http_client,
        )
        self.enable_context_cache = bool(enable_context_cache)
        self.cache_ttl_seconds = max(60, int(cache_ttl_seconds))
        self.min_cache_chars = max(0, int(min_cache_chars))
        self._cached_content_name: Optional[str] = None
        self._cached_content_expires: float = 0.0
        self._cached_key: Optional[str] = None

    def _model_path(self) -> str:
        return self.model if self.model.startswith("models/") else f"models/{self.model}"

    @staticmethod
    def _to_gemini_tools(tools: Sequence[ToolSpec]) -> list[dict[str, Any]]:
        if not tools:
            return []
        return [{
            "functionDeclarations": [
                {
                    "name": t.name,
                    "description": t.description,
                    "parameters": t.parameters,
                }
                for t in tools
            ]
        }]

    @staticmethod
    def _to_gemini_contents(messages: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
        contents: list[dict[str, Any]] = []
        for msg in messages:
            role = msg.get("role", "user")
            if role == "system":
                contents.append({"role": "user", "parts": [{"text": f"[system]\n{msg.get('content', '')}"}]})
            elif role == "user":
                contents.append({"role": "user", "parts": [{"text": str(msg.get("content", ""))}]})
            elif role == "assistant":
                parts: list[dict[str, Any]] = []
                if msg.get("content"):
                    parts.append({"text": str(msg["content"])})
                for tc in msg.get("tool_calls") or []:
                    parts.append({
                        "functionCall": {
                            "name": tc["name"],
                            "args": tc.get("arguments") or {},
                        }
                    })
                if parts:
                    contents.append({"role": "model", "parts": parts})
            elif role == "tool":
                name = str(msg.get("name") or "tool")
                raw_content = msg.get("content", "")
                if isinstance(raw_content, dict):
                    resp_obj = raw_content
                else:
                    resp_obj = {"result": str(raw_content)}
                part = {
                    "functionResponse": {
                        "name": name,
                        "response": resp_obj,
                    }
                }
                # Merge consecutive tool responses into a single role="user" content entry
                if (
                    contents
                    and contents[-1].get("role") == "user"
                    and contents[-1].get("parts")
                    and "functionResponse" in contents[-1]["parts"][0]
                ):
                    contents[-1]["parts"].append(part)
                else:
                    contents.append({"role": "user", "parts": [part]})
        return contents

    def _ensure_context_cache(self, system_prompt: str, tools: Sequence[ToolSpec]) -> Optional[str]:
        if not self.enable_context_cache or not self.api_key:
            return None
        if len(system_prompt) < self.min_cache_chars:
            return None
        cache_key = f"{self.model}:{hash(system_prompt)}:{len(tools)}"
        now_ts = time.time()
        if (
            self._cached_content_name
            and self._cached_key == cache_key
            and now_ts < self._cached_content_expires - 30
        ):
            return self._cached_content_name

        url = f"{self.base_url}/cachedContents?key={urllib.parse.quote(self.api_key)}"
        payload: dict[str, Any] = {
            "model": self._model_path(),
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "ttl": f"{self.cache_ttl_seconds}s",
        }
        g_tools = self._to_gemini_tools(tools)
        if g_tools:
            payload["tools"] = g_tools
        try:
            resp = self._http("POST", url, {}, payload, self.timeout)
            name = resp.get("name")
            if isinstance(name, str) and name:
                self._cached_content_name = name
                self._cached_content_expires = now_ts + self.cache_ttl_seconds
                self._cached_key = cache_key
                return name
        except Exception:
            # Graceful fallback to inline systemInstruction if caching is unavailable
            return None
        return None

    def complete(
        self,
        messages: Sequence[dict[str, Any]],
        tools: Sequence[ToolSpec],
        system_prompt: str,
        *,
        max_tokens: int = 4096,
    ) -> ModelResponse:
        if not self.api_key:
            raise RuntimeError("GeminiProvider requires GEMINI_API_KEY or explicit api_key")
        cached_name = self._ensure_context_cache(system_prompt, tools)
        url = f"{self.base_url}/{self._model_path()}:generateContent?key={urllib.parse.quote(self.api_key)}"
        body: dict[str, Any] = {
            "contents": self._to_gemini_contents(messages),
            "generationConfig": {"maxOutputTokens": int(max_tokens)},
        }
        if cached_name:
            body["cachedContent"] = cached_name
        else:
            if system_prompt:
                body["systemInstruction"] = {"parts": [{"text": system_prompt}]}
            g_tools = self._to_gemini_tools(tools)
            if g_tools:
                body["tools"] = g_tools

        try:
            data = self._http("POST", url, {}, body, self.timeout)
        except RuntimeError as exc:
            # If cachedContent expired or was rejected (400/404), invalidate and retry inline
            if cached_name and ("HTTP 400" in str(exc) or "HTTP 404" in str(exc)):
                self._cached_content_name = None
                self._cached_content_expires = 0.0
                self._cached_key = None
                retry_body = dict(body)
                retry_body.pop("cachedContent", None)
                if system_prompt:
                    retry_body["systemInstruction"] = {"parts": [{"text": system_prompt}]}
                g_tools = self._to_gemini_tools(tools)
                if g_tools:
                    retry_body["tools"] = g_tools
                data = self._http("POST", url, {}, retry_body, self.timeout)
            else:
                raise
        candidates = data.get("candidates") or []
        parts = ((candidates[0].get("content") or {}).get("parts") or []) if candidates else []
        text_chunks: list[str] = []
        tool_calls: list[ToolCall] = []
        for idx, part in enumerate(parts):
            if not isinstance(part, dict):
                continue
            if "text" in part and part["text"]:
                text_chunks.append(str(part["text"]))
            fc = part.get("functionCall")
            if isinstance(fc, dict) and fc.get("name"):
                args = fc.get("args") if isinstance(fc.get("args"), dict) else {}
                tool_calls.append(ToolCall(id=f"gem-{idx}-{uuid.uuid4().hex[:6]}", name=str(fc["name"]), arguments=args))

        um = data.get("usageMetadata") or {}
        cached_tokens = int(um.get("cachedContentTokenCount") or 0)
        usage = {
            "input_tokens": int(um.get("promptTokenCount") or 0),
            "output_tokens": int(um.get("candidatesTokenCount") or 0),
            "cached_tokens": cached_tokens,
        }
        return ModelResponse(
            text="\n".join(text_chunks).strip(),
            tool_calls=tool_calls,
            usage=usage,
            model=self.model,
            provider=self.provider_name,
            cached_tokens=cached_tokens,
            raw=data,
        )


class AnthropicProvider(ModelProvider):
    """Direct Anthropic Messages REST API provider."""

    provider_name = "anthropic"
    DEFAULT_BASE_URL = "https://api.anthropic.com"

    def __init__(
        self,
        *,
        model: str = "claude-sonnet-4-5",
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        enable_context_cache: bool = True,
        timeout: float = 60.0,
        http_client: Optional[HttpClient] = None,
    ):
        super().__init__(
            model=model,
            api_key=api_key or os.environ.get("ANTHROPIC_API_KEY"),
            base_url=base_url or self.DEFAULT_BASE_URL,
            timeout=timeout,
            http_client=http_client,
        )
        self.enable_context_cache = bool(enable_context_cache)

    @staticmethod
    def _to_anthropic_messages(messages: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for msg in messages:
            role = msg.get("role", "user")
            if role == "system":
                out.append({"role": "user", "content": f"[system]\n{msg.get('content', '')}"})
            elif role == "user":
                out.append({"role": "user", "content": str(msg.get("content", ""))})
            elif role == "assistant":
                blocks: list[dict[str, Any]] = []
                if msg.get("content"):
                    blocks.append({"type": "text", "text": str(msg["content"])})
                for tc in msg.get("tool_calls") or []:
                    blocks.append({
                        "type": "tool_use",
                        "id": str(tc.get("id") or f"tu_{uuid.uuid4().hex[:8]}"),
                        "name": str(tc["name"]),
                        "input": tc.get("arguments") or {},
                    })
                if blocks:
                    out.append({"role": "assistant", "content": blocks})
            elif role == "tool":
                block = {
                    "type": "tool_result",
                    "tool_use_id": str(msg.get("tool_call_id") or ""),
                    "content": str(msg.get("content", "")),
                }
                # Merge consecutive tool_result blocks into a single role="user" message
                if (
                    out
                    and out[-1].get("role") == "user"
                    and isinstance(out[-1].get("content"), list)
                    and out[-1]["content"]
                    and isinstance(out[-1]["content"][0], dict)
                    and out[-1]["content"][0].get("type") == "tool_result"
                ):
                    out[-1]["content"].append(block)
                else:
                    out.append({"role": "user", "content": [block]})
        return out

    def complete(
        self,
        messages: Sequence[dict[str, Any]],
        tools: Sequence[ToolSpec],
        system_prompt: str,
        *,
        max_tokens: int = 4096,
    ) -> ModelResponse:
        if not self.api_key:
            raise RuntimeError("AnthropicProvider requires ANTHROPIC_API_KEY or explicit api_key")
        url = f"{self.base_url}/v1/messages"
        headers = {
            "x-api-key": self.api_key,
            "anthropic-version": "2023-06-01",
        }
        body: dict[str, Any] = {
            "model": self.model,
            "max_tokens": int(max_tokens),
            "messages": self._to_anthropic_messages(messages),
        }
        if system_prompt:
            if self.enable_context_cache:
                body["system"] = [{
                    "type": "text",
                    "text": system_prompt,
                    "cache_control": {"type": "ephemeral"},
                }]
            else:
                body["system"] = system_prompt
        if tools:
            body["tools"] = [
                {
                    "name": t.name,
                    "description": t.description,
                    "input_schema": t.parameters,
                }
                for t in tools
            ]

        data = self._http("POST", url, headers, body, self.timeout)
        text_chunks: list[str] = []
        tool_calls: list[ToolCall] = []
        for block in data.get("content") or []:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text" and block.get("text"):
                text_chunks.append(str(block["text"]))
            elif btype == "tool_use" and block.get("name"):
                inp = block.get("input") if isinstance(block.get("input"), dict) else {}
                tool_calls.append(ToolCall(
                    id=str(block.get("id") or f"tu_{uuid.uuid4().hex[:8]}"),
                    name=str(block["name"]),
                    arguments=inp,
                ))

        um = data.get("usage") or {}
        cached_tokens = int(um.get("cache_read_input_tokens") or 0)
        usage = {
            "input_tokens": int(um.get("input_tokens") or 0),
            "output_tokens": int(um.get("output_tokens") or 0),
            "cached_tokens": cached_tokens,
        }
        return ModelResponse(
            text="\n".join(text_chunks).strip(),
            tool_calls=tool_calls,
            usage=usage,
            model=self.model,
            provider=self.provider_name,
            cached_tokens=cached_tokens,
            raw=data,
        )


class OpenAICompatibleProvider(ModelProvider):
    """OpenAI-compatible Chat Completions REST adapter (OpenAI, DeepSeek, Ark, vLLM, etc.)."""

    provider_name = "openai"
    DEFAULT_BASE_URL = "https://api.openai.com/v1"

    def __init__(
        self,
        *,
        model: str = "gpt-4o",
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        timeout: float = 60.0,
        http_client: Optional[HttpClient] = None,
    ):
        super().__init__(
            model=model,
            api_key=api_key or os.environ.get("OPENAI_API_KEY") or os.environ.get("DEEPSEEK_API_KEY"),
            base_url=base_url or os.environ.get("OPENAI_BASE_URL") or self.DEFAULT_BASE_URL,
            timeout=timeout,
            http_client=http_client,
        )

    @staticmethod
    def _to_openai_messages(messages: Sequence[dict[str, Any]], system_prompt: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if system_prompt:
            out.append({"role": "system", "content": system_prompt})
        for msg in messages:
            role = msg.get("role", "user")
            if role == "assistant":
                item: dict[str, Any] = {"role": "assistant", "content": msg.get("content") or ""}
                if msg.get("tool_calls"):
                    item["tool_calls"] = [
                        {
                            "id": str(tc.get("id") or f"call_{uuid.uuid4().hex[:8]}"),
                            "type": "function",
                            "function": {
                                "name": str(tc["name"]),
                                "arguments": json.dumps(tc.get("arguments") or {}, ensure_ascii=False),
                            },
                        }
                        for tc in msg["tool_calls"]
                    ]
                out.append(item)
            elif role == "tool":
                out.append({
                    "role": "tool",
                    "tool_call_id": str(msg.get("tool_call_id") or ""),
                    "content": str(msg.get("content", "")),
                })
            else:
                out.append({"role": role, "content": str(msg.get("content", ""))})
        return out

    def complete(
        self,
        messages: Sequence[dict[str, Any]],
        tools: Sequence[ToolSpec],
        system_prompt: str,
        *,
        max_tokens: int = 4096,
    ) -> ModelResponse:
        if not self.api_key:
            raise RuntimeError("OpenAICompatibleProvider requires OPENAI_API_KEY or explicit api_key")
        url = f"{self.base_url}/chat/completions"
        headers = {"Authorization": f"Bearer {self.api_key}"}
        body: dict[str, Any] = {
            "model": self.model,
            "max_tokens": int(max_tokens),
            "messages": self._to_openai_messages(messages, system_prompt),
        }
        if tools:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": t.name,
                        "description": t.description,
                        "parameters": t.parameters,
                    },
                }
                for t in tools
            ]
        data = self._http("POST", url, headers, body, self.timeout)
        choices = data.get("choices") or []
        msg = (choices[0].get("message") or {}) if choices else {}
        text = str(msg.get("content") or "").strip()
        tool_calls: list[ToolCall] = []
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function") or {}
            name = fn.get("name")
            if not name:
                continue
            raw_args = fn.get("arguments", "{}")
            if isinstance(raw_args, dict):
                args = raw_args
            else:
                try:
                    parsed = json.loads(str(raw_args))
                    args = parsed if isinstance(parsed, dict) else {"value": parsed}
                except ValueError:
                    args = {}
            tool_calls.append(ToolCall(
                id=str(tc.get("id") or f"call_{uuid.uuid4().hex[:8]}"),
                name=str(name),
                arguments=args,
            ))

        um = data.get("usage") or {}
        prompt_details = um.get("prompt_tokens_details") or {}
        cached_tokens = int(prompt_details.get("cached_tokens") or 0)
        usage = {
            "input_tokens": int(um.get("prompt_tokens") or 0),
            "output_tokens": int(um.get("completion_tokens") or 0),
            "cached_tokens": cached_tokens,
        }
        return ModelResponse(
            text=text,
            tool_calls=tool_calls,
            usage=usage,
            model=self.model,
            provider=self.provider_name,
            cached_tokens=cached_tokens,
            raw=data,
        )


def create_provider(
    provider: str = "gemini",
    *,
    model: Optional[str] = None,
    api_key: Optional[str] = None,
    base_url: Optional[str] = None,
    context_cache: bool = True,
    http_client: Optional[HttpClient] = None,
) -> ModelProvider:
    """Factory for Path B model providers (`gemini`, `anthropic`, `openai` / `openai-compatible`)."""
    p = str(provider or "gemini").strip().lower()
    if p in ("gemini", "google"):
        return GeminiProvider(
            model=model or "gemini-2.5-pro",
            api_key=api_key,
            base_url=base_url,
            enable_context_cache=context_cache,
            http_client=http_client,
        )
    if p in ("anthropic", "claude"):
        return AnthropicProvider(
            model=model or "claude-sonnet-4-5",
            api_key=api_key,
            base_url=base_url,
            enable_context_cache=context_cache,
            http_client=http_client,
        )
    if p in ("openai", "openai-compatible", "deepseek", "compatible"):
        return OpenAICompatibleProvider(
            model=model or "gpt-4o",
            api_key=api_key,
            base_url=base_url,
            http_client=http_client,
        )
    raise ValueError(f"unsupported direct secretary provider {provider!r}; expected gemini, anthropic, or openai")


# ---------- Minimal Secretary Control Toolset ----------


def secretary_tool_specs() -> list[ToolSpec]:
    return [
        ToolSpec(
            name="exec_claudesec",
            description="Run a claudesec control-plane CLI subcommand (status, spawn, send, log, peek, queue, notice, remind, shelve, wake, close, interrupt, model, cost, budget).",
            parameters={
                "type": "object",
                "properties": {
                    "args": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Subcommand and arguments, e.g. ['status'] or ['send', 'w1', 'please run tests']",
                    }
                },
                "required": ["args"],
            },
        ),
        ToolSpec(
            name="read_state_file",
            description="Read a state, memory, queue, or report file strictly inside CLAUDESEC_HOME (never project source code).",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative path under CLAUDESEC_HOME (e.g. 'queue.md', 'memory/notes.md')"},
                    "max_chars": {"type": "integer", "description": "Maximum characters to return (default 16000)"},
                },
                "required": ["path"],
            },
        ),
        ToolSpec(
            name="write_memory",
            description="Write or append to a note/memory file strictly inside CLAUDESEC_HOME.",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative path under CLAUDESEC_HOME (e.g. 'memory/prefs.md')"},
                    "content": {"type": "string", "description": "Text content to write"},
                    "append": {"type": "boolean", "description": "Append instead of overwrite (default false)"},
                },
                "required": ["path", "content"],
            },
        ),
        ToolSpec(
            name="ask_user",
            description="Present a structured decision card to the user in Cockpit/TUI with up to 4 clear options.",
            parameters={
                "type": "object",
                "properties": {
                    "question": {"type": "string", "description": "Concise decision question"},
                    "options": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "label": {"type": "string"},
                                "description": {"type": "string"},
                                "recommended": {"type": "boolean"},
                            },
                            "required": ["label"],
                        },
                    },
                    "worker": {"type": "string", "description": "Optional related worker name"},
                },
                "required": ["question", "options"],
            },
        ),
        ToolSpec(
            name="search_history",
            description="Read-only search across CLAUDESEC_HOME history, worker report logs, queue.md, notices.md, and lessons.md.",
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Case-insensitive substring or regex pattern"},
                    "max_results": {"type": "integer", "description": "Max matching lines (default 20)"},
                },
                "required": ["query"],
            },
        ),
    ]


# ---------- Direct API Secretary Runtime (Path B) ----------


class DirectApiSecretaryRuntime(DirectApiSecretaryRuntimeBase):
    """In-process model-agnostic Secretary engine with 0ms UMB event wakeup (design.md §6.3)."""

    name = "direct"

    def __init__(
        self,
        cs: Any = None,
        *,
        home: Optional[Path] = None,
        provider: Optional[ModelProvider] = None,
        provider_name: str = "gemini",
        model: Optional[str] = None,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        context_cache: bool = True,
        system_prompt: Optional[str] = None,
        umb_store: Optional[UmbSqliteStore] = None,
        claudesec_bin: Optional[Path] = None,
        cmd_runner: Optional[Callable[[list[str]], dict[str, Any]]] = None,
        http_client: Optional[HttpClient] = None,
        on_event: Optional[Callable[[dict[str, Any]], None]] = None,
        max_tool_rounds: int = 8,
    ):
        super().__init__(cs=cs, on_event=on_event)
        if home is not None:
            self.home = Path(home)
        elif cs is not None and hasattr(cs, "HOME"):
            self.home = Path(cs.HOME)
        else:
            self.home = Path(os.environ.get("CLAUDESEC_HOME") or (Path.home() / ".claudesec"))

        self.state_dir = self.home / "direct-secretary"
        self.state_path = self.state_dir / "state.json"
        self.claudesec_bin = Path(claudesec_bin) if claudesec_bin else (
            Path(cs.SELF) if (cs is not None and hasattr(cs, "SELF")) else (Path(__file__).resolve().parent.parent / "bin" / "claudesec")
        )
        self._cmd_runner = cmd_runner
        self._http_client = http_client
        self._context_cache = bool(context_cache)
        self.max_tool_rounds = max(1, int(max_tool_rounds))

        if provider is not None:
            self.provider = provider
        else:
            self.provider = create_provider(
                provider_name,
                model=model,
                api_key=api_key,
                base_url=base_url,
                context_cache=context_cache,
                http_client=http_client,
            )

        self.system_prompt = system_prompt or self._load_default_system_prompt()
        self.tools = secretary_tool_specs()
        self.umb_store = umb_store

        self._lock = threading.RLock()
        self._turn_lock = threading.Lock()
        self._messages: list[dict[str, Any]] = []
        self._decisions: dict[str, dict[str, Any]] = {}
        self._usage_totals: dict[str, int] = {"input_tokens": 0, "output_tokens": 0, "cached_tokens": 0}
        self._pending_progress: list[str] = []
        self._ui_listeners: list[UiListener] = []
        self._wake_queue: queue.Queue[dict[str, Any]] = queue.Queue()
        self._stop_event = threading.Event()
        self._loop_thread: Optional[threading.Thread] = None
        self._umb_unsub: Optional[Callable[[], None]] = None
        self._busy = False
        self._last_idle_at = time.time()

        self._load_state()
        if self.umb_store is not None:
            self.attach_umb(self.umb_store)

    def _load_default_system_prompt(self) -> str:
        repo_prompt = Path(__file__).resolve().parent.parent / "prompts" / "secretary.md"
        if repo_prompt.is_file():
            with contextlib.suppress(OSError):
                text = repo_prompt.read_text(encoding="utf-8")
                if text.strip():
                    return DEFAULT_SYSTEM_PROMPT + "\n\n" + text[:12000]
        return DEFAULT_SYSTEM_PROMPT

    # ---------- Persistence & Recovery ----------

    def _save_state(self) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "provider": self.provider.provider_name,
            "model": self.provider.model,
            "messages": self._messages[-200:],
            "decisions": self._decisions,
            "usage_totals": self._usage_totals,
            "updated_at": _utc_now_iso(),
        }
        tmp = self.state_path.with_name(f".state.{os.getpid()}.tmp")
        try:
            tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.state_path)
        finally:
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)

    def _load_state(self) -> None:
        if not self.state_path.is_file():
            return
        with contextlib.suppress(OSError, ValueError):
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                if isinstance(data.get("messages"), list):
                    self._messages = data["messages"]
                if isinstance(data.get("decisions"), dict):
                    self._decisions = data["decisions"]
                if isinstance(data.get("usage_totals"), dict):
                    for k in ("input_tokens", "output_tokens", "cached_tokens"):
                        self._usage_totals[k] = int(data["usage_totals"].get(k) or 0)

    def reset_conversation(self) -> None:
        with self._lock:
            self._messages = []
            self._save_state()

    # ---------- Hot Model Switching ----------

    def switch_model(
        self,
        provider: str,
        model: Optional[str] = None,
        *,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        context_cache: Optional[bool] = None,
    ) -> dict[str, Any]:
        """Hot-switch active LLM provider/model while keeping full conversation history."""
        new_provider = create_provider(
            provider,
            model=model,
            api_key=api_key,
            base_url=base_url,
            context_cache=self._context_cache if context_cache is None else context_cache,
            http_client=self._http_client,
        )
        with self._lock:
            self.provider = new_provider
            self._save_state()
        info = {"provider": self.provider.provider_name, "model": self.provider.model}
        self._emit_ui("secretary_model_switched", info)
        return info

    # ---------- UI Listeners & Status ----------

    def add_ui_listener(self, listener: UiListener) -> Callable[[], None]:
        with self._lock:
            self._ui_listeners.append(listener)

        def _remove() -> None:
            with self._lock:
                with contextlib.suppress(ValueError):
                    self._ui_listeners.remove(listener)

        return _remove

    def _emit_ui(self, event_type: str, payload: dict[str, Any]) -> None:
        with self._lock:
            listeners = list(self._ui_listeners)
        for cb in listeners:
            with contextlib.suppress(Exception):
                cb(event_type, dict(payload))

    def status_snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "runtime": self.name,
                "provider": self.provider.provider_name,
                "model": self.provider.model,
                "busy": self._busy,
                "idle_since": self._last_idle_at,
                "message_count": len(self._messages),
                "messages": list(self._messages[-50:]),
                "pending_decisions": [d for d in self._decisions.values() if d.get("status") == "pending"],
                "usage_totals": dict(self._usage_totals),
            }

    # ---------- 0ms UMB Event Subscription & Loop ----------

    def attach_umb(self, store: UmbSqliteStore) -> None:
        if self._umb_unsub is not None:
            self._umb_unsub()
        self.umb_store = store
        self._umb_unsub = store.subscribe(self.on_umb_event, target="secretary")

    def on_umb_event(self, event: dict[str, Any]) -> None:
        """0ms callback invoked directly by UmbSqliteStore on new secretary events."""
        wake_policy = str(event.get("wake_policy") or "coalesce")
        if wake_policy == "silent_batch":
            with self._lock:
                self._pending_progress.append(str(event.get("text") or event.get("summary") or ""))
            if self.umb_store is not None and event.get("id"):
                self.umb_store.mark_acked([int(event["id"])])
            return
        self._wake_queue.put({"kind": "umb_event", "event": event})

    def deliver_event(
        self,
        text: str,
        *,
        kind: Optional[str] = None,
        key: Optional[str] = None,
        priority: str = "normal",
        wake_policy: str = "immediate",
        source: str = "system",
    ) -> Any:
        if self.umb_store is not None:
            ev = self.umb_store.publish(
                text,
                source=source,
                target="secretary",
                kind=kind or "report",
                priority=priority,
                wake_policy=wake_policy,
                key=key,
                enforce_acl=False,
            )
            return ev["id"]
        ev_id = super().deliver_event(
            text, kind=kind, key=key, priority=priority, wake_policy=wake_policy, source=source
        )
        self.on_umb_event({
            "id": ev_id,
            "text": text,
            "kind": kind or "report",
            "priority": priority,
            "wake_policy": wake_policy,
            "from": source,
        })
        return ev_id

    def start_background_loop(self) -> None:
        """Start the 0ms event-driven background wakeup thread."""
        with self._lock:
            if self._loop_thread is not None and self._loop_thread.is_alive():
                return
            self._stop_event.clear()
            self._loop_thread = threading.Thread(
                target=self._event_loop,
                name="direct-secretary-loop",
                daemon=True,
            )
            self._loop_thread.start()

    def stop_background_loop(self, timeout: float = 2.0) -> None:
        self._stop_event.set()
        self._wake_queue.put({"kind": "stop"})
        t = self._loop_thread
        if t is not None and t.is_alive() and threading.current_thread() is not t:
            t.join(timeout=timeout)
        if self._umb_unsub is not None:
            self._umb_unsub()
            self._umb_unsub = None

    def run_loop(
        self,
        new: bool = False,
        extra_args: Sequence[str] = (),
        wait_pids: Sequence[str] = (),
        replace: bool = False,
    ) -> Any:
        if new:
            self.reset_conversation()
        self.start_background_loop()
        return self._loop_thread

    def _event_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                item = self._wake_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if not isinstance(item, dict) or item.get("kind") == "stop":
                break
            if item.get("kind") == "umb_event":
                ev = item["event"]
                ev_id = ev.get("id")
                src = ev.get("from") or "system"
                body = str(ev.get("text") or "")
                prompt = f"[claudesec UMB event from {src}]\n{body}"
                if self.umb_store is not None and isinstance(ev_id, int):
                    self.umb_store.mark_delivered([ev_id])
                try:
                    self.process_turn(prompt, source=str(src))
                    if self.umb_store is not None and isinstance(ev_id, int):
                        self.umb_store.mark_acked([ev_id])
                except Exception as exc:
                    if self.umb_store is not None and isinstance(ev_id, int):
                        self.umb_store.requeue([ev_id])
                        refreshed = self.umb_store.get_event(ev_id)
                        if refreshed and int(refreshed.get("retry_count") or 0) <= 3 and not self._stop_event.is_set():
                            def _retry_push(e: dict[str, Any] = refreshed) -> None:
                                if not self._stop_event.is_set():
                                    self._wake_queue.put({"kind": "umb_event", "event": e})
                            t = threading.Timer(0.25, _retry_push)
                            t.daemon = True
                            t.start()
                    self._emit_ui("secretary_error", {"error": str(exc), "event_id": ev_id})

    # ---------- Tool Execution ----------

    _SENSITIVE_READ_NAMES = frozenset({
        "daemon.token",
        "config.json",
        "daemon.json",
    })
    _SENSITIVE_READ_SUFFIXES = (".key", ".pem")
    _WRITE_MEMORY_ALLOWED_TOP_MD = frozenset({"lessons.md"})
    _WRITE_MEMORY_ALLOWED_DIRS = frozenset({"memory", "notes", "briefs"})

    def _safe_home_path(self, rel_path: str) -> Path:
        raw = str(rel_path or "").strip()
        if not raw:
            raise ValueError("path must not be empty")
        base = self.home.resolve()
        candidate = (base / raw).resolve() if not Path(raw).is_absolute() else Path(raw).resolve()
        if candidate != base and base not in candidate.parents:
            raise PermissionError(f"access denied: {rel_path!r} is outside CLAUDESEC_HOME ({base})")
        return candidate

    def _check_readable_state_path(self, target: Path) -> None:
        base = self.home.resolve()
        rel = target.relative_to(base)
        parts = rel.parts
        name = target.name
        lower = name.lower()
        if lower in self._SENSITIVE_READ_NAMES:
            raise PermissionError(f"access denied: reading sensitive file {rel.as_posix()!r} is forbidden")
        if lower == "umb.db" or lower.startswith("umb.db-"):
            raise PermissionError(f"access denied: reading database file {rel.as_posix()!r} is forbidden")
        if any(p.lower() == "secrets" for p in parts):
            raise PermissionError(f"access denied: reading under secrets/ ({rel.as_posix()!r}) is forbidden")
        if any(lower.endswith(sfx) for sfx in self._SENSITIVE_READ_SUFFIXES):
            raise PermissionError(f"access denied: reading key/cert file {rel.as_posix()!r} is forbidden")
        if lower == ".env" or lower.startswith(".env."):
            raise PermissionError(f"access denied: reading env file {rel.as_posix()!r} is forbidden")

    def _check_writable_memory_path(self, target: Path) -> None:
        base = self.home.resolve()
        rel = target.relative_to(base)
        parts = rel.parts
        if not parts:
            raise PermissionError("access denied: cannot write to CLAUDESEC_HOME root")
        if len(parts) == 1:
            if parts[0] in self._WRITE_MEMORY_ALLOWED_TOP_MD:
                return
            raise PermissionError(
                f"access denied: write_memory only allows memory/, notes/, briefs/ (*.md), or lessons.md; got {rel.as_posix()!r}"
            )
        top_dir = parts[0]
        if top_dir == "memory":
            return
        if top_dir in self._WRITE_MEMORY_ALLOWED_DIRS and target.suffix.lower() == ".md":
            return
        raise PermissionError(
            f"access denied: write_memory cannot write control-plane path {rel.as_posix()!r}"
        )

    def _exec_tool(self, call: ToolCall) -> dict[str, Any]:
        name = call.name
        args = call.arguments or {}
        try:
            if name == "exec_claudesec":
                cli_args = [str(a) for a in (args.get("args") or [])]
                if not cli_args:
                    return {"ok": False, "error": "args must be a non-empty list"}
                sub = cli_args[0]
                if sub not in ALLOWED_CLAUDESEC_SUBCOMMANDS:
                    return {"ok": False, "error": f"subcommand {sub!r} is not allowed"}
                if self._cmd_runner is not None:
                    return self._cmd_runner(cli_args)
                env = os.environ.copy()
                env["CLAUDESEC_HOME"] = str(self.home)
                proc = subprocess.run(
                    [sys.executable, str(self.claudesec_bin), *cli_args],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=30,
                )
                return {
                    "ok": proc.returncode == 0,
                    "exit_code": proc.returncode,
                    "stdout": proc.stdout[:12000],
                    "stderr": proc.stderr[:4000],
                }

            if name == "read_state_file":
                target = self._safe_home_path(str(args.get("path") or ""))
                self._check_readable_state_path(target)
                if not target.is_file():
                    return {"ok": False, "error": f"file not found: {target.name}"}
                max_chars = int(args.get("max_chars") or 16000)
                content = target.read_text(encoding="utf-8", errors="replace")
                return {"ok": True, "path": str(target), "content": content[:max_chars], "truncated": len(content) > max_chars}

            if name == "write_memory":
                target = self._safe_home_path(str(args.get("path") or ""))
                self._check_writable_memory_path(target)
                content = str(args.get("content") or "")
                append = bool(args.get("append", False))
                target.parent.mkdir(parents=True, exist_ok=True)
                if append and target.exists():
                    with open(target, "a", encoding="utf-8") as fh:
                        fh.write(content)
                else:
                    target.write_text(content, encoding="utf-8")
                return {"ok": True, "path": str(target), "bytes": len(content.encode("utf-8"))}

            if name == "ask_user":
                question = str(args.get("question") or "").strip()
                options = args.get("options") if isinstance(args.get("options"), list) else []
                worker = str(args.get("worker") or "").strip()
                dec_id = f"dec-{uuid.uuid4().hex[:8]}"
                card = {
                    "id": dec_id,
                    "question": question,
                    "options": options[:4],
                    "worker": worker,
                    "status": "pending",
                    "answer": None,
                    "created_at": _utc_now_iso(),
                }
                with self._lock:
                    self._decisions[dec_id] = card
                    self._save_state()
                self._emit_ui("decision_created", card)
                return {"ok": True, "decision_id": dec_id, "status": "pending"}

            if name == "search_history":
                query = str(args.get("query") or "").strip()
                max_results = max(1, min(100, int(args.get("max_results") or 20)))
                if not query:
                    return {"ok": False, "error": "query must not be empty"}
                pattern = re.compile(query, re.IGNORECASE)
                matches: list[dict[str, Any]] = []
                candidates: list[Path] = []
                for fixed in ("queue.md", "notices.md", "lessons.md"):
                    p = self.home / fixed
                    if p.is_file():
                        candidates.append(p)
                hist_dir = self.home / "history"
                if hist_dir.is_dir():
                    candidates.extend(sorted(hist_dir.rglob("*.md"))[:100])
                workers_dir = self.home / "workers"
                if workers_dir.is_dir():
                    candidates.extend(sorted(workers_dir.glob("*/reports.log"))[:100])
                for path in candidates:
                    if len(matches) >= max_results:
                        break
                    with contextlib.suppress(OSError):
                        for lineno, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                            if pattern.search(line):
                                matches.append({
                                    "file": str(path.relative_to(self.home)),
                                    "line": lineno,
                                    "text": line[:300],
                                })
                                if len(matches) >= max_results:
                                    break
                return {"ok": True, "count": len(matches), "matches": matches}

            return {"ok": False, "error": f"unknown tool: {name}"}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    # ---------- Turn Execution ----------

    def process_turn(self, user_or_event_text: str, *, source: str = "user") -> dict[str, Any]:
        """Run one complete reasoning + tool-calling turn synchronously and persist state."""
        with self._turn_lock:
            with self._lock:
                self._busy = True
                progress_notes = list(self._pending_progress)
                self._pending_progress.clear()
                rollback_idx = len(self._messages)

            self._emit_ui("secretary_turn_start", {"source": source, "text": user_or_event_text})
            completed_turn = False
            try:
                content = str(user_or_event_text)
                if progress_notes:
                    joined = "\n".join(f"- {p}" for p in progress_notes[-20:])
                    content = f"[claudesec PROGRESS batch]\n{joined}\n\n{content}"

                with self._lock:
                    self._messages.append({
                        "role": "user",
                        "content": content,
                        "source": source,
                        "at": _utc_now_iso(),
                    })

                final_text = ""
                executed_tools: list[dict[str, Any]] = []
                for _round in range(self.max_tool_rounds):
                    with self._lock:
                        msgs_snapshot = list(self._messages)
                    resp = self.provider.complete(msgs_snapshot, self.tools, self.system_prompt)
                    with self._lock:
                        for k in ("input_tokens", "output_tokens", "cached_tokens"):
                            self._usage_totals[k] += int(resp.usage.get(k) or 0)
                        assistant_msg: dict[str, Any] = {
                            "role": "assistant",
                            "content": resp.text,
                            "model": resp.model,
                            "provider": resp.provider,
                            "at": _utc_now_iso(),
                        }
                        if resp.tool_calls:
                            assistant_msg["tool_calls"] = [
                                {"id": tc.id, "name": tc.name, "arguments": tc.arguments}
                                for tc in resp.tool_calls
                            ]
                        self._messages.append(assistant_msg)
                        self._save_state()

                    if resp.text:
                        final_text = resp.text

                    if not resp.tool_calls:
                        break

                    for tc in resp.tool_calls:
                        self._emit_ui("secretary_tool_call", {"id": tc.id, "name": tc.name, "arguments": tc.arguments})
                        result = self._exec_tool(tc)
                        executed_tools.append({"id": tc.id, "name": tc.name, "result": result})
                        self._emit_ui("secretary_tool_result", {"id": tc.id, "name": tc.name, "result": result})
                        with self._lock:
                            self._messages.append({
                                "role": "tool",
                                "tool_call_id": tc.id,
                                "name": tc.name,
                                "content": json.dumps(result, ensure_ascii=False),
                                "at": _utc_now_iso(),
                            })
                            self._save_state()

                completed_turn = True
                turn_result = {
                    "text": final_text,
                    "tool_calls": executed_tools,
                    "provider": self.provider.provider_name,
                    "model": self.provider.model,
                    "usage_totals": dict(self._usage_totals),
                    "at": _utc_now_iso(),
                }
                self._emit_ui("secretary_message", turn_result)
                return turn_result
            except Exception:
                if not completed_turn:
                    with self._lock:
                        self._messages = self._messages[:rollback_idx]
                        if progress_notes:
                            self._pending_progress = progress_notes + self._pending_progress
                        self._save_state()
                raise
            finally:
                with self._lock:
                    self._busy = False
                    self._last_idle_at = time.time()

    def handle_user_message(self, text: str) -> dict[str, Any]:
        return self.process_turn(text, source="user")

    def answer_decision(self, decision_id: str, answer: str) -> Optional[dict[str, Any]]:
        """Resolve a pending `ask_user` decision card and notify listeners."""
        with self._lock:
            card = self._decisions.get(decision_id)
            if card is None:
                return None
            card["status"] = "answered"
            card["answer"] = str(answer)
            card["answered_at"] = _utc_now_iso()
            self._save_state()
            snapshot = dict(card)
        self._emit_ui("decision_answered", snapshot)
        return snapshot

    def list_decisions(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(d) for d in self._decisions.values()]

    def cleanup(self) -> None:
        self.stop_background_loop()


# Register Path B direct API secretary runtime under 'direct' and 'api'
register_secretary_runtime("direct", lambda cs=None, **kw: DirectApiSecretaryRuntime(cs=cs, **kw))
register_secretary_runtime("api", lambda cs=None, **kw: DirectApiSecretaryRuntime(cs=cs, **kw))
