"""
Паспорт сделки V2. Хранит полную историю торговой операции.
Чистая схема: план / исполнение / риск / PnL / выход + таймлайн.
Мусорные поля архива удалены. Статусы канонические (см. passport_manager.py).
V3: восстановлены timeline/add_event/add_order_record/sizing_info/PnL-поля +
    добавлены to_dict/from_dict, R:R метрики и информация о зоне.
"""
import uuid
from dataclasses import dataclass, field, asdict
from typing import Optional, List, Dict, Any
from datetime import datetime, timezone
from enum import Enum


class SignalSource(Enum):
    ADAPTIVE_ZONE = "AdaptiveZoneV1"
    MANUAL = "Manual"
    TEST = "SelfTest"


class MarketMode(Enum):
    CALM = "calm"
    NORMAL = "normal"
    VOLATILE = "volatile"


class CloseReason(Enum):
    TP1 = "TP1"
    TP2 = "TP2"
    SL = "SL"
    BE = "BE"
    TIMEOUT = "Timeout"
    MANUAL = "Manual"
    RECON_FLAT = "ReconFlat"
    ERROR = "Error"
    NONE = ""


# Структура sizing_info по умолчанию (оставлена для обратной совместимости отчётов)
DEFAULT_SIZING_INFO = {
    "base_risk_usdt": 30.0,
    "adjusted_risk_usdt": 30.0,
    "smart_multiplier": 1.0,
    "smart_reason": "Режим по умолчанию (аналитика не подключена)",
    "btc_trend": "UNKNOWN",
    "btc_regime": "UNKNOWN",
    "base_sl_distance": 0.5,
    "adjusted_sl_distance": 0.5,
    "sl_multiplier": 1.0,
    "sl_reason": "Базовый SL (×1.0)",
    "symbol_delta": 0.0,
    "sl_distance": 0.5,
    "final_quantity": 7.0,
    "max_size_cap": 10.0,
    "fallback_used": False,
}


@dataclass
class TradePassport:
    # === Идентификация ===
    passport_id: str = field(
        default_factory=lambda: f"PASS_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
    )
    signal_id: Optional[str] = None
    strategy: str = "AdaptiveZoneV1"
    signal_source: SignalSource = SignalSource.TEST
    client_order_id: Optional[str] = None  # V2: ключ сопоставления UDS<->REST

    # === Инструмент и направление ===
    symbol: str = "SOLUSDT"
    side: str = "LONG"

    # === План (уровни сделки) ===
    entry_price: float = 0.0
    sl_price: float = 0.0
    tp1_price: float = 0.0
    tp2_price: float = 0.0
    be_price: Optional[float] = None

    # ✅ R:R метрики (заполняются при создании паспорта)
    rr_tp1: Optional[float] = None   # (TP1 - entry) / (entry - SL)
    rr_tp2: Optional[float] = None   # (TP2 - entry) / (entry - SL)  ← основной

    # ✅ Информация о зоне (для анализа и отладки)
    zone_price: Optional[float] = None
    zone_side: Optional[str] = None
    zone_volume: Optional[float] = None
    zone_atr: Optional[float] = None
    zone_created_at: Optional[str] = None

    # === Исполнение ===
    planned_size: float = 0.0
    position_size: float = 0.0
    filled_qty: float = 0.0
    fill_price: float = 0.0          # V2: каноническая цена входа (факт)
    exchange_verified: bool = False  # V2: исполнение подтверждено биржей

    # === Прозрачный риск (V2, баг 1 архива) ===
    target_risk_usdt: float = 30.0   # сколько хотели рискнуть
    actual_risk_usdt: float = 0.0    # сколько рискнули реально
    cap_applied: bool = False        # был ли объём обрезан потолком

    # === История ордеров ===
    orders: List[Dict[str, Any]] = field(default_factory=list)

    # === Таймлайн событий ===
    timeline: List[Dict[str, Any]] = field(default_factory=list)

    # === Временные метки ===
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    closed_at: Optional[datetime] = None

    # === Состояние (канонические статусы passport_manager) ===
    status: str = "IDLE"
    exit_reason: str = ""
    cancel_source: Optional[str] = None

    # === PnL и выход ===
    exit_price: float = 0.0
    gross_pnl: float = 0.0
    commission: float = 0.0
    realized_pnl: float = 0.0
    tp1_pnl: float = 0.0
    tp2_pnl: float = 0.0
    sl_pnl: float = 0.0

    # === Sizing (для отчётов) ===
    sizing_info: Dict[str, Any] = field(default_factory=lambda: dict(DEFAULT_SIZING_INFO))

    # === Флаги закрытия ===
    is_closing: bool = False
    closing_source: str = ""

    # === Методы ===
    def add_event(self, event: str, details: str, source: str = "SYSTEM"):
        """Добавляет событие в таймлайн паспорта."""
        self.timeline.append({
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "event": event,
            "details": details,
            "source": source,
        })
        self.updated_at = datetime.now(timezone.utc)

    def add_order_record(self, order_id: str, order_type: str, status: str,
                         price: float, qty: float, client_order_id: Optional[str] = None):
        """Добавляет запись об ордере в историю паспорта."""
        record = {
            "order_id": order_id,
            "type": order_type,
            "status": status,
            "price": price,
            "qty": qty,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        if client_order_id is not None:
            record["client_order_id"] = client_order_id
        self.orders.append(record)
        self.updated_at = datetime.now(timezone.utc)

    # === Сериализация ===
    def to_dict(self) -> dict:
        """Сериализация паспорта в JSON-совместимый dict."""
        data = asdict(self)
        # datetime не сериализуется в JSON — конвертируем в ISO
        for key in ("created_at", "updated_at", "closed_at"):
            if isinstance(data.get(key), datetime):
                data[key] = data[key].isoformat()
        # Enum конвертируем в значение
        if isinstance(data.get("signal_source"), SignalSource):
            data["signal_source"] = data["signal_source"].value
        return data

    @classmethod
    def from_dict(cls, data: dict) -> "TradePassport":
        """Десериализация паспорта из dict."""
        data = dict(data)  # не мутируем вход
        # Конвертируем ISO-строки обратно в datetime
        for key in ("created_at", "updated_at", "closed_at"):
            val = data.get(key)
            if isinstance(val, str):
                try:
                    data[key] = datetime.fromisoformat(val)
                except ValueError:
                    pass
        # SignalSource — Enum, конвертируем строку
        ss = data.get("signal_source")
        if isinstance(ss, str):
            try:
                data["signal_source"] = SignalSource(ss)
            except ValueError:
                data["signal_source"] = SignalSource.TEST
        # Передаём только поля, которые есть в dataclass (обратная совместимость)
        valid_fields = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**valid_fields)