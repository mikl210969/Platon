"""
Паспорт сделки V2. Хранит полную историю торговой операции.
Чистая схема: план / исполнение / риск / PnL / выход + таймлайн.
Мусорные поля архива удалены. Статусы канонические (см. passport_manager.py).
"""
import uuid
from dataclasses import dataclass, field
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

    # === Временные метки ===
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    closed_at: Optional[datetime] = None

    # === Состояние (канонические статусы passport_manager) ===
    status: str = "IDLE"
    exit_reason: str = ""