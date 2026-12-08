"""Project public progress from bounded native CLI frames."""
import json
import re
import unicodedata

from .agent_backend import (CREDENTIAL_PREFIX, PROGRESS_ACTIVITIES, PROGRESS_PREFIX, PROGRESS_TEST_COUNTS,
                            ROUTE_CREDENTIAL)
from .site_settings import VENDOR_NAME, public_model_name


PROGRESS_READ_BYTES = 64 * 1024
PUBLIC_MESSAGE_LENGTH = 240
MAX_CONTEXT_TOKENS = 2**31 - 1
SLUG = re.compile(r"[a-zA-Z][a-zA-Z0-9_.-]{0,63}")
SECRET_OR_PRIVATE = re.compile(
    r"(?i)://|[<>\x60]|(?<![A-Za-z0-9._-])(?:~?/[a-z0-9_]|[a-z]:\\)|"
    r"\b(?:\d{1,3}\.){3}\d{1,3}\b|[\w.+-]+@[\w.-]+\.[a-z]{2,}|"
    r"(?<![A-Za-z0-9_])(?:bearer|authorization|password|passwd|api[ _-]?key|secret|token|"
    r"credential|private[ _-]?key)(?![A-Za-z0-9_])|密码|密钥|令牌|凭据|私钥|"
    + CREDENTIAL_PREFIX + r"|[A-Za-z0-9_/+\-=.]{28,}"
)


def activity_fields(activity, passed=None, failed=None):
    if activity == "tests_result" and all(type(count) is int and 0 <= count <= 99_999 for count in (passed, failed)):
        return {"activity": activity, "passed": passed, "failed": failed}
    if isinstance(activity, str) and activity in PROGRESS_ACTIVITIES and passed is None and failed is None:
        return {"activity": activity}
    raise ValueError("invalid public activity")


def public_message(value):
    if not isinstance(value, str) or not 0 < len(value) <= PUBLIC_MESSAGE_LENGTH:
        return None
    if any(unicodedata.category(char).startswith("C") for char in value):
        return None
    text = value.strip()
    normalized = unicodedata.normalize("NFKC", text)
    if (not text or len(normalized) > PUBLIC_MESSAGE_LENGTH
            or any(unicodedata.category(char).startswith("C") for char in normalized)
            or SECRET_OR_PRIVATE.search(normalized)):
        return None
    return text


def public_route(fields):
    backend = fields.get("backend")
    context = fields.get("context")
    if (not isinstance(backend, str) or not SLUG.fullmatch(backend) or ROUTE_CREDENTIAL.search(backend)
            or context not in ("new", "resumed", "isolated")):
        return None
    route = {"backend": backend, "context": context}
    for key in ("provider", "profile", "effort", "selector_protocol"):
        value = fields.get(key)
        if isinstance(value, str) and SLUG.fullmatch(value) and not ROUTE_CREDENTIAL.search(value):
            route[key] = value
    for key in ("model", "selector"):
        if value := _public_model(fields.get(key)):
            route[key] = value
    vendor = fields.get("vendor")
    if isinstance(vendor, str) and VENDOR_NAME.fullmatch(vendor) and not ROUTE_CREDENTIAL.search(vendor):
        route["vendor"] = vendor
    return route


def _public_model(value):
    model = public_model_name(value)
    if model and len(model) <= 128 and not ROUTE_CREDENTIAL.search(model):
        return model
    return None


def public_context_usage(fields):
    count, window = fields.get("input_tokens"), fields.get("context_window")
    model = _public_model(fields.get("reported_model"))
    result = {}
    if type(count) is int and 0 < count <= MAX_CONTEXT_TOKENS:
        result["input_tokens"] = count
    if model:
        result["reported_model"] = model
    if not result:
        return None
    source = fields.get("window_source")
    if type(window) is int and 0 < window <= MAX_CONTEXT_TOKENS and source in ("configured", "cli"):
        result.update(context_window=window, window_source=source)
    return result


def _claude_assistant(event):
    message = event.get("message")
    if (event.get("type") == "assistant" and not event.get("parent_tool_use_id")
            and isinstance(message, dict) and message.get("model") != "<synthetic>"):
        return message
    return {}


def public_updates(event, adapter):
    if not isinstance(event, dict):
        return
    if adapter == "claude-code":
        content = _claude_assistant(event).get("content")
        if not isinstance(content, list):
            return
        texts = (part.get("text") for part in content if isinstance(part, dict) and part.get("type") == "text")
    elif adapter == "opencode" and event.get("type") == "text":
        part = event.get("part")
        texts = (part.get("text"),) if isinstance(part, dict) and part.get("synthetic") is not True else ()
    else:
        return
    for text in texts:
        if not isinstance(text, str):
            continue
        for line in text.splitlines():
            if not line.startswith(PROGRESS_PREFIX):
                continue
            update = line.removeprefix(PROGRESS_PREFIX).strip()
            if update in PROGRESS_ACTIVITIES:
                yield activity_fields(update)
            elif counts := PROGRESS_TEST_COUNTS.fullmatch(update):
                yield activity_fields("tests_result", int(counts[1]), int(counts[2]))
            elif update.startswith("message "):
                text = update.removeprefix("message ")
                activity, _, detail = text.partition(" ")
                fields = activity_fields(activity) if activity in PROGRESS_ACTIVITIES else {}
                if message := public_message(detail if fields else text):
                    yield {"stage": "agent_message", "message": message, **fields}


def _sum_input(values):
    if all(type(value) is int and value >= 0 for value in values):
        return sum(values)
    return None


class ProgressReader:
    def __init__(self, path, adapter, *, configured_window=None):
        self.path = path
        self.adapter = adapter
        self.configured_window = configured_window
        self.reset(0)

    def reset(self, offset):
        self.offset = offset
        self.tail = b""
        self.skip_line = False
        self.last_model = None
        self.last_input = None
        self.latest_usage = None

    def context_update(self, event):
        if not isinstance(event, dict):
            return None
        if self.adapter == "opencode" and event.get("type") == "step_finish":
            part = event.get("part")
            tokens = part.get("tokens") if isinstance(part, dict) else None
            cache = tokens.get("cache") if isinstance(tokens, dict) else None
            if isinstance(cache, dict):
                count = _sum_input((tokens.get("input"), cache.get("read"), cache.get("write")))
                return public_context_usage({"input_tokens": count, "context_window": self.configured_window,
                                             "window_source": "configured"})
        if self.adapter != "claude-code":
            return None
        assistant = _claude_assistant(event)
        usage = assistant.get("usage")
        model_name = _public_model(assistant.get("model"))
        if model_name and model_name != self.last_model:
            self.last_model = model_name
            self.last_input = None
        if isinstance(usage, dict):
            cache_read = usage.get("cache_read_input_tokens")
            cache_write = usage.get("cache_creation_input_tokens")
            count = _sum_input((usage.get("input_tokens"), 0 if cache_read is None else cache_read,
                                0 if cache_write is None else cache_write))
            if type(count) is int and 0 < count <= MAX_CONTEXT_TOKENS:
                self.last_input = count
                return public_context_usage({"input_tokens": count, "reported_model": model_name})
        if model_name:
            return public_context_usage({"input_tokens": self.last_input, "reported_model": model_name})
        if event.get("type") == "result" and not event.get("parent_tool_use_id") and self.last_model:
            usage = event.get("modelUsage")
            model = usage.get(self.last_model) if isinstance(usage, dict) else None
            if isinstance(model, dict):
                return public_context_usage({"input_tokens": self.last_input, "reported_model": self.last_model,
                                             "context_window": model.get("contextWindow"), "window_source": "cli"})
        return None

    def read(self):
        try:
            with self.path.open("rb") as stream:
                stream.seek(self.offset)
                new = stream.read(PROGRESS_READ_BYTES)
        except OSError:
            return
        self.offset += len(new)
        if self.skip_line:
            _, newline, new = new.partition(b"\n")
            if not newline:
                return
            self.skip_line = False
        lines = (self.tail + new).split(b"\n")
        self.tail = lines.pop()
        if len(self.tail) >= PROGRESS_READ_BYTES:
            self.tail = b""
            self.skip_line = True
        for line in lines:
            if len(line) >= PROGRESS_READ_BYTES or not line.startswith(b"{"):
                continue
            try:
                event = json.loads(line)
            except (UnicodeError, ValueError):
                continue
            yield from public_updates(event, self.adapter)
            if usage := self.context_update(event):
                self.latest_usage = usage

    def take_usage(self):
        usage, self.latest_usage = self.latest_usage, None
        return usage
