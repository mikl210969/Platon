"""
Паспорт сделки V3. Полная история торговой операции.
Структура сгруппирована по логике: идентификация → план → контекст →
исполнение → риск → LIVE (онлайн-табло) → результат → история → время.
Порядок полей = порядок ключей в JSON.
V3.1: добавлена секция live (MAE/MFE, unrealized PnL, расстояния).
V3.13: добавлены поля биржевого P&L (realized_pnl_exchange, realized_commission_exchange, pnl_source, entry_order_id)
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

DEFAULT_LIVE = {
    "current_price": 0.0,
    "unrealized_pnl": 0.0,
    "unrealized_r": 0.0,
    "mae_usd": 0.0,
    "mfe_usd": 0.0,
    "tp1_hit": False,
    "tp2_hit": False,
    "sl_hit": False,
    "be_activated": False,
    "hold_time_sec": 0.0,
    "last_update": None,
}


@dataclass
class TradePassport:
    # === 1. Идентификация ===
    passport_id: str = field(
        default_factory=lambda: f"PASS_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
    )
    signal_id: Optional[str] = None
    strategy: str = "AdaptiveZoneV1"
    signal_source: SignalSource = SignalSource.TEST
    client_order_id: Optional[str] = None
    symbol: str = "SOLUSDT"
    side: str = "LONG"
    status: str = "IDLE"

    # === 2. План (уровни сделки) ===
    entry_price: float = 0.0
    sl_price: float = 0.0
    tp1_price: float = 0.0
    tp2_price: float = 0.0
    be_price: Optional[float] = None
    rr_tp1: Optional[float] = None
    rr_tp2: Optional[float] = None

    # === 3. Контекст (зона + источник SL) ===
    zone_price: Optional[float] = None
    zone_side: Optional[str] = None
    zone_volume: Optional[float] = None
    zone_atr: Optional[float] = None
    zone_created_at: Optional[str] = None
    sl_source: Optional[str] = None
    cluster_boundary_price: Optional[float] = None

    # === 4. Исполнение ===
    planned_size: float = 0.0
    position_size: float = 0.0
    filled_qty: float = 0.0
    fill_price: float = 0.0
    exchange_verified: bool = False
    entry_order_id: Optional[str] = None  # v3.13: ID ордера на бирже для связи с closed-pnl

    # === 5. Риск ===
    target_risk_usdt: float = 30.0
    actual_risk_usdt: float = 0.0
    cap_applied: bool = False
    fee_rate: float = 0.0004
    sizing_info: Dict[str, Any] = field(default_factory=lambda: dict(DEFAULT_SIZING_INFO))

    # === 6. LIVE (онлайн-табло) ===
    live: Dict[str, Any] = field(default_factory=lambda: dict(DEFAULT_LIVE))

    # === 7. Результат ===
    exit_price: float = 0.0
    exit_reason: str = ""
    gross_pnl: float = 0.0
    commission: float = 0.0
    realized_pnl: float = 0.0
    tp1_pnl: float = 0.0
    tp2_pnl: float = 0.0
    sl_pnl: float = 0.0
    # v3.13: Биржевой P&L (источник истины)
    realized_pnl_exchange: Optional[float] = None
    realized_commission_exchange: Optional[float] = None
    pnl_source: str = "calculated"  # "calculated" или "exchange"

    # === 8. История ===
    orders: List[Dict[str, Any]] = field(default_factory=list)
    timeline: List[Dict[str, Any]] = field(default_factory=list)

    # === 9. Время ===
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    closed_at: Optional[datetime] = None

    # === 10. Флаги закрытия ===
    is_closing: bool = False
    closing_source: str = ""
    cancel_source: Optional[str] = None

    # === Методы событий ===
    def add_event(self, event: str, details: str, source: str = "SYSTEM"):
        self.timeline.append({
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "event": event,
            "details": details,
            "source": source,
        })
        self.updated_at = datetime.now(timezone.utc)

    def add_order_record(self, order_id: str, order_type: str, status: str,
                         price: float, qty: float, client_order_id: Optional[str] = None):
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

    # === Расчёты ===
    def calculate_commission(self, price: float, qty: float) -> float:
        return price * qty * self.fee_rate

    def calculate_leg_pnl(self, exit_price: float, qty: float) -> float:
        if self.side == "LONG":
            return (exit_price - self.entry_price) * qty
        return (self.entry_price - exit_price) * qty

    def update_live(self, current_price: float):
        """Обновляет онлайн-табло при каждом тике цены. Вызывается из position_monitor."""
        qty = self.filled_qty or self.position_size
        if qty <= 0 or self.entry_price <= 0:
            return

        if self.side == "LONG":
            upnl = (current_price - self.entry_price) * qty
        else:
            upnl = (self.entry_price - current_price) * qty

        self.live["current_price"] = current_price
        self.live["unrealized_pnl"] = round(upnl, 4)
        if self.actual_risk_usdt > 0:
            self.live["unrealized_r"] = round(upnl / self.actual_risk_usdt, 2)

        # MAE — худшее отклонение, MFE — лучшее
        if upnl < self.live["mae_usd"]:
            self.live["mae_usd"] = round(upnl, 4)
        if upnl > self.live["mfe_usd"]:
            self.live["mfe_usd"] = round(upnl, 4)

        now = datetime.now(timezone.utc)
        self.live["hold_time_sec"] = round((now - self.created_at).total_seconds(), 1)
        self.live["last_update"] = now.isoformat()

    def mark_hit(self, level: str):
        """Фиксирует достижение уровня: tp1 / tp2 / sl / be."""
        key = {"tp1": "tp1_hit", "tp2": "tp2_hit", "sl": "sl_hit", "be": "be_activated"}.get(level)
        if key:
            self.live[key] = True

    # === v3.13: Синхронизация P&L с биржей ===
    def sync_exchange_pnl(self, exchange_pnl: float, exchange_commission: float):
        """Записывает фактический P&L и комиссию с биржи."""
        self.realized_pnl_exchange = round(exchange_pnl, 4)
        self.realized_commission_exchange = round(exchange_commission, 4)
        self.pnl_source = "exchange"
        # Обновляем основные поля для совместимости
        self.realized_pnl = round(exchange_pnl, 4)
        self.commission = round(exchange_commission, 4)
        self.updated_at = datetime.now(timezone.utc)

    # === Сериализация ===
    def to_dict(self) -> dict:
        data = asdict(self)
        for key in ("created_at", "updated_at", "closed_at"):
            if isinstance(data.get(key), datetime):
                data[key] = data[key].isoformat()
        if isinstance(data.get("signal_source"), SignalSource):
            data["signal_source"] = data["signal_source"].value
        return data

    @classmethod
    def from_dict(cls, data: dict) -> "TradePassport":
        data = dict(data)
        for key in ("created_at", "updated_at", "closed_at"):
            val = data.get(key)
            if isinstance(val, str):
                try:
                    data[key] = datetime.fromisoformat(val)
                except ValueError:
                    pass
        ss = data.get("signal_source")
        if isinstance(ss, str):
            try:
                data["signal_source"] = SignalSource(ss)
            except ValueError:
                data["signal_source"] = SignalSource.TEST
        # Слияние live с дефолтом (защита от неполных старых данных)
        if isinstance(data.get("live"), dict):
            merged = dict(DEFAULT_LIVE)
            merged.update(data["live"])
            data["live"] = merged
        valid_fields = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**valid_fields)