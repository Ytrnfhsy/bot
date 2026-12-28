"""Перемикання моделей: router llama-server (GET /models, POST /models/load), вибір у клієнті через WebSocket."""

from __future__ import annotations

import asyncio

import httpx
from fastapi.testclient import TestClient

from kru_agent.agent import Agent
from kru_agent.llm import OpenAICompatClient
from kru_agent.server import create_app

from .conftest import FakeLLM, text

CTX = {"qwen3.6-35b-a3b": 65536, "qwen4-35b-a3b": 32768}


class FakeRouter:
    """Скільки треба від llama-server у режимі router: /models, /models/load, /props?model=."""

    def __init__(self, loaded="qwen3.6-35b-a3b", router=True):
        self.status = {"qwen3.6-35b-a3b": "unloaded", "qwen4-35b-a3b": "unloaded"}
        self.status[loaded] = "loaded"
        self.router, self.loads, self.polls = router, [], 0

    def __call__(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if path == "/models" and self.router:
            self.polls += 1
            return httpx.Response(200, json={"data": [{"id": k, "status": {"value": v}} for k, v in self.status.items()]})
        if path in {"/models", "/v1/models"}:  # звичайний одномодельний сервер
            return httpx.Response(200, json={"data": [{"id": "qwen3.6-35b-a3b"}]})
        if path == "/models/load":
            import json

            name = json.loads(req.content)["model"]
            self.loads.append(name)
            self.status = {k: ("loading" if k == name else "unloaded") for k in self.status}
            return httpx.Response(200, json={"success": True})
        if path == "/props":
            m = req.url.params.get("model")
            return httpx.Response(200, json={"default_generation_settings": {"n_ctx": CTX[m]},
                                             "modalities": {"vision": m == "qwen3.6-35b-a3b"}})
        return httpx.Response(404)

    def settle(self):
        """Після першого опитування «завантаження» закінчується."""
        for k, v in self.status.items():
            if v == "loading" and self.polls > 1:
                self.status[k] = "loaded"


def _client(router: FakeRouter) -> OpenAICompatClient:
    c = OpenAICompatClient("http://llm:8085", "qwen3.6-35b-a3b")

    def handler(req):
        r = router(req)
        router.settle()
        return r

    c._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return c


def test_lists_router_models_and_single_server():
    async def run():
        info = await _client(FakeRouter()).available_models()
        assert info["switchable"] and {m["id"]: m["status"] for m in info["models"]} == {
            "qwen3.6-35b-a3b": "loaded", "qwen4-35b-a3b": "unloaded"}
        single = await _client(FakeRouter(router=False)).available_models()
        assert not single["switchable"] and [m["id"] for m in single["models"]] == ["qwen3.6-35b-a3b"]

    asyncio.run(run())


def test_props_ask_for_the_selected_model():
    async def run():
        c = _client(FakeRouter())
        assert await c.context_size() == 65536 and await c.supports_vision() is True
        c.model = "qwen4-35b-a3b"
        assert await c.context_size() == 32768 and await c.supports_vision() is False

    asyncio.run(run())


def test_agent_switch_model_resets_everything_model_bound(cfg, monkeypatch):
    async def fast_sleep(_):
        return None

    monkeypatch.setattr("kru_agent.llm.asyncio.sleep", fast_sleep)
    router = FakeRouter()

    async def run():
        agent = Agent(cfg, llm=_client(router))
        agent._ctx_size, agent.vision = 65536, True
        agent._ctx_by_session["owner:s"] = (10, 65536)
        states = []

        async def on_state(s):
            states.append(s)

        try:
            await agent.switch_model("qwen4-35b-a3b", on_state)
        finally:
            pass
        assert router.loads == ["qwen4-35b-a3b"] and states[-1] == "loaded"
        assert agent.llm.model == cfg.model == "qwen4-35b-a3b"
        assert agent._ctx_size == 32768 and not agent._ctx_by_session  # контекст нової моделі вже відомий
        assert agent.vision is False  # у Qwen4 немає mmproj — зір вимкнено
        assert (cfg.data_dir / "model.txt").read_text().strip() == "qwen4-35b-a3b"
        try:
            await agent.switch_model("не-існує")
            raise AssertionError("мало бути відхилено")
        except ValueError:
            pass
        # після перезапуску сервера — та сама модель
        assert Agent(cfg, llm=None).llm.model == "qwen4-35b-a3b"

    asyncio.run(run())


class SwitchLLM(FakeLLM):
    model = "a"

    def __init__(self):
        super().__init__([text("ok")])
        self.loaded = []

    async def available_models(self):
        return {"switchable": True, "models": [{"id": "a", "status": "loaded"}, {"id": "b", "status": "unloaded"}]}

    async def load_model(self, model, on_state=None):
        if model == "b":
            self.loaded.append(model)
        else:
            raise RuntimeError("не завантажилась")


def _ws_client(cfg):
    cfg.token = "secret"
    agent = Agent(cfg, llm=SwitchLLM())
    return TestClient(create_app(cfg, agent=agent)), agent


def test_ws_models_and_set_model(cfg):
    client, agent = _ws_client(cfg)
    with client, client.websocket_connect("/ws?token=secret") as ws:
        ws.receive_json()  # hello
        ws.send_json({"type": "models"})
        ev = ws.receive_json()
        assert ev["type"] == "models" and ev["current"] == "a" and ev["switchable"]
        ws.send_json({"type": "set_model", "model": "b"})
        assert ws.receive_json() == {"type": "model", "model": "b", "state": "loading"}
        ev = ws.receive_json()
        assert ev["state"] == "ready" and ev["model"] == "b" and agent.llm.model == "b"
        # помилка завантаження: лишаємось на поточній моделі
        ws.send_json({"type": "set_model", "model": "a"})
        ws.receive_json()  # loading
        ev = ws.receive_json()
        assert ev["state"] == "error" and "не завантажилась" in ev["message"] and ev["model"] == "b"
        ws.send_json({"type": "ping"})
        assert ws.receive_json()["type"] == "pong"


def test_history_budget_follows_model_context(cfg, monkeypatch):
    """У Qwen4 контекст менший → бюджет історії стискається; назад на велику модель — до значення користувача."""
    async def fast_sleep(_):
        return None

    monkeypatch.setattr("kru_agent.llm.asyncio.sleep", fast_sleep)
    cfg.max_history_chars = 117964  # під контекст 65536 (як ставить model.sh: CTX × 1.8)
    router = FakeRouter()

    async def run():
        agent = Agent(cfg, llm=_client(router))
        assert await agent.ensure_context() == 65536 and cfg.max_history_chars == 117964
        await agent.switch_model("qwen4-35b-a3b")
        assert agent._ctx_size == 32768 and cfg.max_history_chars == int(32768 * 1.8)
        await agent.switch_model("qwen3.6-35b-a3b")
        assert cfg.max_history_chars == 117964  # не більше, ніж дозволив користувач

    asyncio.run(run())


def test_pick_model_by_part_of_name():
    from kru_agent.agent import pick_model

    ids = ["qwen3.6-35b-a3b", "qwen4-35b-a3b"]
    assert pick_model("qwen4", ids) == ("qwen4-35b-a3b", "")
    assert pick_model("3.6", ids) == ("qwen3.6-35b-a3b", "")
    assert pick_model("QWEN4-35B-A3B", ids)[0] == "qwen4-35b-a3b"
    assert pick_model("35b", ids)[0] is None and "кількох" in pick_model("35b", ids)[1]
    assert pick_model("llama", ids)[0] is None and "Є:" in pick_model("llama", ids)[1]


def test_ws_slash_model_in_chat(cfg):
    """«/model» у чаті: список; «/model b» — перемикання (події model), поточну — лише повідомлення."""
    client, agent = _ws_client(cfg)
    with client, client.websocket_connect("/ws?token=secret") as ws:
        ws.receive_json()  # hello
        ws.send_json({"type": "task", "text": "/model"})
        ev = ws.receive_json()
        assert ev["type"] == "final" and "✅ a" in ev["text"] and "○ b" in ev["text"] and "/model" in ev["text"]
        ws.send_json({"type": "task", "text": "/model b"})
        assert ws.receive_json() == {"type": "model", "model": "b", "state": "loading"}
        assert ws.receive_json()["state"] == "ready" and agent.llm.model == "b"
        ws.send_json({"type": "task", "text": "/model b"})
        assert "уже обрана" in ws.receive_json()["text"]
        ws.send_json({"type": "task", "text": "/model xyz"})
        assert "Не знайшов" in ws.receive_json()["text"]


def test_loading_already_loaded_model_is_not_an_error(monkeypatch):
    """Модель, що вже в пам'яті, повторно не просимо: сервер відхиляє такий запит, а він і не потрібен."""
    async def fast_sleep(_):
        return None

    monkeypatch.setattr("kru_agent.llm.asyncio.sleep", fast_sleep)
    router = FakeRouter(loaded="qwen4-35b-a3b")

    async def run():
        c = _client(router)
        states = []

        async def on_state(st):
            states.append(st)

        await c.load_model("qwen4-35b-a3b", on_state)
        assert router.loads == [] and states == ["loaded"]  # POST /models/load не надсилався
        router.status["qwen4-35b-a3b"] = "loading"
        await c.load_model("qwen4-35b-a3b")  # вже вантажиться — лише чекаємо
        assert router.loads == []

    asyncio.run(run())


def test_reconcile_falls_back_when_saved_model_left_the_router_list(cfg):
    """У model.txt збережено qwen4, а router його більше не знає: Кру повертається на типову модель."""
    (cfg.data_dir / "model.txt").write_text("qwen4-35b-a3b\n")

    class OneModel(FakeRouter):
        def __init__(self):
            super().__init__()
            self.status = {"qwen3.6-35b-a3b": "unloaded"}  # Qwen4 з пресету зникла

    async def run():
        router = OneModel()
        agent = Agent(cfg, llm=None)
        agent.llm._client = httpx.AsyncClient(transport=httpx.MockTransport(router))
        assert agent.llm.model == "qwen4-35b-a3b"  # збережена
        await agent.reconcile_model()
        assert agent.llm.model == cfg.model == "qwen3.6-35b-a3b" and agent._ctx_size is None
        await agent.reconcile_model()  # ще раз — нічого не міняє
        assert agent.llm.model == "qwen3.6-35b-a3b"

    asyncio.run(run())


def test_reconcile_leaves_single_model_server_alone(cfg):
    """Звичайний llama-server без router: назва моделі в запиті ні на що не впливає — нічого не чіпаємо."""
    router = FakeRouter(router=False)

    async def run():
        agent = Agent(cfg, llm=_client(router))
        agent.llm.model = "my-own-name"
        await agent.reconcile_model()
        assert agent.llm.model == "my-own-name"

    asyncio.run(run())
