"""One OpenAI-compatible request per turn. Network failures never trigger implicit retries."""

from __future__ import annotations

import http.client
import hashlib
import ipaddress
import json
import math
import os
import queue
import re
import threading
from dataclasses import dataclass, field, replace
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


PRESETS = {
    "openai": ("https://api.openai.com/v1", "OPENAI_API_KEY"),
    "qwen": ("https://dashscope.aliyuncs.com/compatible-mode/v1", "DASHSCOPE_API_KEY"),
    "deepseek": ("https://api.deepseek.com", "DEEPSEEK_API_KEY"),
    "custom": (None, "BENCHMARK_API_KEY"),
}
MAX_RESPONSE_BYTES = 16 * 1024 * 1024


class ProviderError(RuntimeError):
    """A failed turn; even a failed request may have consumed model tokens."""


@dataclass(frozen=True)
class Reply:
    text: str
    model: str
    usage: dict
    finish_reason: str | None = None
    route: str | None = None
    response_id_sha256: str | None = None
    request_body_sha256: str | None = None
    response_body_sha256: str | None = None


def _id_hash(response):
    value = response.get("id")
    if isinstance(value, str) and value:
        return hashlib.sha256(value.encode("utf-8")).hexdigest()


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _base_url(value: str) -> str:
    if not value or any(c.isspace() or ord(c) < 32 for c in value) or "\\" in value:
        raise ValueError("Supply a Chat Completions base URL.")
    try:
        parts = urlsplit(value)
        host = parts.hostname
        _ = parts.port
    except ValueError:
        raise ValueError("Invalid Chat Completions base URL.") from None
    if not host or parts.username is not None or parts.password is not None or "?" in value or "#" in value:
        raise ValueError("Supply a base URL without credentials, query or fragment.")
    try:
        local = ipaddress.ip_address(host).is_loopback
    except ValueError:
        local = host == "localhost"
    if parts.scheme != "https" and not (local and parts.scheme == "http"):
        raise ValueError("The base URL requires HTTPS or loopback HTTP.")
    return value.rstrip("/").removesuffix("/chat/completions").removesuffix("/responses")


def _chat_stream(body):
    parts, usage, model, finish, route = [], {}, "", None, None
    response_id = None
    for line in body.splitlines():
        if not line.startswith(b"data:"):
            continue
        data = line[5:].strip()
        if data == b"[DONE]":
            if not model or finish is None:
                break
            if not isinstance(model, str) or not isinstance(usage, dict):
                raise ValueError("Invalid streaming model or usage")
            return Reply("".join(parts), model, usage, finish, route, response_id)
        frame = json.loads(data)
        response_id = response_id or _id_hash(frame)
        if frame.get("error"):
            raise ProviderError("Gateway reported an error during the stream.")
        model = frame.get("model") or model
        route = frame.get("provider") or route
        usage = frame.get("usage") or usage
        for choice in frame.get("choices", []):
            if choice.get("index", 0) == 0:
                parts.append(choice["delta"].get("content") or "")
                finish = choice.get("finish_reason") or finish
    raise ProviderError("Gateway returned an incomplete Chat Completions stream.")


def _parse_reply(body: bytes, api_format="chat") -> Reply:
    try:
        if api_format == "chat-stream":
            return _chat_stream(body)
        response = json.loads(body)
        model = response["model"]
        if not isinstance(model, str) or not model.strip():
            raise ValueError
        usage = response.get("usage") or {}
        if not isinstance(usage, dict):
            raise ValueError
        if api_format == "responses":
            if response.get("status") not in ("completed", "incomplete") or response.get("error"):
                raise ProviderError("Gateway did not complete the Responses request.")
            content = "".join(part["text"] for item in response["output"] if item["type"] == "message"
                              for part in item["content"] if part["type"] == "output_text")
            for src, dst in (("input_tokens", "prompt_tokens"), ("output_tokens", "completion_tokens")):
                if src in usage:
                    usage[dst] = usage[src]
            reason = (response.get("incomplete_details") or {}).get("reason") or response["status"]
            return Reply(content, model, usage, reason, response.get("provider"), _id_hash(response))
        choice = response["choices"][0]
        content = choice["message"]["content"]
        if not isinstance(content, str):
            content = "" if content is None else None
        if content is None:
            raise ValueError
        return Reply(content, model, usage, choice.get("finish_reason"), response.get("provider"), _id_hash(response))
    except (KeyError, IndexError, TypeError, ValueError, AttributeError, RecursionError):
        raise ProviderError("Gateway returned an invalid model response.") from None


@dataclass(frozen=True)
class ChatProvider:
    provider: str
    model: str
    base_url: str
    key_env: str
    api_format: str = "chat"
    options: dict = field(default_factory=dict)
    api_key: str = field(default="", repr=False, compare=False)

    @property
    def metadata(self) -> dict:
        return {"provider": self.provider, "model": self.model, "base_url": self.base_url,
                "api_format": self.api_format, "api_options": self.options}

    def complete(self, messages: list, *, timeout: float, max_tokens: int) -> Reply:
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be a positive finite number.")
        if type(max_tokens) is not int or max_tokens < 1:
            raise ValueError("max_tokens must be a positive integer.")
        key = (self.api_key or os.getenv(self.key_env, "")).strip()
        if not key:
            raise ProviderError(f"Set {self.key_env} to the model endpoint's API key.")
        if not key.isascii() or any(ord(c) <= 32 or ord(c) == 127 for c in key):
            raise ProviderError(f"{self.key_env} contains invalid header characters.")
        if self.api_format == "responses":
            endpoint = "/responses"
            payload = {"model": self.model, "input": messages, "max_output_tokens": max_tokens, "store": False}
        else:
            endpoint = "/chat/completions"
            token_field = "max_completion_tokens" if self.provider == "openai" else "max_tokens"
            payload = {"model": self.model, "messages": messages, token_field: max_tokens, "stream": False}
            if self.api_format == "chat-stream":
                payload.update(stream=True, stream_options={"include_usage": True})
        options = self.options.copy()
        response_format = options.pop("response_format", None)
        payload.update(options)
        if response_format is not None:
            if self.api_format == "responses":
                payload["text"] = {"format": response_format}
            else:
                payload["response_format"] = response_format
        request = Request(
            self.base_url + endpoint,
            data=json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8"),
            headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
        )
        # urllib's timeout applies to each socket operation. Bound caller wall time
        # as well, including DNS resolution and servers which trickle response bytes.
        result = queue.Queue(maxsize=1)

        def send():
            try:
                with build_opener(_NoRedirect()).open(request, timeout=timeout) as stream:
                    body = stream.read(MAX_RESPONSE_BYTES + 1)
                if len(body) > MAX_RESPONSE_BYTES:
                    raise ProviderError("Gateway response exceeded 16 MiB.")
                # Bind the receipt to the actual bodies, excluding authentication headers.
                outcome = replace(_parse_reply(body, self.api_format),
                                  request_body_sha256=hashlib.sha256(request.data).hexdigest(),
                                  response_body_sha256=hashlib.sha256(body).hexdigest())
            except HTTPError as error:
                error.close()
                outcome = ProviderError(f"Gateway returned HTTP {error.code}.")
            except (URLError, OSError, http.client.HTTPException):
                outcome = ProviderError("Gateway transport failed. Check the endpoint and connectivity.")
            except ProviderError as error:
                outcome = error
            except Exception:
                outcome = ProviderError("Gateway request failed.")
            result.put(outcome)

        threading.Thread(target=send, daemon=True).start()
        try:
            outcome = result.get(timeout=timeout)
        except queue.Empty:
            raise ProviderError("Model request exceeded the wall-time allowance.") from None
        if isinstance(outcome, ProviderError):
            raise outcome
        return outcome


def concise_provider(provider):
    """Use DeepSeek's non-thinking mode for structured handoffs when the caller left reasoning automatic."""
    controls = {"thinking", "enable_thinking", "reasoning", "reasoning_effort"}
    if (not isinstance(provider, ChatProvider) or provider.provider != "deepseek"
            or controls.intersection(provider.options)):
        return None
    override = ({"reasoning": {"effort": "none"}} if provider.api_format == "responses"
                else {"thinking": {"type": "disabled"}})
    return replace(provider, options={**provider.options, **override})


def create_provider(provider: str, model: str, base_url: str | None = None,
                    key_env: str | None = None, *, api_format="chat", options=None) -> ChatProvider:
    provider = provider.lower()
    if provider == "gpt":
        provider = "openai"
    if provider not in PRESETS:
        raise ValueError(f"Unknown provider. Choose from {', '.join(PRESETS)}.")
    if not isinstance(model, str) or not model.strip() or any(c.isspace() for c in model):
        raise ValueError("Supply a model ID from your provider.")
    default_url, default_env = PRESETS[provider]
    env = default_env if key_env is None else key_env
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", env):
        raise ValueError("key_env must be an environment variable name.")
    url = _base_url(default_url if base_url is None else base_url)
    if api_format not in ("chat", "chat-stream", "responses"):
        raise ValueError("Unknown API format")
    options = {} if options is None else options
    # Keep untrusted request overrides and credentials out of experiment receipts.
    allowed = {"temperature", "top_p", "seed", "enable_thinking", "reasoning_effort", "reasoning",
               "thinking", "response_format"}
    if not isinstance(options, dict) or set(options) - allowed:
        raise ValueError("Unsupported provider options (allowed: " + ", ".join(sorted(allowed)) + ")")
    for name in ("temperature", "top_p"):
        if name in options and (type(options[name]) not in (float, int) or not math.isfinite(options[name])):
            raise ValueError(f"{name} must be a finite number")
    if "seed" in options and type(options["seed"]) is not int:
        raise ValueError("seed must be an integer")
    if "enable_thinking" in options and type(options["enable_thinking"]) is not bool:
        raise ValueError("enable_thinking must be boolean")
    efforts = {"none", "minimal", "low", "medium", "high", "xhigh", "max"}
    if "reasoning_effort" in options and options["reasoning_effort"] not in tuple(efforts):
        raise ValueError("Invalid reasoning_effort")
    if "reasoning" in options and options["reasoning"] not in [{"effort": e} for e in efforts]:
        raise ValueError("reasoning requires an effort field")
    if "thinking" in options and options["thinking"] not in ({"type": "enabled"}, {"type": "disabled"}):
        raise ValueError("thinking requires type enabled or disabled")
    if options.get("response_format") not in (None, {"type": "text"}, {"type": "json_object"}):
        raise ValueError("response_format requires type text, json_object or null")
    return ChatProvider(provider, model, url, env, api_format, options.copy())
