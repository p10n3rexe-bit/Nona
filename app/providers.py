import json
from dataclasses import dataclass
from datetime import datetime
from email.utils import parsedate_to_datetime

import httpx

from .catalog import PROVIDERS, ROUTES
from .db import now


class UpstreamError(Exception):
    def __init__(self, status, retry=0, scope=None):
        self.status = status
        self.retry = retry
        self.scope = scope
        super().__init__(f"HTTP {status}")


@dataclass
class Chunk:
    text: str = ""
    usage: dict | None = None
    finished: bool = False
    remaining: int | None = None


def retry_after(headers):
    header = headers.get("Retry-After")
    if not header:
        return 0
    try:
        return max(1, int(header))
    except ValueError:
        try:
            return max(1, int(parsedate_to_datetime(header).timestamp()) - now())
        except (ValueError, TypeError, OverflowError):
            return 0


def parse(payload):
    if not isinstance(payload, dict) or payload.get("error"):
        raise UpstreamError(502)
    choices = payload.get("choices") or []
    choice = choices[0] if choices else {}
    message = choice.get("delta") or choice.get("message") or {}
    text = message.get("content")
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        usage = None
    return Chunk(text if isinstance(text, str) else "", usage, bool(choice.get("finish_reason")))


class ChatCompletions:
    def __init__(self, client, provider):
        self.client = client
        self.provider = provider
        self.endpoint = PROVIDERS[provider][1]

    def get_capabilities(self, route):
        return route.spec()

    def get_limits(self, route):
        return route.rules.copy()

    @staticmethod
    def headers(key):
        return {"Authorization": f"Bearer {key}"}

    async def list_models(self, key):
        response = await self.client.get(f"{self.endpoint}/models", headers=self.headers(key))
        if response.status_code != 200:
            raise self.error(response)
        result = response.json()
        if not isinstance(result, dict) or not isinstance(result.get("data"), list):
            raise UpstreamError(502)
        return {item["id"] for item in result["data"] if isinstance(item, dict) and isinstance(item.get("id"), str)}

    async def validate_key(self, key):
        catalog = await self.list_models(key)
        return sorted({route.upstream for route in ROUTES.values() if route.provider == self.provider} & catalog)

    def body(self, route, messages, output, stream):
        params = {"model": route.upstream, "messages": messages, "stream": stream}
        if route.output_field and output:
            params[route.output_field] = output
        if stream and route.include_usage:
            params["stream_options"] = {"include_usage": True}
        return params

    def remaining(self, headers):
        return None

    def retry_delay(self, headers):
        return retry_after(headers)

    def error(self, response):
        return UpstreamError(response.status_code, self.retry_delay(response.headers))


    async def chat(self, key, route, messages, output):
        response = await self.client.post(
            f"{self.endpoint}/chat/completions", headers=self.headers(key),
            json=self.body(route, messages, output, False),
        )
        if response.status_code != 200:
            raise self.error(response)
        reply = parse(response.json())
        reply.remaining = self.remaining(response.headers)
        reply.finished = True
        return reply

    async def stream_chat(self, key, route, messages, output):
        async with self.client.stream(
            "POST", f"{self.endpoint}/chat/completions", headers=self.headers(key),
            json=self.body(route, messages, output, True),
        ) as response:
            if response.status_code != 200:
                raise self.error(response)
            if "text/event-stream" not in response.headers.get("content-type", ""):
                # A documented OpenAI JSON completion can arrive as one complete reply.
                if "application/json" not in response.headers.get("content-type", ""):
                    raise UpstreamError(502)
                data = bytearray()
                async for part in response.aiter_bytes():
                    data.extend(part)
                    if len(data) > 1024 * 1024:
                        raise UpstreamError(502)
                chunk = parse(json.loads(data))
                chunk.remaining = self.remaining(response.headers)
                chunk.finished = True
                yield chunk
                return
            yield Chunk(remaining=self.remaining(response.headers))
            lines = []
            size = 0
            async for line in response.aiter_lines():
                if line.startswith("data:"):
                    value = line[5:].lstrip(" ")
                    size += len(value)
                    if size > 1024 * 1024:
                        raise UpstreamError(502)
                    lines.append(value)
                elif not line and lines:
                    value = "\n".join(lines)
                    lines.clear()
                    size = 0
                    if value == "[DONE]":
                        yield Chunk(finished=True)
                        return
                    yield parse(json.loads(value))
            if lines:
                value = "\n".join(lines)
                yield Chunk(finished=True) if value == "[DONE]" else parse(json.loads(value))

    async def cancel(self):
        # The verified chat endpoints have no separate cancellation call.
        # Cancelling the owning task closes its HTTP response.
        return False


class AIHubMix(ChatCompletions):
    def body(self, route, messages, output, stream):
        # The Kimi Chat API requires reasoning_content for preceding assistant turns.
        # Supply visible history as quoted context while keeping the upstream call single-turn.
        if len(messages) > 2:
            history = []
            for message in messages[1:-1]:
                content = message["content"]
                if isinstance(content, list):
                    content = "\n".join(part["text"] for part in content if part["type"] == "text")
                history.append({"role": message["role"], "text": content})
            final = messages[-1]["content"]
            summary = "Предыдущие сообщения как контекст (JSON):\n" + json.dumps(history, ensure_ascii=False)
            prefix = summary + "\n\nТекущий запрос:\n"
            content = [{"type": "text", "text": prefix}, *final] if isinstance(final, list) else prefix + final
            messages = [messages[0], {"role": "user", "content": content}]
        return super().body(route, messages, output, stream)


class MillionSeek(ChatCompletions):
    def remaining(self, headers):
        value = headers.get("x-quota-remaining", "")
        return int(value) if value.isascii() and value.isdigit() else None


    def retry_delay(self, headers):
        delay = super().retry_delay(headers)
        if not delay and self.remaining(headers) == 0:
            try:
                delay = max(1, int(datetime.fromisoformat(headers["x-quota-reset"]).timestamp()) - now())
            except (KeyError, ValueError, OverflowError):
                return 0
        return delay


class Inferway(ChatCompletions):
    def retry_delay(self, headers):
        after = super().retry_delay(headers)
        if after:
            return after
        reset = headers.get("x-ratelimit-reset")
        if not reset:
            return 0
        try:
            timestamp = int(reset) if reset.isdigit() else int(datetime.fromisoformat(reset).timestamp())
            return max(1, timestamp - now())
        except (ValueError, OverflowError):
            return 0

    def error(self, response):
        scope = response.headers.get("x-ratelimit-scope", "").lower()
        return UpstreamError(response.status_code, self.retry_delay(response.headers),
                             "ip" if scope == "ip" or scope.startswith("ip_") else None)


class ProviderRegistry:
    def __init__(self, client):
        specific = {"million": MillionSeek, "hub": AIHubMix, "infer": Inferway}
        self.adapters = {
            provider: specific.get(provider, ChatCompletions)(client, provider) for provider in PROVIDERS
        }

    def __getitem__(self, provider):
        return self.adapters[provider]
