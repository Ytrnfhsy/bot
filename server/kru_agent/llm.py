"""Асинхронний клієнт Ollama /api/chat зі стрімінгом, tool calls та thinking."""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

import httpx

TokenCallback = Callable[[str, str], Awaitable[None]]  # (kind: "content"|"thinking", text)


class OllamaError(RuntimeError):
    pass


class LLMUnavailable(OllamaError):
    """Сервер моделі не відповідає: не запущений, перезапускається чи ще вантажить модель (HTTP 503)."""


class ToolsNotSupported(OllamaError):
    """Модель/шаблон не підтримує нативні tool calls."""


class VisionNotSupported(OllamaError):
    """Модель (або сервер без mmproj) не приймає зображення."""


def _is_vision_error(text: str) -> bool:
    t = text.lower()
    return ("image" in t or "mmproj" in t or "multimodal" in t or "vision" in t) and (
        "not support" in t or "unsupported" in t or "mmproj" in t or "does not" in t
    )


def _ollama_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """images: [{"mime", "data"}] → формат Ollama (список base64-рядків)."""
    out = []
    for m in messages:
        if m.get("images"):
            m = {**m, "images": [img["data"] for img in m["images"]]}
        out.append(m)
    return out


@dataclass
class ChatResult:
    content: str = ""
    thinking: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    stats: dict[str, Any] = field(default_factory=dict)

    def as_message(self) -> dict[str, Any]:
        msg: dict[str, Any] = {"role": "assistant", "content": self.content}
        if self.tool_calls:
            msg["tool_calls"] = self.tool_calls
        return msg


class OllamaClient:
    def __init__(
        self,
        base_url: str,
        model: str,
        *,
        num_ctx: int = 16384,
        temperature: float | None = None,
        keep_alive: str = "30m",
        think: bool | None = None,
        timeout: float = 600.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.options: dict[str, Any] = {"num_ctx": num_ctx}
        if temperature is not None:
            self.options["temperature"] = temperature
        self.keep_alive = keep_alive
        self.think = think
        self._client = httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=10.0))

    async def close(self) -> None:
        await self._client.aclose()

    async def list_models(self) -> list[str]:
        r = await self._client.get(f"{self.base_url}/api/tags")
        r.raise_for_status()
        return [m["name"] for m in r.json().get("models", [])]

    async def health(self) -> dict[str, Any]:
        try:
            models = await self.list_models()
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": str(e)}
        present = any(m == self.model or m.startswith(self.model + ":") for m in models)
        return {"ok": True, "model": self.model, "model_present": present}

    async def context_size(self) -> int | None:
        return int(self.options.get("num_ctx") or 0) or None

    async def available_models(self) -> dict[str, Any]:
        """Моделі, між якими можна перемикатись: в Ollama — усі завантажені (ollama pull)."""
        try:
            names = await self.list_models()
        except Exception:  # noqa: BLE001
            names = []
        return {"switchable": len(names) > 1, "router": False,
                "models": [{"id": n, "status": "unloaded"} for n in names]}

    async def load_model(self, model: str, on_state: Any = None) -> None:
        """Ollama вантажить модель сама, коли її вперше попросять."""
        return None

    async def supports_vision(self) -> bool | None:
        """True/False — чи бачить модель зображення (за /api/show → capabilities); None — невідомо."""
        r = await self._client.post(f"{self.base_url}/api/show", json={"model": self.model}, timeout=10)
        if r.status_code != 200:
            return None
        caps = r.json().get("capabilities")
        return "vision" in caps if isinstance(caps, list) else None

    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        on_token: TokenCallback | None = None,
        think: bool | None = None,
    ) -> ChatResult:
        """think — увімкнути/вимкнути міркування для цього запиту (None — як налаштовано на сервері моделі)."""
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": _ollama_messages(messages),
            "stream": True,
            "options": self.options,
            "keep_alive": self.keep_alive,
        }
        if tools:
            payload["tools"] = tools
        think = self.think if think is None else think
        if think is not None:
            payload["think"] = think

        try:
            return await self._stream(payload, on_token)
        except OllamaError as e:
            text = str(e).lower()
            if "think" in text and "support" in text and "think" in payload:
                # Модель не вміє thinking — вимикаємо і пробуємо ще раз.
                self.think = None
                payload.pop("think")
                return await self._stream(payload, on_token)
            if tools and "tools" in text and "support" in text:
                raise ToolsNotSupported(str(e)) from e
            if any(m.get("images") for m in messages) and _is_vision_error(text):
                raise VisionNotSupported(str(e)) from e
            raise

    async def _stream(self, payload: dict[str, Any], on_token: TokenCallback | None) -> ChatResult:
        result = ChatResult()
        try:
            async with self._client.stream("POST", f"{self.base_url}/api/chat", json=payload) as resp:
                if resp.status_code != 200:
                    body = (await resp.aread()).decode("utf-8", "replace")
                    try:
                        body = json.loads(body).get("error", body)
                    except ValueError:
                        pass
                    raise (LLMUnavailable if resp.status_code == 503 else OllamaError)(
                        f"Ollama HTTP {resp.status_code}: {body}")
                async for line in resp.aiter_lines():
                    if not line.strip():
                        continue
                    chunk = json.loads(line)
                    if "error" in chunk:
                        raise OllamaError(chunk["error"])
                    msg = chunk.get("message") or {}
                    if msg.get("thinking"):
                        result.thinking += msg["thinking"]
                        if on_token:
                            await on_token("thinking", msg["thinking"])
                    if msg.get("content"):
                        result.content += msg["content"]
                        if on_token:
                            await on_token("content", msg["content"])
                    if msg.get("tool_calls"):
                        result.tool_calls.extend(msg["tool_calls"])
                    if chunk.get("done"):
                        result.stats = {
                            k: chunk.get(k)
                            for k in ("total_duration", "prompt_eval_count", "eval_count")
                            if k in chunk
                        }
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            raise LLMUnavailable(f"Не вдалося підключитися до Ollama ({self.base_url}): {e}") from e
        except (httpx.RemoteProtocolError, httpx.ReadError) as e:  # сервер моделі перезапустився посеред відповіді
            raise LLMUnavailable(f"Ollama обірвав відповідь ({self.base_url}): {e!r}") from e
        return result


class OpenAICompatClient:
    """Клієнт OpenAI-сумісного API (llama-server з llama.cpp, vLLM, LM Studio…).

    Історія агента зберігається у форматі Ollama; тут вона конвертується у формат OpenAI.
    """

    def __init__(
        self,
        base_url: str,
        model: str,
        *,
        api_key: str = "",
        temperature: float | None = None,
        timeout: float = 600.0,
    ) -> None:
        base = base_url.rstrip("/")
        self.base_url = base if base.endswith("/v1") else base + "/v1"
        self.model = model
        self.temperature = temperature
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self._client = httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=10.0), headers=headers)

    async def close(self) -> None:
        await self._client.aclose()

    async def health(self) -> dict[str, Any]:
        try:
            r = await self._client.get(f"{self.base_url}/models")
            r.raise_for_status()
            models = [m.get("id", "") for m in r.json().get("data", [])]
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": str(e)}
        # llama-server обслуговує одну модель (id = --alias); запити з іншою назвою він теж приймає
        return {"ok": True, "model": self.model, "model_present": not models or self.model in models, "served": models}

    @property
    def _root(self) -> str:
        return self.base_url[: -len("/v1")] if self.base_url.endswith("/v1") else self.base_url

    async def available_models(self) -> dict[str, Any]:
        """llama-server у режимі router (--models-preset): GET /models → кожна модель із станом
        (loaded / loading / unloaded). Звичайний одномодельний сервер чи інший OpenAI-сумісний — лише поточна."""
        try:
            r = await self._client.get(f"{self._root}/models", timeout=10)
            items = r.json().get("data") if r.status_code == 200 else None
        except (httpx.HTTPError, ValueError, AttributeError):
            items = None
        models = []
        for m in items or []:
            if not isinstance(m, dict) or not m.get("id"):
                continue
            st = m.get("status")
            state = st.get("value") if isinstance(st, dict) else (st if isinstance(st, str) else "")
            if isinstance(st, dict) and st.get("failed"):
                state = "failed"
            models.append({"id": str(m["id"]), "status": state or "unloaded"})
        routed = bool(models) and all("status" in m for m in (items or []) if isinstance(m, dict))
        return {"switchable": routed and len(models) > 1, "router": routed,
                "models": models or [{"id": self.model, "status": "loaded"}]}

    async def load_model(self, model: str, on_state: Any = None, timeout: float = 900.0) -> None:
        """Router: POST /models/load і чекаємо, поки модель стане loaded (великі моделі вантажаться хвилину-дві).
        on_state(status) — для показу «завантажується…». Помилка завантаження → OllamaError."""
        cur = next((m for m in (await self.available_models())["models"] if m["id"] == model), None)
        if cur and cur["status"] == "loaded":  # уже в пам'яті: повторне завантаження сервер відхиляє, а воно й не потрібне
            if on_state:
                await on_state("loaded")
            return
        if not cur or cur["status"] != "loading":
            r = await self._client.post(f"{self._root}/models/load", json={"model": model}, timeout=30)
            if r.status_code >= 400:
                raise OllamaError(f"не вдалось завантажити {model}: HTTP {r.status_code} {r.text[:300]}")
        deadline = time.monotonic() + timeout
        last = ""
        while time.monotonic() < deadline:
            info = await self.available_models()
            cur = next((m for m in info["models"] if m["id"] == model), None)
            state = cur["status"] if cur else ""
            if state != last and on_state:
                last = state
                await on_state(state)
            if state == "loaded":
                return
            if state == "failed":
                raise OllamaError(f"{model} не завантажилась (дивись лог: docker logs qwen36)")
            await asyncio.sleep(2)
        raise OllamaError(f"{model} не завантажилась за {int(timeout)} с")

    async def context_size(self) -> int | None:
        """llama-server: GET /props → n_ctx (розмір контексту, -c); None — невідомо (інший OpenAI-сумісний сервер).
        У режимі router потрібен ?model=: у кожної моделі свій контекст."""
        root = self._root
        try:
            r = await self._client.get(f"{root}/props", params={"model": self.model}, timeout=10)
            props = r.json() if r.status_code == 200 else {}
        except (httpx.HTTPError, ValueError):
            return None
        n = (props.get("default_generation_settings") or {}).get("n_ctx") or props.get("n_ctx")
        return int(n) if isinstance(n, (int, float)) and n > 0 else None

    async def supports_vision(self) -> bool | None:
        """llama-server: GET /props → modalities.vision (є, якщо запущено з --mmproj); None — невідомо."""
        r = await self._client.get(f"{self._root}/props", params={"model": self.model}, timeout=10)
        if r.status_code != 200:
            return None
        modalities = r.json().get("modalities")
        return bool(modalities.get("vision")) if isinstance(modalities, dict) else None

    @staticmethod
    def convert_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        pending_ids: list[str] = []
        counter = 0
        for m in messages:
            role = m.get("role")
            if role == "assistant" and m.get("tool_calls"):
                calls = []
                pending_ids = []
                for tc in m["tool_calls"]:
                    fn = tc.get("function", {})
                    counter += 1
                    cid = tc.get("id") or f"call_{counter}"
                    pending_ids.append(cid)
                    args = fn.get("arguments", {})
                    calls.append({
                        "id": cid,
                        "type": "function",
                        "function": {
                            "name": fn.get("name", ""),
                            "arguments": args if isinstance(args, str) else json.dumps(args, ensure_ascii=False),
                        },
                    })
                out.append({"role": "assistant", "content": m.get("content") or "", "tool_calls": calls})
            elif role == "tool":
                cid = pending_ids.pop(0) if pending_ids else f"call_{counter}"
                out.append({"role": "tool", "tool_call_id": cid, "content": m.get("content", "")})
            elif m.get("images"):
                # спершу картинки, потім текст — так їх найкраще сприймають VL-моделі (Qwen-VL тощо)
                parts: list[dict[str, Any]] = [
                    {"type": "image_url", "image_url": {"url": f"data:{img['mime']};base64,{img['data']}"}}
                    for img in m["images"]
                ]
                parts.append({"type": "text", "text": m.get("content", "")})
                out.append({"role": role, "content": parts})
            else:
                out.append({"role": role, "content": m.get("content", "")})
        return out

    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        on_token: TokenCallback | None = None,
        think: bool | None = None,
    ) -> ChatResult:
        """think — увімкнути/вимкнути міркування для цього запиту (None — як налаштовано на сервері моделі)."""
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": self.convert_messages(messages),
            "stream": True,
        }
        if self.temperature is not None:
            payload["temperature"] = self.temperature
        if tools:
            payload["tools"] = tools
        if think is not None:  # Qwen3.x у llama-server: чат-шаблон вмикає/вимикає блок міркувань
            payload["chat_template_kwargs"] = {"enable_thinking": think}
        result = ChatResult()
        partial: dict[int, dict[str, Any]] = {}
        try:
            async with self._client.stream("POST", f"{self.base_url}/chat/completions", json=payload) as resp:
                if resp.status_code != 200:
                    body = (await resp.aread()).decode("utf-8", "replace")
                    if any(m.get("images") for m in messages) and _is_vision_error(body):
                        raise VisionNotSupported(body)
                    if tools and "tool" in body.lower():
                        raise ToolsNotSupported(body)
                    raise (LLMUnavailable if resp.status_code == 503 else OllamaError)(
                        f"LLM HTTP {resp.status_code}: {body[:500]}")
                async for line in resp.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        continue  # не break: даємо стріму закритися штатно
                    chunk = json.loads(data)
                    if "error" in chunk:
                        raise OllamaError(str(chunk["error"]))
                    for choice in chunk.get("choices", []):
                        delta = choice.get("delta") or {}
                        reasoning = delta.get("reasoning_content") or delta.get("reasoning")
                        if reasoning:
                            result.thinking += reasoning
                            if on_token:
                                await on_token("thinking", reasoning)
                        if delta.get("content"):
                            result.content += delta["content"]
                            if on_token:
                                await on_token("content", delta["content"])
                        for tc in delta.get("tool_calls") or []:
                            index = tc.get("index", len(partial))
                            slot = partial.setdefault(index, {"name": "", "arguments": ""})
                            fn = tc.get("function") or {}
                            slot["name"] += fn.get("name") or ""
                            slot["arguments"] += fn.get("arguments") or ""
                            if on_token and fn.get("arguments"):  # код, який модель саме пише (робот показує наживо)
                                await on_token("tool", json.dumps(
                                    {"index": index, "name": slot["name"], "delta": fn["arguments"]}, ensure_ascii=False))
                    if chunk.get("usage"):
                        result.stats = {**result.stats, **chunk["usage"]}
                    if chunk.get("timings"):  # llama-server: швидкість читання й генерації
                        result.stats["timings"] = chunk["timings"]
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            raise LLMUnavailable(f"Не вдалося підключитися до LLM ({self.base_url}): {e}") from e
        except (httpx.RemoteProtocolError, httpx.ReadError) as e:  # сервер моделі перезапустився посеред відповіді
            raise LLMUnavailable(f"LLM обірвав відповідь ({self.base_url}): {e!r}") from e
        for _, slot in sorted(partial.items()):
            try:
                args = json.loads(slot["arguments"]) if slot["arguments"].strip() else {}
            except ValueError:
                args = {}
            result.tool_calls.append({"function": {"name": slot["name"], "arguments": args}})
        return result


def create_llm(config: Any) -> "OllamaClient | OpenAICompatClient":
    if config.backend == "openai":
        return OpenAICompatClient(
            config.llm_url, config.model, api_key=config.api_key,
            temperature=config.temperature, timeout=config.request_timeout,
        )
    return OllamaClient(
        config.ollama_url, config.model, num_ctx=config.num_ctx, temperature=config.temperature,
        keep_alive=config.keep_alive, think=config.think, timeout=config.request_timeout,
    )
