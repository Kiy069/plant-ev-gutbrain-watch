"""Bounded OpenAI-compatible model client for the weekly paper-reading agent."""

from dataclasses import dataclass, field
from http.client import HTTPException
import json
from itertools import chain
import os
import re
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


DEFAULT_BASE_URL = "https://api.openai.com/v1"
READ_LIMIT = 4_000_000
HTTP_TIMEOUT = 120
STREAM_IDLE_TIMEOUT = 90
STREAM_WALL_TIMEOUT = 300
STREAM_TEXT_IDLE_GRACE = 60
STREAM_MAX_EXTENSION = 180
STREAM_READ_LIMIT = 16_000_000
API_PATHS = {"chat": "/chat/completions", "responses": "/responses"}


class ModelError(RuntimeError):
    """A safe-to-report model configuration, transport, or response error."""


class ModelConfigError(ModelError):
    """The model API has not been configured correctly."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Never forward the API key or article text to a redirected destination.
        return None


def _completion_endpoint(base_url, protocol):
    try:
        parts = urlsplit(base_url)
        valid_port = parts.port is None or 1 <= parts.port <= 65535
        valid = (
            parts.scheme == "https"
            and parts.hostname
            and parts.username is None
            and parts.password is None
            and not (parts.query or parts.fragment)
            and valid_port
            and base_url.isascii()
            and "\\" not in base_url
            and not any(character.isspace() for character in base_url)
        )
    except ValueError:
        valid = False
    if not valid:
        raise ModelConfigError("PLANTEV_LLM_BASE_URL 应为 HTTPS API 地址，不应含账号、密钥或查询参数。")
    path = parts.path.rstrip("/")
    suffix = API_PATHS[protocol]
    if not path.endswith(suffix):
        if any(path.endswith(other) for other in API_PATHS.values()):
            raise ModelConfigError("API 地址包含的路径与 PLANTEV_LLM_PROTOCOL 不匹配。")
        path += suffix
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def _parameter_error(raw):
    try:
        error = json.loads(raw).get("error", {})
        if isinstance(error, dict):
            return error.get("param"), str(error.get("code", "")).lower(), str(error.get("message", "")).lower()
    except (ValueError, AttributeError):
        pass
    return None, "", ""


def _rejected_parameter(raw, name):
    """Recognize a parameter-specific compatibility response without exposing it."""
    parameter, code, message = _parameter_error(raw)
    if parameter == name and code in {"unsupported_parameter", "unknown_parameter"}:
        return True
    if parameter not in (None, "", name) or code == "unsupported_value":
        return False
    if not re.search(rf"(?<![\w]){re.escape(name)}(?![\w])", message):
        return False
    return any(word in message for word in (
        "unsupported parameter", "unknown parameter", "unrecognized parameter",
        "unexpected parameter", "extra inputs are not permitted", "is not supported",
    ))


def _reply_text(raw):
    try:
        choice = json.loads(raw)["choices"][0]
        message = choice["message"]
        finish = choice.get("finish_reason")
        content = message.get("content")
    except (ValueError, TypeError, AttributeError, KeyError, IndexError):
        raise ModelError("模型 API 返回了无法解析的 Chat Completions 结果。") from None

    if finish == "length":
        raise ModelError("模型结果达到输出上限，请增加输出预算或缩小输入。")
    if message.get("refusal") or finish not in ("stop", None):
        raise ModelError("模型未完成所请求的文本生成。")
    if isinstance(content, list):
        content = "\n".join(
            part["text"] for part in content
            if isinstance(part, dict) and part.get("type") == "text"
            and isinstance(part.get("text"), str)
        )
    if not isinstance(content, str) or not content.strip():
        raise ModelError("模型 API 未返回可用正文。")
    return content.strip()


def _responses_text(raw, fallback=""):
    try:
        reply = raw if isinstance(raw, dict) else json.loads(raw)
        status = reply.get("status")
        details = reply.get("incomplete_details") or {}
        output = reply.get("output")
        if output is None and fallback:
            output = []
        if not isinstance(details, dict) or not isinstance(output, list):
            raise ValueError
    except (ValueError, AttributeError):
        raise ModelError("模型 API 返回了无法解析的 Responses 结果。") from None

    if status == "incomplete" and details.get("reason") == "max_output_tokens":
        raise ModelError("模型结果达到输出上限，请增加输出预算或缩小输入。")
    if status != "completed" or reply.get("error"):
        raise ModelError("模型未完成所请求的文本生成。")

    messages = []
    for item in output:
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        content = item.get("content")
        if not isinstance(content, list):
            raise ModelError("模型 API 返回了无法解析的 Responses 正文。")
        for part in content:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "refusal":
                raise ModelError("模型未完成所请求的文本生成。")
            if part.get("type") == "output_text" and isinstance(part.get("text"), str):
                messages.append(part["text"])
    text = "\n".join(messages).strip() or fallback.strip()
    if not text:
        raise ModelError("模型 API 未返回可用正文。")
    return text


def _read_chunks(response, current_deadline):
    size = 0
    # urllib wraps the TLS socket in HTTPResponse.fp, a buffered SocketIO.
    raw = getattr(getattr(response, "fp", None), "raw", None)
    sock = getattr(raw, "_sock", None)
    while True:
        deadline = current_deadline()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        if sock is not None and response.fp is not None:
            sock.settimeout(min(STREAM_IDLE_TIMEOUT, remaining))
        chunk = response.read1(8192)
        if time.monotonic() > deadline:
            raise TimeoutError
        if not chunk:
            return
        size += len(chunk)
        if size > STREAM_READ_LIMIT:
            raise ModelError("模型 API 的响应超出本工具的读取上限。")
        yield chunk


def _sse_events(chunks):
    pending = bytearray()
    fields = []
    name = ""
    for chunk in chunks:
        pending.extend(chunk)
        lines = pending.split(b"\n")
        pending = lines.pop()
        for line in lines:
            line = line.rstrip(b"\r")
            if not line:
                if fields:
                    yield name, b"\n".join(fields)
                name, fields = "", []
                continue
            key, _, value = line.partition(b":")
            if key == b"data":
                fields.append(value[1:] if value.startswith(b" ") else value)
            elif key == b"event":
                name = bytes(value).strip().decode("ascii", errors="replace")


def _streamed_responses_text(response, deadline):
    expires = deadline
    hard_limit = deadline + STREAM_MAX_EXTENSION
    chunks = _read_chunks(response, lambda: expires)
    first = next((chunk.lstrip() for chunk in chunks if chunk.strip()), b"")
    if first.startswith(b"{"):
        return _responses_text(b"".join(chain((first,), chunks)))

    deltas = {}
    for name, data in _sse_events(chain((first,), chunks)):
        if data.strip() == b"[DONE]":
            break
        try:
            event = json.loads(data)
            kind = event.get("type") or name
        except (ValueError, AttributeError):
            raise ModelError("模型 API 返回了无法解析的 Responses 流式事件。") from None

        if kind == "response.output_text.delta":
            delta = event.get("delta")
            index = (event.get("output_index", 0), event.get("content_index", 0))
            if isinstance(delta, str) and all(type(part) is int for part in index):
                deltas.setdefault(index, []).append(delta)
                if delta.strip():
                    expires = min(hard_limit, max(expires, time.monotonic() + STREAM_TEXT_IDLE_GRACE))
        elif kind == "response.completed":
            completed = event.get("response")
            if not isinstance(completed, dict):
                raise ModelError("模型 API 返回的流式完成事件缺少响应对象。")
            text = "\n".join("".join(parts) for _, parts in sorted(deltas.items()))
            return _responses_text(completed, text)
        elif kind == "response.incomplete":
            completed = event.get("response") or {}
            details = completed.get("incomplete_details") if isinstance(completed, dict) else None
            if isinstance(details, dict) and details.get("reason") == "max_output_tokens":
                raise ModelError("模型结果达到输出上限，请增加输出预算或缩小输入。")
            raise ModelError("模型未完成所请求的文本生成。")
        elif kind in {"error", "response.failed", "response.refusal.delta", "response.refusal.done"}:
            raise ModelError("模型未完成所请求的文本生成。")
    raise ModelError("模型 API 连接已结束，未收到完整的流式结果。")


def _http_error(status):
    if status in {401, 403}:
        return ModelError(f"模型 API 拒绝访问（HTTP {status}）。请检查密钥和该模型的访问权限。")
    if status == 404:
        return ModelError("模型 API 返回 HTTP 404。请核对 API 地址、准确模型 ID 和所选协议。")
    if status == 429:
        return ModelError("模型 API 返回 HTTP 429。请检查请求频率和账户额度。")
    if 300 <= status < 400:
        return ModelError("模型 API 返回重定向。请填写实际 HTTPS API 地址。")
    return ModelError(f"模型 API 请求失败（HTTP {status}）。")


@dataclass(frozen=True)
class ModelClient:
    endpoint: str
    model: str
    api_key: str = field(repr=False)
    reasoning_effort: str = ""
    protocol: str = "chat"

    @classmethod
    def from_environment(cls, environ=None):
        settings = os.environ if environ is None else environ
        key = settings.get("PLANTEV_LLM_API_KEY", "").strip()
        model = settings.get("PLANTEV_LLM_MODEL", "").strip()
        base_url = settings.get("PLANTEV_LLM_BASE_URL", "").strip() or DEFAULT_BASE_URL
        reasoning = settings.get("PLANTEV_LLM_REASONING_EFFORT", "").strip().lower()
        protocol = settings.get("PLANTEV_LLM_PROTOCOL", "").strip().lower() or "chat"

        if not key:
            raise ModelConfigError("未配置 GitHub Actions Secret PLANTEV_LLM_API_KEY。")
        if not key.isascii() or any(character.isspace() for character in key):
            raise ModelConfigError("PLANTEV_LLM_API_KEY 格式无效。")
        if not model:
            raise ModelConfigError("未配置 GitHub Actions Variable PLANTEV_LLM_MODEL。")
        if not re.fullmatch(r"[A-Za-z0-9_.:/+-]{1,200}", model):
            raise ModelConfigError("PLANTEV_LLM_MODEL 应使用 API 服务提供的准确模型 ID。")
        if reasoning not in {"", "none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"}:
            raise ModelConfigError("PLANTEV_LLM_REASONING_EFFORT 不是受支持的推理强度。")
        if protocol not in API_PATHS:
            raise ModelConfigError("PLANTEV_LLM_PROTOCOL 应为 chat 或 responses。")
        return cls(_completion_endpoint(base_url, protocol), model, key, reasoning, protocol)

    def _payload(self, system, user, max_tokens):
        if self.protocol == "responses":
            payload = {"model": self.model, "instructions": system, "input": user,
                       "max_output_tokens": max_tokens, "store": False}
            if self.reasoning_effort:
                payload["reasoning"] = {"effort": self.reasoning_effort}
            return payload

        payload = {
            "model": self.model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "max_completion_tokens": max_tokens,
        }
        if self.reasoning_effort:
            payload["reasoning_effort"] = self.reasoning_effort
        return payload

    def complete(self, system, user, max_tokens=12_000, *, stream=True):
        if type(max_tokens) is not int or not 1 <= max_tokens <= 128_000:
            raise ValueError("max_tokens must be in [1, 128000]")

        payload = self._payload(system, user, max_tokens)
        read_response = _responses_text if self.protocol == "responses" else _reply_text
        streaming = stream and self.protocol == "responses"
        if streaming:
            payload["stream"] = True
        opener = build_opener(NoRedirect())
        service_retried = False
        deadline = time.monotonic() + STREAM_WALL_TIMEOUT if streaming else None

        while True:
            request = Request(
                self.endpoint,
                data=json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8"),
                headers={
                    "Authorization": "Bearer " + self.api_key,
                    "Content-Type": "application/json",
                    "Accept": "text/event-stream" if streaming else "application/json",
                    "User-Agent": "plant-ev-literature-watch/1.0",
                },
                method="POST",
            )
            try:
                timeout = HTTP_TIMEOUT
                if streaming:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError
                    timeout = min(STREAM_IDLE_TIMEOUT, remaining)
                with opener.open(request, timeout=timeout) as response:
                    if streaming:
                        return _streamed_responses_text(response, deadline)
                    raw = response.read(READ_LIMIT + 1)
                if len(raw) > READ_LIMIT:
                    raise ModelError("模型 API 的响应超出本工具的读取上限。")
                return read_response(raw)
            except HTTPError as error:
                status = error.code
                retry_after = error.headers.get("Retry-After", "") if error.headers else ""
                unsupported = b""
                try:
                    if status in {400, 422}:
                        unsupported = error.read(32_768)
                except (OSError, HTTPException):
                    pass
                finally:
                    error.close()

                if "max_completion_tokens" in payload and _rejected_parameter(unsupported, "max_completion_tokens"):
                    payload["max_tokens"] = payload.pop("max_completion_tokens")
                    continue
                parameter, code, message = _parameter_error(unsupported)
                if self.reasoning_effort:
                    reasoning_parameters = ("reasoning", "reasoning.effort", "reasoning_effort")
                    if parameter in reasoning_parameters or re.search(r"\breasoning(?:[._ ]effort)?\b", message):
                        raise ModelError(
                            f"模型 API 拒绝推理强度 {self.reasoning_effort}。请核对该服务和模型支持的档位。"
                        ) from None
                if parameter == "model" or code in {"model_not_found", "invalid_model"}:
                    raise ModelError("模型 API 拒绝所选模型。请核对服务商模型列表中的准确 ID。") from None
                if status in {429, 502, 503, 504} and not service_retried:
                    service_retried = True
                    delay = min(int(retry_after), 15) if re.fullmatch(r"\d{1,5}", retry_after) else 3
                    time.sleep(delay)
                    continue
                raise _http_error(status) from None
            except TimeoutError:
                raise ModelError("模型 API 请求超时。") from None
            except (URLError, OSError, HTTPException):
                raise ModelError("模型 API 连接失败。请检查 GitHub Actions 到 API 服务的网络。") from None

    def check(self):
        self.complete("Respond with one short line of plain text.", "Reply with OK.", max_tokens=4096, stream=False)
