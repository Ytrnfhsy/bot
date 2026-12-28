"""Командний рядок: kru serve | chat | ask | health."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from typing import Any

from .config import Config

DIM, BOLD, CYAN, YELLOW, GREEN, RED, RESET = (
    ("\033[2m", "\033[1m", "\033[36m", "\033[33m", "\033[32m", "\033[31m", "\033[0m")
    if sys.stdout.isatty() and os.environ.get("NO_COLOR") is None
    else ("",) * 7
)

_current: asyncio.Task | None = None  # задача, яку скасовує Ctrl+C

HELP = (
    f"{DIM}Усі чати зберігаються автоматично. Команди: /new — новий чат, /chats — список чатів,\n"
    f"/search слова — пошук у чатах (за назвою й текстом розмов),\n"
    f"/open N — відкрити чат №N зі списку, /rename назва — перейменувати поточний, /delete N — видалити,\n"
    f"/export [файл.md] — експорт у Markdown, /get шлях — завантажити файл від агента в поточну теку,\n"
    f"/retry — виконати останню задачу заново (попередня відповідь прибирається),\n"
    f"/model [назва] — які є моделі й перемкнутись на іншу (наприклад /model qwen4),\n"
    f"/exit — вийти, Ctrl+C — скасувати поточну задачу{RESET}"
)


def new_session_id() -> str:
    return "cli-" + time.strftime("%Y%m%d-%H%M%S")


def parse_chat_command(text: str, printer: "Printer") -> tuple[dict[str, Any], str | None] | None:
    """/chats, /open, /rename, /delete, /export → (повідомлення протоколу, шлях для експорту).

    N — номер зі списку /chats або сам id чату.
    """
    cmd, _, arg = text.partition(" ")
    arg = arg.strip()

    def chat_id(ref: str) -> str:
        if ref.isdigit() and 1 <= int(ref) <= len(printer.listed):
            return printer.listed[int(ref) - 1]
        return ref

    if cmd == "/chats":
        return {"type": "chat_list"}, None
    if cmd == "/search" and arg:
        return {"type": "chat_search", "query": arg}, None
    if cmd in {"/open", "/delete"} and arg:
        return {"type": "chat_open" if cmd == "/open" else "chat_delete", "id": chat_id(arg)}, None
    if cmd in {"/rename", "/save"} and arg:
        return {"type": "chat_rename", "id": printer.session, "title": arg}, None
    if cmd == "/export":
        return {"type": "chat_export", "id": printer.session}, arg or None
    return None


def run_chat_command_locally(agent: Any, msg: dict[str, Any]) -> list[dict[str, Any]]:
    """Те саме, що робить сервер на chat_* повідомлення, але без мережі (для локального режиму)."""
    kind, cid = msg["type"], str(msg.get("id") or "")
    try:
        events: list[dict[str, Any]] = []
        if kind == "chat_rename":
            events.append({"type": "chat_renamed", **agent.rename_chat(cid, msg.get("title"))})
        elif kind == "chat_open":
            events.append({"type": "chat_opened", **agent.open_chat(cid)})
        elif kind == "chat_delete":
            agent.delete_chat(cid)
        elif kind == "chat_export":
            events.append({"type": "chat_export", **agent.export_chat(cid)})
        elif kind == "chat_search":
            events.append({"type": "chat_search", "query": msg["query"], "chats": agent.search_chats(msg["query"])})
        if kind in {"chat_list", "chat_delete"}:
            events.append({"type": "chat_list", "chats": agent.list_chats()})
        return events
    except ValueError as e:
        return [{"type": "chat_error", "message": str(e)}]


class Printer:
    """Друкує події агента в термінал."""

    def __init__(self, show_thinking: bool, session: str) -> None:
        self.session = session  # поточний чат
        self.listed: list[str] = []  # id чатів з останнього /chats (для /open N)
        self.export_path: str | None = None  # куди записати наступний chat_export
        self.workspace = None  # локальний режим: тека агента (файли від нього вже на цьому ПК)
        self.show_thinking = show_thinking
        self.streaming = False
        self.in_thinking = False

    def _end_stream(self) -> None:
        if self.streaming or self.in_thinking:
            print(RESET)
            self.streaming = self.in_thinking = False

    def __call__(self, ev: dict[str, Any]) -> None:
        t = ev.get("type")
        if t == "thinking" and self.show_thinking:
            if not self.in_thinking:
                print(f"{DIM}💭 ", end="")
                self.in_thinking = True
            print(ev["text"], end="", flush=True)
        elif t == "token":
            if self.in_thinking:
                self._end_stream()
            if not self.streaming:
                print(f"{CYAN}", end="")
                self.streaming = True
            print(ev["text"], end="", flush=True)
        elif t == "status" and ev.get("state") == "summarizing":
            self._end_stream()
            print(f"{DIM}🗜 Стискаю довгу розмову в підсумок…{RESET}")
        elif t == "models":
            cur = ev.get("current")
            rows = [f"{'✅' if m['id'] == cur else '○'} {m['id']}" + (f" — {m['status']}" if m.get("status") else "")
                    for m in ev.get("models", [])]
            hint = "/model <назва> — перемкнутись" if ev.get("switchable") else "перемикання недоступне"
            print(f"{DIM}Моделі:\n" + "\n".join(rows) + f"\n{hint}{RESET}")
        elif t == "model":
            note = {"loading": "🔄 завантажую…", "ready": "✅ готова", "error": f"⚠ {ev.get('message', 'помилка')}"}
            print(f"{DIM}Модель {ev.get('model', '')}: {note.get(ev.get('state'), ev.get('state'))}{RESET}")
        elif t == "plan":
            self._end_stream()
            marks = {"pending": "☐", "in_progress": "⏳", "done": "✅", "skipped": "➖"}
            for i, step in enumerate(ev.get("steps", []), 1):
                print(f"{DIM}   {marks.get(step.get('status'), '☐')} {i}. {step.get('title')}{RESET}")
        elif t == "progress":
            self._end_stream()
            print(f"{DIM}   … {ev.get('text', '')}{RESET}")
        elif t == "tool_call" and ev.get("name") == "remember":
            self._end_stream()
            print(f"{GREEN}🧠 Запам'ятав:{RESET} {ev.get('args', {}).get('content', '')}")
        elif t == "tool_call":
            self._end_stream()
            if ev.get("name") in {"update_plan", "mark_step"}:
                return  # сам план друкується подією plan
            args = json.dumps(ev.get("args", {}), ensure_ascii=False)
            lead = "   ↳ " if ev.get("sub") else ""  # дія субагента
            print(f"{lead}{YELLOW}🔧 {ev['name']}{RESET} {DIM}{args[:200]}{RESET}")
        elif t == "tool_result":
            mark = f"{GREEN}✓" if ev.get("ok") else f"{RED}✗"
            preview = " ".join(str(ev.get("preview", "")).split())[:160]
            print(f"   {mark}{RESET} {DIM}{preview}{RESET}")
        elif t == "final":
            was_streaming = self.streaming
            self._end_stream()
            if not was_streaming:
                print(f"\n{BOLD}🤖{RESET} {ev['text']}\n")
            else:
                print()
        elif t == "error":
            self._end_stream()
            print(f"{RED}Помилка: {ev['message']}{RESET}")
        elif t == "hello":
            eye = {True: " · 👁 зір увімкнено", False: " · без зору"}.get(ev.get("vision"), "")
            who = f" · користувач {ev['user']}" if ev.get("user") else ""
            print(f"{DIM}Підключено. Модель: {ev.get('model')}{eye}{who}{RESET}")
        elif t == "vision":
            if ev.get("state") == "attached":
                print(f"{DIM}👁 зображення: {', '.join(ev.get('images', []))}{RESET}")
            else:
                print(f"{YELLOW}⚠ Модель зараз не бачить зображень: {ev.get('reason', '')}{RESET}")
        elif t == "file":
            self._end_stream()
            from .tools.files import human_size

            where = (f"{self.workspace / ev['path']}" if self.workspace is not None
                     else f"завантажити: /get {ev['path']}")
            print(f"{GREEN}📎 Файл: {ev['name']}{RESET} {DIM}({human_size(ev.get('size', 0))}) — {where}{RESET}")
        elif t == "file_data":
            import base64

            name = os.path.basename(str(ev["name"]).replace("\\", "/")) or "file"
            stem, ext = os.path.splitext(name)
            path, n = name, 1
            while os.path.exists(path):
                n += 1
                path = f"{stem} ({n}){ext}"
            with open(path, "wb") as f:
                f.write(base64.b64decode(ev["data"]))
            print(f"{GREEN}⬇ Збережено: {os.path.abspath(path)}{RESET}")
        elif t == "file_error":
            print(f"{YELLOW}Не вдалося завантажити {ev.get('path')}: {ev.get('message')}{RESET}")
        elif t == "chat_renamed":
            print(f"{GREEN}✏️ Назва: «{ev['title']}»{RESET}")
        elif t == "chat_list":
            self.listed = [c["id"] for c in ev["chats"]]
            if not ev["chats"]:
                print(f"{DIM}Чатів ще немає{RESET}")
            for n, c in enumerate(ev["chats"], 1):
                when = time.strftime("%Y-%m-%d %H:%M", time.localtime(c["updated_at"]))
                mark = " ◀ поточний" if c["id"] == self.session else ""
                print(f"  {BOLD}{n}.{RESET} {c['title']} {DIM}· {c['count']} повідомл. · {when}{mark}{RESET}")
        elif t == "chat_search":
            self.listed = [c["id"] for c in ev["chats"]]
            if not ev["chats"]:
                print(f"{DIM}Нічого не знайдено за «{ev['query']}»{RESET}")
            for n, c in enumerate(ev["chats"], 1):
                when = time.strftime("%Y-%m-%d %H:%M", time.localtime(c["updated_at"]))
                print(f"  {BOLD}{n}.{RESET} {c['title']} {DIM}· {when}{RESET}")
                if c.get("snippet"):
                    print(f"     {DIM}{c['snippet']}{RESET}")
            if ev["chats"]:
                print(f"{DIM}Відкрити: /open N{RESET}")
        elif t == "chat_opened":
            self.session = ev["id"]
            print(f"{GREEN}📂 Відкрито «{ev['title']}» — можна продовжувати розмову{RESET}")
            for item in ev["transcript"][-6:]:
                who = {"user": "ти", "assistant": "🤖"}.get(item["role"], "  ")
                print(f"{DIM}{who}: {' '.join(item['text'].split())[:150]}{RESET}")
        elif t == "chat_export":
            path = self.export_path or f"{ev['title'][:40].strip() or 'chat'}.md".replace("/", "_")
            self.export_path = None
            with open(path, "w", encoding="utf-8") as f:
                f.write(ev["markdown"])
            print(f"{GREEN}📤 Експортовано у {os.path.abspath(path)}{RESET}")
        elif t == "chat_error":
            print(f"{YELLOW}{ev['message']}{RESET}")


def ask_yes_no(summary: str) -> bool:
    print(f"\n{YELLOW}⚠ Агент хоче виконати дію:{RESET}\n{summary}\n")
    try:
        answer = input(f"{BOLD}Дозволити? [y/N]: {RESET}").strip().lower()
    except EOFError:
        return False
    return answer in {"y", "yes", "т", "так", "д"}


# ---------------- локальний режим ----------------
async def _local_chat(cfg: Config, args: argparse.Namespace, once: str | None) -> None:
    from .agent import Agent

    agent = Agent(cfg)
    printer = Printer(args.thinking, args.session or new_session_id())
    printer.workspace = cfg.workspace

    async def emit(ev: dict[str, Any]) -> None:
        printer(ev)

    async def confirm(tool: str, summary: str, _args: dict[str, Any]) -> bool:
        printer._end_stream()
        return await asyncio.to_thread(ask_yes_no, summary)

    health = await agent.llm.health()
    if not health.get("ok"):
        print(f"{RED}LLM-сервер недоступний: {health.get('error')}{RESET}")
    elif not health.get("model_present"):
        hint = "перевір --alias у llama-server" if cfg.backend == "openai" else f"виконай: ollama pull {cfg.model}"
        print(f"{YELLOW}Модель {cfg.model} не знайдено — {hint}{RESET}")

    try:
        if once:
            await agent.run(printer.session, once, emit, confirm, think=False if args.no_think else None)
            return
        print(f"{BOLD}Kru{RESET} — модель {cfg.model}, workspace {cfg.workspace}\n{HELP}")
        while True:
            try:
                text = (await asyncio.to_thread(input, f"{BOLD}ти › {RESET}")).strip()
            except EOFError:
                break
            if not text:
                continue
            if text in {"/exit", "/quit"}:
                break
            if text in {"/new", "/reset"}:
                printer.session = new_session_id()
                print(f"{DIM}Новий чат (попередній збережено){RESET}")
                continue
            if text.split(None, 1)[:1] == ["/model"]:
                arg = text.split(None, 1)[1] if " " in text else ""
                print(f"{DIM}{await agent.model_command(arg)}{RESET}")
                continue
            if parsed := parse_chat_command(text, printer):
                msg, printer.export_path = parsed
                for ev in run_chat_command_locally(agent, msg):
                    printer(ev)
                continue
            global _current
            retry = text == "/retry"
            _current = asyncio.create_task(agent.run(printer.session, "" if retry else text, emit, confirm,
                                                     think=False if args.no_think else None, retry=retry))
            try:
                await asyncio.wait({_current})
                _current.result()
            except asyncio.CancelledError:
                print(f"\n{DIM}⏹ скасовано{RESET}")
            except ValueError as e:  # /retry у порожньому чаті
                print(f"{YELLOW}{e}{RESET}")
            except Exception as e:  # noqa: BLE001
                print(f"{RED}Помилка: {e}{RESET}")
    finally:
        await agent.close()


# ---------------- віддалений режим ----------------
async def _remote_chat(url: str, token: str, args: argparse.Namespace, once: str | None) -> None:
    import websockets

    try:
        await _remote_session(url, token, args, once)
    except websockets.ConnectionClosed as e:
        code = e.rcvd.code if e.rcvd else None
        reason = "невірний токен (перевір --token / KRU_TOKEN)" if code == 4401 else f"з'єднання закрито ({e})"
        print(f"{RED}Сервер відхилив підключення: {reason}{RESET}")
    except websockets.InvalidStatus as e:
        hint = " — адреса має закінчуватися на /ws" if e.response.status_code in (403, 404) else ""
        print(f"{RED}Сервер відповів HTTP {e.response.status_code}{hint}{RESET}")
    except (OSError, asyncio.TimeoutError, websockets.InvalidURI, websockets.InvalidHandshake) as e:
        print(f"{RED}Не вдалося підключитися до {url}: {e or type(e).__name__}{RESET}")


async def _remote_session(url: str, token: str, args: argparse.Namespace, once: str | None) -> None:
    import websockets

    if "://" not in url:
        url = "ws://" + url
    if url.rstrip("/").count("/") == 2:  # ws://host:port без шляху
        url = url.rstrip("/") + "/ws"
    if token:
        url += ("&" if "?" in url else "?") + f"token={token}"
    printer = Printer(args.thinking, args.session or new_session_id())
    async with websockets.connect(url, max_size=None, ping_interval=20, open_timeout=15) as ws:
        done = asyncio.Event()
        # перше повідомлення — hello; при невірному токені сервер тут закриє з'єднання (4401)
        printer(json.loads(await asyncio.wait_for(ws.recv(), 15)))

        async def reader() -> None:
            try:
                async for raw in ws:
                    ev = json.loads(raw)
                    if ev.get("type") == "confirm_request":
                        printer._end_stream()
                        ok = await asyncio.to_thread(ask_yes_no, ev["summary"])
                        await ws.send(json.dumps({"type": "confirm_response", "id": ev["id"], "approved": ok}))
                        continue
                    printer(ev)
                    if ev.get("type") == "status" and ev.get("state") == "idle":
                        done.set()
                    elif ev.get("type") == "error":
                        done.set()
            finally:
                done.set()  # з'єднання обірвалось — не чекаємо вічно

        reader_task = asyncio.create_task(reader())
        try:
            async def run_one(text: str) -> None:
                global _current
                done.clear()
                from .timezones import local_tz_name

                task = {"type": "task", "text": text, "session_id": printer.session, "tz": local_tz_name()}
                if text == "/retry":
                    task.update(text="", retry=True)
                if args.no_think:
                    task["think"] = False
                await ws.send(json.dumps(task))
                _current = asyncio.create_task(done.wait())
                await asyncio.wait({_current})
                if _current.cancelled():
                    await ws.send(json.dumps({"type": "cancel"}))
                    raise asyncio.CancelledError
                if reader_task.done():
                    reader_task.result()  # прокидаємо ConnectionClosed нагору
                    raise websockets.ConnectionClosedError(None, None)

            if once:
                await run_one(once)
                return
            print(f"{BOLD}Kru{RESET} (віддалено: {url.split('?')[0]})\n{HELP}")
            while True:
                try:
                    text = (await asyncio.to_thread(input, f"{BOLD}ти › {RESET}")).strip()
                except EOFError:
                    break
                if not text:
                    continue
                if text in {"/exit", "/quit"}:
                    break
                if text in {"/new", "/reset"}:
                    printer.session = new_session_id()
                    print(f"{DIM}Новий чат (попередній збережено){RESET}")
                    continue
                if text.split(None, 1)[:1] == ["/model"]:
                    await ws.send(json.dumps({"type": "task", "text": text, "session_id": printer.session}))
                    await asyncio.sleep(0.3)  # відповідь і події model надрукує reader
                    continue
                if text.startswith("/get "):
                    await ws.send(json.dumps({"type": "file_get", "id": "cli", "path": text[5:].strip()}))
                    await asyncio.sleep(1.0)  # файл збереже reader
                    continue
                if parsed := parse_chat_command(text, printer):
                    msg, printer.export_path = parsed
                    await ws.send(json.dumps(msg, ensure_ascii=False))
                    await asyncio.sleep(0.3)  # відповідь надрукує reader
                    continue
                try:
                    await run_one(text)
                except asyncio.CancelledError:
                    print(f"\n{DIM}⏹ скасовано{RESET}")
        finally:
            reader_task.cancel()


def _run_interruptible(coro_factory) -> None:
    """Запускає REPL так, щоб Ctrl+C скасовував поточну задачу, а не весь процес."""
    loop = asyncio.new_event_loop()
    main = loop.create_task(coro_factory())

    import signal

    def on_sigint() -> None:
        if _current is not None and not _current.done():
            _current.cancel()
        else:
            print()
            main.cancel()

    try:
        loop.add_signal_handler(signal.SIGINT, on_sigint)
    except (NotImplementedError, RuntimeError):
        pass
    try:
        loop.run_until_complete(main)
    except asyncio.CancelledError:
        pass
    finally:
        loop.close()


def _user_command(cfg: Config, args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    from .users import OWNER, UserStore

    store = UserStore(cfg)
    if args.user_cmd == "add":
        try:
            token = store.add(args.name, "admin" if args.admin else "user")
        except ValueError as e:
            raise SystemExit(f"{RED}{e}{RESET}") from None
        name = args.name.strip().lower()
        print(f"{GREEN}Користувач {name} готовий ({'admin' if args.admin else 'user'}).{RESET}")
        print(f"Токен (показується лише зараз — збережи його):\n\n  {BOLD}{token}{RESET}\n")
        print(f"{DIM}Вкажи його в налаштуваннях робота (поле «Токен») на будь-якому ПК користувача.{RESET}")
        if not cfg.token:
            print(f"{YELLOW}KRU_TOKEN не задано: тепер без токена сервер не пускає. "
                  f"Власнику ({OWNER}) задай KRU_TOKEN або створи собі користувача з --admin.{RESET}")
    elif args.user_cmd == "list":
        if cfg.token:
            print(f"  {BOLD}{OWNER}{RESET} · admin · токен із KRU_TOKEN")
        for u in store.list():
            when = time.strftime("%Y-%m-%d", time.localtime(u.get("created_at", 0)))
            print(f"  {BOLD}{u['name']}{RESET} · {u.get('role', 'user')} · з {when}")
        if not cfg.token and not store.list():
            print(f"{DIM}Користувачів немає — сервер працює для одного власника без токена.{RESET}")
    elif args.user_cmd == "revoke":
        ok = store.revoke(args.name)
        print(f"{GREEN}Користувача {args.name} видалено{RESET}" if ok else f"{YELLOW}Немає користувача {args.name}{RESET}")
        if ok:
            print(f"{DIM}Його чати й пам'ять лишаються в базі; тека — {cfg.users_workspace / args.name}{RESET}")
    else:
        parser.print_help()


async def _telegram_link(cfg: Config, owner: str, wait: int = 600) -> str:
    """Одноразовий код прив'язки: користувач надсилає боту «/link КОД».

    Якщо сервер уже слухає бота, повідомлення обробить він, а тут лише чекаємо, поки прив'язка з'явиться в базі;
    якщо ні — слухаємо бота самі.
    """
    from .storage import Storage
    from .telegram import TelegramBot, TelegramError
    from .telegram_bot import new_code

    storage = Storage(cfg.db_path)
    bot = TelegramBot(cfg.telegram_bot_token)
    me = await bot.me()
    code = new_code()
    before = storage.telegram_chat(owner)
    storage.add_telegram_code(owner, code, ttl=wait)
    print(f"Відкрий бота @{me.get('username')} у Telegram і надішли йому:\n\n    {BOLD}/link {code}{RESET}\n\n"
          f"(код діє {wait // 60} хв і спрацює один раз)")
    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait
    offset, server_listens = None, False
    while loop.time() < deadline:
        chat = storage.telegram_chat(owner)
        if chat and chat != before:
            print(f"{GREEN}Прив'язано: chat_id {chat} → користувач {owner}{RESET}")
            return chat
        if server_listens:
            await asyncio.sleep(2)
            continue
        try:
            updates = await bot.updates(offset, timeout=20)
        except TelegramError as e:
            if "conflict" in str(e).lower():  # сервер уже слухає бота — він і прив'яже
                server_listens = True
                continue
            raise
        for upd in updates:
            offset = upd["update_id"] + 1
            msg = upd.get("message") or {}
            text = (msg.get("text") or "").strip()
            chat_id = str((msg.get("chat") or {}).get("id", ""))
            if chat_id and text.split()[-1:] == [code] and storage.use_telegram_code(code) == owner:
                storage.set_telegram_chat(owner, chat_id)
                await bot.send(chat_id, f"✅ {cfg.agent_name} підключено для «{owner}»!")
    raise SystemExit("Не дочекався коду. Спробуй ще раз: kru telegram link")


def _telegram_command(cfg: Config, args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    from .storage import Storage
    from .telegram import TelegramBot, TelegramError

    owner = args.user or "owner"
    try:
        if args.telegram_cmd == "link":
            asyncio.run(_telegram_link(cfg, owner))
        elif args.telegram_cmd == "test":
            bot = TelegramBot(cfg.telegram_bot_token)  # спершу — чи є токен бота
            chat = Storage(cfg.db_path).telegram_chat(owner) or (cfg.telegram_chat_id if owner == "owner" else None)
            if not chat:
                raise SystemExit(f"Чат не прив'язано. Спершу: kru telegram link{'' if owner == 'owner' else ' --user ' + owner}")
            asyncio.run(bot.send(chat, f"👋 Перевірка: {cfg.agent_name} на зв'язку."))
            print(f"{GREEN}Надіслано.{RESET}")
        else:
            parser.print_help()
    except TelegramError as e:
        raise SystemExit(str(e)) from e


def _skill_command(cfg: Config, args, parser) -> None:
    """kru skill list | show | add | remove — навички (skills.py) власника чи --user."""
    import shutil
    from pathlib import Path

    from . import skills as sk
    from .users import OWNER, User, workspace_for

    ws = workspace_for(cfg, User(args.user or OWNER, "user"))
    found = sk.all_skills(ws)
    if args.skill_cmd == "list":
        if not found:
            print("Навичок ще немає. Додати: kru skill add <тека або SKILL.md>")
        for s in found.values():
            print(f"{BOLD}{s.name}{RESET}{' (вбудована)' if s.builtin else ''} — {s.description}")
    elif args.skill_cmd == "show":
        s = found.get(args.name)
        if s is None:
            raise SystemExit(f"Навички {args.name!r} немає")
        print(f"{s.path}\n\n{s.description}\n\n{s.body}")
        if s.files():
            print(f"\nФайли: {', '.join(s.files())}")
    elif args.skill_cmd == "add":
        src = Path(args.path).expanduser()
        folder = src if src.is_dir() else src.parent
        text = (folder / sk.SKILL_FILE if src.is_dir() else src).read_text("utf-8")
        meta, body = sk.parse(text)
        name = (args.name or meta.get("name") or folder.name).lower()
        if not sk.NAME_RE.match(name) or not body:
            raise SystemExit("Потрібні назва латиницею (name: … у SKILL.md чи --name) і текст інструкції")
        target = sk.user_dir(ws) / name
        if target.exists():
            shutil.rmtree(target)
        if src.is_dir():
            shutil.copytree(src, target, ignore=shutil.ignore_patterns(".*", "__pycache__"))
        target.mkdir(parents=True, exist_ok=True)
        (target / sk.SKILL_FILE).write_text(sk.render(name, meta.get("description", ""), body), "utf-8")
        print(f"✅ Навичка «{name}» додана: {target}")
    elif args.skill_cmd == "remove":
        s = found.get(args.name)
        if s is None or s.builtin:
            raise SystemExit(f"Своєї навички {args.name!r} немає" + (" (вбудовану не видалити)" if s else ""))
        shutil.rmtree(s.path)
        print(f"Навичку «{args.name}» видалено")
    else:
        parser.print_help()


def _wakeword_command(cfg: Config, args, parser) -> None:
    """kru wakeword train|status — своя фраза-активатор для режиму «завжди слухаю» (робот, wakeword.py)."""
    from . import wakeword

    if args.wake_cmd == "train":
        print(f"Навчаю фразу «{args.phrase}» — це займе 10–40 хвилин (найдовше — озвучення прикладів).")
        try:
            meta = wakeword.train(cfg, args.phrase, quick=args.quick, extra=not args.no_extra)
        except ImportError as e:
            raise SystemExit(f"❌ Бракує {e.name} — спершу: deploy/voice.sh install") from e
        except (RuntimeError, OSError) as e:
            raise SystemExit(f"❌ {e}") from e
        print(f"{GREEN}Готово:{RESET} «{meta['phrase']}», поріг {meta['threshold']}, на перевірочних прикладах "
              f"впізнано {meta['recall']:.0%}, хибних спрацювань {meta['false_alarms']:.2%} "
              f"({meta['seconds'] // 60} хв).")
        print("У роботі: Налаштування → «Хто шукає «Кру»» → «цей ПК — своя фраза». Модель робот забере сам.")
    elif args.wake_cmd == "status":
        meta = wakeword.info(cfg)
        if not meta:
            print("Фразу ще не навчено: kru wakeword train")
            return
        print(json.dumps(meta, ensure_ascii=False, indent=1))
    else:
        parser.print_help()


def _ssh_command(cfg: Config, args, parser) -> None:
    """kru ssh add|list|test|remove|forget|key — машини, до яких агент має SSH-доступ."""
    import shutil
    import subprocess

    from . import ssh

    try:
        if args.ssh_cmd == "add":
            pub = ssh.ensure_key(cfg)
            host = ssh.add_host(cfg, args.name, args.target, args.port, confirm=args.confirm, note=args.note or "")
            print(f"✅ Машину додано: {host.describe()}")
            if _ssh_ok(cfg, host):
                print("🔑 Підключення працює — агент уже може нею користуватися.")
                return
            key = pub.read_text().strip()
            user = host.target.split("@", 1)[0]
            home = "/root" if user == "root" else f"/home/{user}"
            print("\nТепер дозволь ключу агента вхід на машину. Виконай на ній (під своїм звичайним користувачем):")
            print(f"  sudo install -d -m 700 -o {user} -g {user} {home}/.ssh && echo '{key}' | sudo tee -a "
                  f"{home}/.ssh/authorized_keys >/dev/null && sudo chown {user}: {home}/.ssh/authorized_keys && "
                  f"sudo chmod 600 {home}/.ssh/authorized_keys")
            print(f"і перевір: kru ssh test {host.name}")
            if shutil.which("ssh-copy-id") and sys.stdin.isatty():
                print(f"\nЯкщо в {user} на машині є пароль, можна інакше — ssh-copy-id (спитає цей пароль).")
                if input("Запустити ssh-copy-id зараз? [т/Н] ").strip().lower() in {"т", "так", "y", "yes"}:
                    subprocess.run(["ssh-copy-id", "-i", str(pub), "-o",
                                    f"UserKnownHostsFile={ssh.ssh_dir(cfg) / 'known_hosts'}",
                                    "-p", str(host.port), host.target])
                    print("🔑 Підключення працює." if _ssh_ok(cfg, host) else
                          "⚠ Ключем увійти ще не вдалося — перевір: kru ssh test " + host.name)
        elif args.ssh_cmd == "list":
            hosts = ssh.load_hosts(cfg)
            if not hosts:
                print("Машин немає. Додати: kru ssh add test-vm kru@100.92.10.5 --no-confirm")
            for h in hosts.values():
                print("·", h.describe())
        elif args.ssh_cmd == "test":
            host = ssh.load_hosts(cfg).get(args.name)
            if host is None:
                raise ssh.SSHError(f"Немає машини {args.name!r} (kru ssh list)")
            if not _ssh_ok(cfg, host, verbose=True):
                raise SystemExit(1)
        elif args.ssh_cmd == "remove":
            print("Видалено." if ssh.remove_host(cfg, args.name) else "Немає такої машини.")
        elif args.ssh_cmd == "forget":
            host = ssh.load_hosts(cfg).get(args.name)
            if host is None:
                raise ssh.SSHError(f"Немає машини {args.name!r}")
            addr = host.target.split("@", 1)[1]
            known = ssh.ssh_dir(cfg) / "known_hosts"
            for entry in (addr, f"[{addr}]:{host.port}"):
                subprocess.run(["ssh-keygen", "-R", entry, "-f", str(known)], capture_output=True)
            print("Ключ машини забуто — при наступному підключенні буде запам'ятовано новий.")
        elif args.ssh_cmd == "key":
            print(ssh.ensure_key(cfg).read_text().strip())
        else:
            parser.print_help()
    except ssh.SSHError as e:
        raise SystemExit(f"❌ {e}") from e


def _ssh_ok(cfg: Config, host, verbose: bool = False) -> bool:
    import subprocess

    from . import ssh

    cmd = ssh.ssh_command(cfg, host, "echo ok; uname -sr; (. /etc/os-release && echo $PRETTY_NAME) 2>/dev/null; "
                                     "sudo -n true 2>/dev/null && echo sudo: так || echo sudo: потрібен пароль")
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        if verbose:
            print(f"❌ {e}")
        return False
    if r.returncode == 0 and r.stdout.startswith("ok"):
        if verbose:
            print("✅ " + " · ".join(r.stdout.split("\n")[1:]).strip(" ·"))
        return True
    if verbose:
        print("❌ " + (r.stderr.strip() or r.stdout.strip() or f"код {r.returncode}"))
    return False


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="kru", description="Kru — агент на Qwen3.6 з інструментами")
    sub = parser.add_subparsers(dest="cmd")

    p_serve = sub.add_parser("serve", help="запустити сервер (WebSocket/HTTP)")
    p_serve.add_argument("--host")
    p_serve.add_argument("--port", type=int)

    for name, help_ in (("chat", "інтерактивний чат (REPL)"), ("ask", "одноразова задача")):
        p = sub.add_parser(name, help=help_)
        if name == "ask":
            p.add_argument("text", nargs="+", help="текст задачі")
        p.add_argument("--server", help="ws://host:8765/ws — підключитися до віддаленого сервера")
        p.add_argument("--token", default=os.environ.get("KRU_TOKEN", ""))
        p.add_argument("--session", help="id чату, щоб продовжити його (типово — новий чат)")
        p.add_argument("--thinking", action="store_true", help="показувати міркування моделі")
        p.add_argument("--no-think", action="store_true", help="відповідати без міркувань (швидше)")
        p.add_argument("--yes", action="store_true", help="авто-підтвердження небезпечних дій (лише локально)")

    sub.add_parser("health", help="перевірити, чи доступна модель")

    p_user = sub.add_parser("user", help="користувачі: у кожного свої чати, пам'ять і тека")
    user_sub = p_user.add_subparsers(dest="user_cmd")
    p_add = user_sub.add_parser("add", help="створити користувача або видати йому новий токен")
    p_add.add_argument("name")
    p_add.add_argument("--admin", action="store_true", help="повний доступ (shell, Python, усі файли)")
    user_sub.add_parser("list", help="список користувачів")
    p_rev = user_sub.add_parser("revoke", help="видалити користувача (токен перестане працювати)")
    p_rev.add_argument("name")

    p_tg = sub.add_parser("telegram", help="Telegram: прив'язати чат, щоб агент надсилав туди повідомлення")
    tg_sub = p_tg.add_subparsers(dest="telegram_cmd")
    for name, help_ in (("link", "прив'язати: напиши боту, і цей чат стане твоїм"), ("test", "надіслати пробне повідомлення")):
        p = tg_sub.add_parser(name, help=help_)
        p.add_argument("--user", help="для якого користувача (типово — власник)")

    p_ssh = sub.add_parser("ssh", help="машини, до яких агент має SSH-доступ (тестова ВМ тощо)")
    ssh_sub = p_ssh.add_subparsers(dest="ssh_cmd")
    p = ssh_sub.add_parser("add", help="додати машину: kru ssh add test-vm kru@100.92.10.5 --no-confirm")
    p.add_argument("name", help="коротка назва, якою її кличе агент (test-vm)")
    p.add_argument("target", help="користувач@адреса (IP чи ім'я в NetBird)")
    p.add_argument("--port", type=int, default=22)
    p.add_argument("--no-confirm", dest="confirm", action="store_false",
                   help="виконувати команди без запиту дозволу (тестове середовище)")
    p.add_argument("--note", help="що це за машина — агент це бачить (напр. «Ubuntu 24.04, можна ламати»)")
    ssh_sub.add_parser("list", help="список машин")
    for name, help_ in (("test", "перевірити підключення"), ("remove", "прибрати машину"),
                        ("forget", "забути ключ машини (після перевстановлення ВМ)")):
        ssh_sub.add_parser(name, help=help_).add_argument("name")
    ssh_sub.add_parser("key", help="показати публічний ключ агента")

    p_wake = sub.add_parser("wakeword", help="своя фраза-активатор («Чуєш, Кру») для режиму «завжди слухаю»")
    wake_sub = p_wake.add_subparsers(dest="wake_cmd")
    p = wake_sub.add_parser("train", help="навчити модель фрази (озвучує її голосами HolosTTS)")
    p.add_argument("--phrase", default="Чуєш, Кру", help="фраза (типово «Чуєш, Кру»)")
    p.add_argument("--quick", action="store_true", help="швидко й менш точно (перевірити, що все працює)")
    p.add_argument("--no-extra", action="store_true",
                   help="не завантажувати ~180 МБ додаткових негативних прикладів openWakeWord")
    wake_sub.add_parser("status", help="що навчено")

    p_skill = sub.add_parser("skill", help="навички: збережені інструкції «як робити X», які агент бере, коли треба")
    skill_sub = p_skill.add_subparsers(dest="skill_cmd")
    for name, help_ in (("list", "список навичок"), ("show", "показати навичку"), ("add", "додати з теки чи SKILL.md"),
                        ("remove", "видалити свою навичку")):
        p = skill_sub.add_parser(name, help=help_)
        if name in {"show", "remove"}:
            p.add_argument("name")
        if name == "add":
            p.add_argument("path", help="тека навички (з SKILL.md) або сам SKILL.md")
            p.add_argument("--name", help="назва (типово — з SKILL.md чи назви теки)")
        p.add_argument("--user", help="чия навичка (типово — власника)")

    args = parser.parse_args(argv)
    if args.cmd in {"user", "telegram", "ssh", "wakeword", "skill"}:
        # ті самі налаштування, що й у сервісу (DATA_DIR, KRU_TOKEN)
        from .config import _load_dotenv
        from pathlib import Path

        _load_dotenv(Path.home() / ".config" / "kru.env")
    cfg = Config.from_env()

    if args.cmd == "serve":
        if args.host:
            cfg.host = args.host
        if args.port:
            cfg.port = args.port
        from .server import run_server

        run_server(cfg)
    elif args.cmd in {"chat", "ask"}:
        once = " ".join(args.text) if args.cmd == "ask" else None
        if args.yes:
            cfg.auto_approve = True
        if args.server:
            _run_interruptible(lambda: _remote_chat(args.server, args.token, args, once))
        else:
            _run_interruptible(lambda: _local_chat(cfg, args, once))
    elif args.cmd == "user":
        _user_command(cfg, args, p_user)
    elif args.cmd == "telegram":
        _telegram_command(cfg, args, p_tg)
    elif args.cmd == "ssh":
        _ssh_command(cfg, args, p_ssh)
    elif args.cmd == "wakeword":
        _wakeword_command(cfg, args, p_wake)
    elif args.cmd == "skill":
        _skill_command(cfg, args, p_skill)
    elif args.cmd == "health":
        from .llm import create_llm

        async def check() -> None:
            c = create_llm(cfg)
            print(json.dumps(await c.health(), ensure_ascii=False, indent=2))
            await c.close()

        asyncio.run(check())
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
