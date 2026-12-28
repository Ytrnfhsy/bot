"""Індикатор заповнення контексту моделі: скільки «пам'яті розмови» вже зайнято.

Десять сегментів-«клітинок», що плавно наповнюються: зелені → жовті → червоні. Ближче до межі останні
сегменти «дихають» — старі повідомлення скоро стиснуться в підсумок. Значення приходять від сервера
(подія context: used / max токенів) після кожного кроку моделі.
"""

from __future__ import annotations

import math
import time

from PySide6.QtCore import QRectF, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QPainter
from PySide6.QtWidgets import QWidget

SEGMENTS = 10
FULL_AT = 0.85  # з цього заповнення — «дихає» (підсумок старої частини близько)


def fill_color(k: float) -> QColor:
    """0 → зелений, 0.6 → жовтий, 1 → червоний."""
    stops = [(0.0, QColor("#3DDC84")), (0.6, QColor("#FFC857")), (1.0, QColor("#FF5C5C"))]
    for (a, ca), (b, cb) in zip(stops, stops[1:]):
        if k <= b:
            t = (k - a) / (b - a)
            return QColor.fromRgbF(ca.redF() + (cb.redF() - ca.redF()) * t, ca.greenF() + (cb.greenF() - ca.greenF()) * t,
                                   ca.blueF() + (cb.blueF() - ca.blueF()) * t)
    return stops[-1][1]


def short(n: int) -> str:
    return f"{n / 1000:.0f}k" if n >= 10000 else f"{n / 1000:.1f}k" if n >= 1000 else str(n)


class ContextGauge(QWidget):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.used, self.max = 0, 0
        self.shown = 0.0  # що зараз намальовано (плавно доганяє справжнє значення)
        self.theme = "light"  # light | dark | hacker — від цього кольори порожніх клітинок і відсотка
        self.setFixedSize(QSize(132, 22))
        self.setCursor(Qt.CursorShape.WhatsThisCursor)
        self._timer = QTimer(self, interval=33)
        self._timer.timeout.connect(self._tick)
        self._last = time.monotonic()
        self.hide()  # до першого кроку моделі нічого не відомо

    @property
    def fraction(self) -> float:
        return min(1.0, self.used / self.max) if self.max else 0.0

    def set_value(self, used: int, maximum: int) -> None:
        self.used, self.max = max(0, int(used)), max(0, int(maximum))
        if not self.max:
            self.hide()
            return
        left = max(0, self.max - self.used)
        self.setToolTip(
            f"Контекст моделі: {self.used:,} з {self.max:,} токенів ({self.fraction:.0%}), вільно {left:,}.\n"
            "Це «пам'ять розмови», яку модель бачить разом: промпт, історія, результати інструментів.\n"
            "Коли розмова довга, давніші повідомлення стискаються в підсумок (точні деталі Кру дістане "
            "search_chat / read_chat). Новий чат — порожній контекст.".replace(",", " "))
        self.show()
        self._timer.start()

    def reset(self) -> None:
        self.used = self.max = 0
        self.shown = 0.0
        self.hide()

    def _tick(self) -> None:
        now = time.monotonic()
        dt, self._last = min(0.1, now - self._last), now
        target = self.fraction
        self.shown += (target - self.shown) * min(1.0, dt * 6)
        if abs(self.shown - target) < 0.002 and target < FULL_AT:
            self.shown = target
            self._timer.stop()  # анімація лише коли треба (близько до межі — «дихає» постійно)
        self.update()

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        try:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            k = self.shown
            seg_w, gap, x0 = 6.0, 2.0, 22.0
            p.setFont(QFont(self.font().family(), 10))
            p.drawText(QRectF(0, 0, 20, self.height()), Qt.AlignmentFlag.AlignCenter, "🧠")
            breathe = 0.5 + 0.5 * math.sin(time.monotonic() * 5) if k >= FULL_AT else 1.0
            empty = QColor({"hacker": "#1E2A22", "dark": "#2A3144"}.get(self.theme, "#E3EAF3"))
            for i in range(SEGMENTS):
                r = QRectF(x0 + i * (seg_w + gap), 5, seg_w, self.height() - 10)
                part = max(0.0, min(1.0, k * SEGMENTS - i))  # наскільки заповнена ця клітинка
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(empty)
                p.drawRoundedRect(r, 2, 2)
                if part > 0:
                    col = fill_color((i + part) / SEGMENTS)
                    if k >= FULL_AT and i >= SEGMENTS - 3:
                        col.setAlphaF(0.45 + 0.55 * breathe)
                    p.setBrush(col)
                    p.drawRoundedRect(QRectF(r.x(), r.bottom() - r.height() * part, r.width(), r.height() * part), 2, 2)
            p.setPen(QColor({"hacker": "#9CFFB4", "dark": "#9AA7BD"}.get(self.theme, "#5B6B82")))
            f = QFont(self.font().family(), 8)
            f.setBold(True)
            p.setFont(f)
            text_x = x0 + SEGMENTS * (seg_w + gap) + 2
            p.drawText(QRectF(text_x, 0, self.width() - text_x, self.height()),
                       Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, f"{self.fraction:.0%}")
        finally:
            p.end()
