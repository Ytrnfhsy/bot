"""Налаштування клієнта: ~/.config/kru-robot/config.json (Windows: %APPDATA%\\kru-robot\\config.json)."""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path


def _config_base() -> Path:
    if os.name == "nt" and os.environ.get("APPDATA"):
        return Path(os.environ["APPDATA"])
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))


def config_path() -> Path:
    return _config_base() / "kru-robot" / "config.json"


def new_session_id() -> str:
    """id нового чату (сервер зберігає кожен чат автоматично)."""
    return "robot-" + uuid.uuid4().hex[:12]


@dataclass
class Settings:
    server_url: str = "ws://127.0.0.1:8765/ws"
    token: str = ""
    session_id: str = field(default_factory=lambda: new_session_id())  # поточний чат
    scale: float = 1.0
    pos_x: int | None = None
    pos_y: int | None = None
    sleep_after_sec: int = 180
    think_mode: str = "auto"  # auto — міркувати лише над складними задачами | on — завжди | off — ніколи
    show_stats: bool = True  # після відповіді: скільки тривало, кроків, чи були міркування
    show_thinking: bool = False
    show_tools: bool = False  # рядки «🔧 read_file: …» — що саме робить агент
    auto_files: bool = False  # запис файлів у робочій теці агента без запиту (копії — в .kru-backup)
    last_task: str = ""
    font_size: int = 13  # шрифт стрічки чату й поля вводу (Ctrl+колесо, Ctrl+=/−/0)
    # light | dark | hacker (завжди: чорний чат, код наживо в «терміналі», Кру з «дощем» символів)
    theme: str = "light"
    # поки Кру програмує, вмикається хакерський вигляд — поверх світлої чи темної теми (і повертається після)
    hacker_on_code: bool = True
    panel_width: int = 408  # ширина вікна чату (тягнути за край; подвійний клік по краю — як було)
    panel_feed_height: int = 0  # висота стрічки; 0 — під вміст
    voice_reply: str = "voice"  # озвучувати відповіді: off | voice (лише на голосові запити) | always
    voice_volume: int = 90  # гучність озвучення, %
    voice_name: str = ""  # голос (назва з сервера: HolosTTS «Гаська Шиян», Speaker_67…); порожньо — типовий
    voice_sound: str = "natural"  # обробка: natural | robot | digital | droid | mech (див. сервер voice_fx)
    voice_speed: float = 1.0  # темп мовлення
    wake_enabled: bool = False  # «завжди слухаю» (подвійний клік): відгукуватися на «Чуєш, Кру, …»
    wake_sensitivity: str = "medium"  # low | medium | high — зсув порогу моделі фрази
    wake_followup: bool = True  # після відповіді ще кілька секунд слухати уточнення без імені

    @classmethod
    def load(cls) -> "Settings":
        path = config_path()
        s = cls()
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                for k, v in data.items():
                    if hasattr(s, k):
                        setattr(s, k, v)
            except (ValueError, OSError):
                pass
        if s.theme not in {"light", "dark", "hacker"}:  # у старих версіях була «auto» — це світла + хакерська під час коду
            s.theme = "light"
        # змінні середовища мають пріоритет (зручно для першого запуску)
        s.server_url = os.environ.get("KRU_SERVER", s.server_url)
        s.token = os.environ.get("KRU_TOKEN", s.token)
        s.first_run = not path.is_file()  # перший запуск — одразу покажемо налаштування
        if s.first_run:
            s.save()
        return s

    def save(self) -> None:
        path = config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(asdict(self), ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            path.chmod(0o600)  # там токен
        except OSError:
            pass
