"""
Golden Bounce Strategy2132.
Версия: v3.12 (Tick-based SL/TP protection + min_return_bars=1)
Мультивалютная, USDT-ориентированный риск, Swing SL, early_BE, 
инструмент-специфичные фильтры + защита от микро-шума в тиках.
"""

import logging
import functools
import math
from datetime import datetime, timezone, timedelta
from typing import Dict, Any, List, Optional

from core.config import Config
from core.event_bus import EventBus
from analytics.golden_bounce.wall_tracker import WallPersistenceTracker
from analytics.golden_bounce.zone import GBZone, ZoneStatus

logger = logging.getLogger("plato.golden_bounce")


class GoldenBounceStrategy:
    def __init__(
        self,
        event_bus: EventBus,
        order_manager=None,
        passport_storage=None,
        position_monitor=None,
        market_buffer=None,
        config=None,
        symbol: str = "SOLUSDT"
    ):
        self.bus = event_bus
        self.om = order_manager
        self.storage = passport_storage
        self.monitor = position_monitor
        self.market_buffer = market_buffer
        self.symbol = symbol

        self.config = {}
        if config is not None:
            if isinstance(config, dict):
                self.config = config
            elif hasattr(config, 'get'):
                self.config = config
            else:
                self.config = getattr(config, 'data', None) or getattr(config, '_data', None) or getattr(config, 'config', None) or {}

        gb_cfg = self.config.get("trading", {}).get("strategies", {}).get("golden_bounce", {}).get("wall_persistence", {})
        if not gb_cfg:
            gb_cfg = {
                "min_consecutive_ticks": 2, "detect_window_sec": 1.0,
                "same_wall_price_tolerance_ticks": 5, "min_wall_duration_sec": 2.0,
                "half_life_sec": 25, "partial_fill_min_ratio": 0.25,
                "min_timeout_sec": 3, "max_timeout_sec": 8,
                "tape_window_ms": 400, "tape_price_tolerance_ticks": 3,
                "refill_ttl_sec": 60, "refill_boost_per_event": 0.25,
                "refill_boost_max": 2.0, "pull_cycle_demerit": 0.5, "max_pull_cycles": 3
            }

        self.wall_tracker = WallPersistenceTracker(gb_cfg)
        self.active_zones: List[GBZone] = []
        self.atr_multiplier = self.config.get("trading", {}).get("structure_validation", {}).get("min_retracement_atr_multiplier", 1.5)

        self.delta_buffer: List[tuple] = []
        self.delta_window_sec = 60
        self.delta_short_window_sec = 15

        self.bar_history: List[Dict] = []
        self._current_bar_time_ms: int = 0
        
        # ✅ Буферы для формирования 1-минутных свечей и их агрегации в 5-минутные
        self._1min_candles: List[Dict] = []
        self._last_5min_boundary: int = 0
        
        self.swing_sl_cfg = self.config.get("trading", {}).get("swing_sl", {})
        self.min_sl_distance_atr_mult = float(self.swing_sl_cfg.get("min_sl_distance_atr_mult", 0.5))
        self.instrument_filters = self.config.get("trading", {}).get("instrument_filters", {})

        # ✅ ШАГ 1: Хранилище для последнего снапшота стакана
        self._latest_ob_snapshot: Optional[Dict[str, Any]] = None

        health = self.config.get("trading", {}).get("strategies", {}).get("golden_bounce", {}).get("health", {})
        self.min_atr_bps = float(health.get("min_atr_bps", 20))
        self.dead_market_hysteresis_sec = float(health.get("dead_market_hysteresis_sec", 600))
        self.zone_dedup_atr_mult = float(health.get("zone_dedup_atr_mult", 1.5))
        self.zone_dedup_min_pct = float(health.get("zone_dedup_min_pct", 0.001))

        self.signal_cooldown_sec = float(health.get("signal_cooldown_sec", 300))
        self.max_active_per_symbol = int(health.get("max_active_per_symbol", 1))
        self.rearm_enabled = bool(health.get("rearm_enabled", True))
        self.max_trades_per_zone = int(health.get("max_trades_per_zone", 2))

        self.max_passports_per_hour = int(health.get("max_passports_per_hour", 10))
        self.max_zones_per_hour = int(health.get("max_zones_per_hour", 60))
        self.entry_order_ttl_sec = float(health.get("entry_order_ttl_sec", 600))
        self.min_departure_atr_mult = float(health.get("min_departure_atr_mult", 0.8))
        
        # v3.11: защита от мусора (не фильтр агрессии, эту работу делает DAR)
        self.min_return_bars = int(health.get("min_return_bars", 1))  
        
        # v3.12: защита от микро-шума и комиссий в абсолютных тиках
        self.min_sl_distance_ticks = int(health.get("min_sl_distance_ticks", 10))
        self.min_tp1_distance_ticks = int(health.get("min_tp1_distance_ticks", 5))
        
        self.sl_buffer_pct = float(health.get("sl_buffer_pct", 0.002))
        self.min_bounce_to_return_ratio = float(health.get("min_bounce_to_return_ratio", 1.0))
        self.return_filter_enabled = health.get("return_filter_enabled", True)
        self.tp1_fraction = float(health.get("tp1_fraction", 0.5))
        
        # Новые фильтры качества зоны
        self.min_zone_volume = float(health.get("min_zone_volume", 50.0))
        self.min_dar_ratio = float(health.get("min_dar_ratio", 3.0))

        regime_cfg = self.config.get("trading", {}).get("strategies", {}).get("golden_bounce", {}).get("regime_shift", {})
        self.min_atr_ratio = float(regime_cfg.get("min_atr_ratio", 0.3))
        self.max_atr_ratio = float(regime_cfg.get("max_atr_ratio", 3.0))

        risk_cfg = self.config.get("trading", {}).get("strategies", {}).get("golden_bounce", {}).get("risk_management", {})
        self.min_rr_ratio = float(risk_cfg.get("min_rr_ratio", 1.0))
        self.risk_slippage_mult = float(risk_cfg.get("risk_slippage_mult", 1.2))
        self.fee_rate = float(risk_cfg.get("fee_rate", 0.0004))

        self._pending_entries: Dict[str, Any] = {}
        self._atr_below_since: Optional[datetime] = None
        self._last_signal_attempt: Optional[datetime] = None
        self._passport_attempts: List[datetime] = []
        self._zone_creations: List[datetime] = []

        self.bus.subscribe(f"EVENT:TAP:{symbol}", functools.partial(self.wall_tracker.on_trades, symbol=symbol))
        self.bus.subscribe(f"EVENT:TAP:{symbol}", self._on_trade_tape)
        self.bus.subscribe(f"PUBLIC:ORDERBOOK:{symbol}", self._on_orderbook)
        self.bus.subscribe("ORDER:TIMER_CANCELLED", self._on_timer_cancelled)

        # ✅ ЗАГРУЗКА ЗОН ПРИ СТАРТЕ
        self._load_active_zones()

        logger.info(f"✨ [{self.symbol}] GoldenBounceStrategy initialized (v3.12 Tick-based SL/TP protection)")


    def _load_active_zones(self):
        """Загружает активные зоны из файла при старте."""
        try:
            import json
            from pathlib import Path
            from datetime import datetime, timezone
            from analytics.golden_bounce.zone import ZoneStatus
            
            zones_file = Path("data") / f"active_zones_{self.symbol}.json"
            if not zones_file.exists():
                return
            
            with open(zones_file, "r", encoding="utf-8") as f:
                zones_data = json.load(f)
            
            if not zones_data:
                return
            
            ttl_seconds = 172800.0  # 48 часов
            now = datetime.now(timezone.utc)
            loaded = 0
            
            for z_data in zones_data:
                try:
                    created_at = datetime.fromisoformat(z_data["timestamp"].replace("+00:00", "+0000"))
                    if created_at.tzinfo is None:
                        created_at = created_at.replace(tzinfo=timezone.utc)
                    
                    if (now - created_at).total_seconds() > ttl_seconds:
                        continue
                    
                    zone_side = "bid" if z_data.get("side", "LONG") == "LONG" else "ask"
                    
                    zone = GBZone(
                        symbol=self.symbol,
                        price=float(z_data["price"]),
                        side=zone_side,
                        created_at=created_at,
                        atr_at_creation=self._get_current_atr() or 0.01,
                        peak_volume=float(z_data.get("volume", 0)),
                        id=z_data["id"],
                    )
                    
                    zone.status = ZoneStatus(z_data.get("state", "CONFIRMED"))
                    
                    if z_data.get("min_price_after"):
                        zone.extreme_price = float(z_data["min_price_after"])
                    elif z_data.get("max_price_after"):
                        zone.extreme_price = float(z_data["max_price_after"])
                    
                    zone.cumulative_delta = float(z_data.get("cumulative_delta", 0.0))
                    zone.return_phase = z_data.get("return_phase", 1)  # Восстановление фазы возврата
                    
                    self.active_zones.append(zone)
                    loaded += 1
                    
                except Exception as e:
                    logger.debug(f"⚠️ [{self.symbol}] Пропуск зоны {z_data.get('id')}: {e}")
            
            if loaded > 0:
                logger.info(f"📦 [{self.symbol}] Загружено {loaded} зон из файла")
            
        except Exception as e:
            logger.error(f"❌ [{self.symbol}] Ошибка загрузки зон: {e}")

    def _get_current_session(self) -> str:
        hour = datetime.now(timezone.utc).hour
        if 0 <= hour < 6: return "asian_night"
        if 6 <= hour < 12: return "asian"
        if 12 <= hour < 20: return "european"
        return "american"

    def _get_session_multipliers(self) -> Dict[str, float]:
        session = self._get_current_session()
        defaults = {"k_wall": 2.0, "k_atr_sl_buffer": 1.0, "k_atr_retracement": 1.5, "k_delta": 1.0}
        session_cfg = self.config.get("trading", {}).get("strategies", {}).get("golden_bounce", {}).get("session_multipliers", {})
        return session_cfg.get(session, defaults)

    def _get_current_atr(self) -> float:
        if self.market_buffer is None: return 0.5
        atr_obj = getattr(self.market_buffer, 'atr_5m', None)
        if atr_obj is None: return 0.5
        try:
            atr_value = atr_obj.get_atr()
            if isinstance(atr_value, (int, float)) and atr_value > 0: return float(atr_value)
        except Exception: pass
        return 0.5

    def _get_min_departure_atr_mult(self) -> float:
        """v3.9: Индивидуальный порог отката по инструменту с фолбэком на общий."""
        instr_cfg = self.config.get("instruments", {}).get(self.symbol, {})
        return float(instr_cfg.get("min_departure_atr_mult", self.min_departure_atr_mult))

    def _current_atr_bps(self, atr: float, price: float) -> float:
        if price <= 0: return 0.0
        return atr / price * 10_000.0

    def _market_is_dead(self, now: datetime, atr: float, price: float) -> bool:
        if price <= 0 or atr <= 0: return True
        if self._current_atr_bps(atr, price) >= self.min_atr_bps:
            self._atr_below_since = None
            return False
        if self._atr_below_since is None: self._atr_below_since = now
        return (now - self._atr_below_since).total_seconds() >= self.dead_market_hysteresis_sec

    def _find_near_zone(self, price: float, radius: float) -> Optional[GBZone]:
        for z in self.active_zones:
            if z.status == ZoneStatus.INVALIDATED: continue
            if abs(z.price - price) <= radius: return z
        return None

    async def _on_timer_cancelled(self, event: Dict[str, Any]):
        try:
            zone_id = event.get("zone_id")
            order_id = event.get("order_id")
            passport = self._pending_entries.get(zone_id) if zone_id else None
            if passport is None and order_id:
                for p in self._pending_entries.values():
                    if any(o.get("order_id") == order_id for o in p.orders):
                        passport = p; break
            if passport is not None and getattr(passport, "cancel_source", None) is None:
                passport.cancel_source = "SELF_TIMER"
                logger.info(f"⏱️ [{self.symbol}] cancel_source=SELF_TIMER для {passport.passport_id}")
        except Exception as e: logger.error(f"[{self.symbol}] Error in _on_timer_cancelled: {e}")

    async def _invalidate_zone(self, zone: GBZone, reason: str):
        if zone.status == ZoneStatus.INVALIDATED: return
        zone.status = ZoneStatus.INVALIDATED
        zone.invalidation_reason = reason
        logger.info(f"⛔ [{self.symbol}] Zone {zone.id} INVALIDATED ({reason})")
        if reason == "WALL_CONSUMED": return

        pending = self._pending_entries.pop(zone.id, None)
        if pending is None or self.om is None: return
        state = await self.om.cancel_entry_order(pending, "SELF_ZONE_INVALIDATION")
        if state == "FILLED": logger.info(f"✅ [{self.symbol}] Гонка cancel-vs-fill: вход по зоне {zone.id} исполнился")
        elif state == "PENDING": logger.warning(f"⚠️ [{self.symbol}] Отмена входа по зоне {zone.id} не подтверждена")

    def _rearm_zone(self, zone: GBZone, reason: str):
        """Возвращает зону в CONFIRMED после закрытия паспорта — уровень можно тестировать повторно."""
        zone.reset_for_rearm()  # вся логика сброса полей теперь в zone.py
        logger.info(f"🔁 [{self.symbol}] REARMED: {zone.id} ({zone.trade_side}) @ {zone.price} | "
                    f"trades={zone.trade_count}/{self.max_trades_per_zone} | {reason}")
        self._log_autopsy("ZONE_REARMED", {"zone_id": zone.id, "trades": zone.trade_count, "reason": reason})

    async def _cancel_order_and_kill_zone(self, zone: GBZone, reason: str):
        """
        v3.8: Отменяет ордер на бирже и убивает зону.
        Используется для DELTA_KILL и TTL_EXPIRED.
        """
        zone.status = ZoneStatus.INVALIDATED
        zone.invalidation_reason = reason

        pending = self._pending_entries.pop(zone.id, None)
        if pending is not None and self.om is not None:
            try:
                state = await self.om.cancel_entry_order(pending, f"SELF_{reason}")
                if state == "FILLED":
                    logger.info(f"✅ [{self.symbol}] Гонка cancel-vs-fill: вход по зоне {zone.id} исполнился до отмены")
                    zone.status = ZoneStatus.INVALIDATED
                    zone.invalidation_reason = "FILLED_BEFORE_CANCEL"
                else:
                    logger.info(f"✅ [{self.symbol}] Ордер отменён: {reason}")
            except Exception as e:
                logger.error(f"❌ [{self.symbol}] Ошибка отмены ордера при {reason}: {e}")

        self._log_autopsy("ZONE_KILLED", {
            "zone_id": zone.id,
            "reason": reason,
            "trades": zone.trade_count
        })

    def _log_autopsy(self, event: str, data: Dict[str, Any]):
        try:
            import json
            from pathlib import Path
            log_file = Path("strategy_autopsy.jsonl")
            record = {"event": event, "symbol": self.symbol, **data}
            with open(log_file, "a", encoding="utf-8") as f: f.write(json.dumps(record, default=str) + "\n")
        except Exception as e: logger.error(f"Ошибка записи autopsy: {e}")

    def _save_active_zones(self):
        try:
            import json
            from pathlib import Path
            data_dir = Path("data"); data_dir.mkdir(parents=True, exist_ok=True)
            zones_file = data_dir / f"active_zones_{self.symbol}.json"
            zones_data = [{
                "id": z.id, "price": z.price, "volume": z.peak_volume,
                "timestamp": z.created_at.isoformat(), "state": z.status.value, "side": z.trade_side,
                "min_price_after": z.extreme_price if z.side == "bid" else None,
                "max_price_after": z.extreme_price if z.side == "ask" else None,
                "cumulative_delta": round(z.cumulative_delta, 2),
                "return_bars": z.calculate_return_bars(),
                "return_delta": round(z.calculate_return_delta(), 2),
                # ✅ Диагностика отскока
                "red_candles_below_wall": z.red_candles_below_wall,
                "bounce_confirmed_by_candles": z.bounce_confirmed_by_candles,
                "corridor_entry_time": z.corridor_entry_time.isoformat() if z.corridor_entry_time else None,
                "wall_touch_time": z.wall_touch_time.isoformat() if z.wall_touch_time else None,
            } for z in self.active_zones]
            with open(zones_file, "w", encoding="utf-8") as f: json.dump(zones_data, f, indent=2, ensure_ascii=False, default=str)
        except Exception as e: logger.error(f"Ошибка записи active_zones: {e}")

    def _update_bar_history(self, ts_ms: int, price: float):
        if price <= 0 or ts_ms <= 0:
            return
        
        # 1. Формируем 1-минутные свечи
        min_time_ms = (ts_ms // 60000) * 60000
        
        if not self._1min_candles or self._1min_candles[-1]["time"] < min_time_ms:
            self._1min_candles.append({
                "time": min_time_ms,
                "open": price,
                "high": price,
                "low": price,
                "close": price
            })
        else:
            last_1min = self._1min_candles[-1]
            last_1min["high"] = max(last_1min["high"], price)
            last_1min["low"] = min(last_1min["low"], price)
            last_1min["close"] = price
        
        # Ограничиваем буфер 1-минутных свечей (храним последние 10 минут)
        if len(self._1min_candles) > 10:
            self._1min_candles = self._1min_candles[-10:]

        # 2. Проверяем, закрылась ли 5-минутная свеча
        current_5min_boundary = (ts_ms // 300000) * 300000
        
        # Инициализация границы при первом запуске
        if self._last_5min_boundary == 0:
            self._last_5min_boundary = current_5min_boundary
            return
        
        if current_5min_boundary > self._last_5min_boundary:
            # Собираем 1-минутные свечи, которые попали в завершившийся 5-минутный интервал
            start_time = self._last_5min_boundary
            end_time = current_5min_boundary
            
            candles_in_window = [c for c in self._1min_candles if start_time <= c["time"] < end_time]
            
            if candles_in_window:
                # Агрегируем в одну полноценную 5-минутную свечу
                agg_candle = {
                    "time": start_time,
                    "open": candles_in_window[0]["open"],
                    "high": max(c["high"] for c in candles_in_window),
                    "low": min(c["low"] for c in candles_in_window),
                    "close": candles_in_window[-1]["close"]
                }
                
                self.bar_history.append(agg_candle)
                if len(self.bar_history) > 200:
                    self.bar_history = self.bar_history[-200:]
                
                for zone in self.active_zones:
                    if zone.status != ZoneStatus.INVALIDATED:
                        zone.bar_history = self.bar_history

                # ✅ Проверяем отскок по агрегированной 5-минутной свече
                for zone in self.active_zones:
                    if zone.status == ZoneStatus.CONFIRMED:
                        if zone.check_departure(agg_candle, self._get_min_departure_atr_mult()):
                            dept = abs(zone.price - (zone.extreme_price or zone.price))
                            logger.info(f"📉 [{self.symbol}] ZONE DEPARTED: {zone.id} ({zone.trade_side}) @ {zone.price} | Extreme: {zone.extreme_price} | Dept: {dept:.2f}")
                            zone.status = ZoneStatus.DEPARTED
                        else:
                            logger.info(f"⏳ [{self.symbol}] Zone {zone.id} ({zone.trade_side}) @ {zone.price}: отскок не подтверждён (red_candles={zone.red_candles_below_wall})")
            
            self._last_5min_boundary = current_5min_boundary

    async def _on_trade_tape(self, trades: List[Dict]):
        try:
            # ✅ Счётчик вызовов для диагностики
            if not hasattr(self, '_tap_call_count'):
                self._tap_call_count = 0
            self._tap_call_count += 1
            
            # Логируем первые 5 вызовов для диагностики
            if self._tap_call_count <= 5:
                logger.info(f"📡 [{self.symbol}] _on_trade_tape вызван #{self._tap_call_count}")
                logger.info(f"   Тип trades: {type(trades)}")
                logger.debug(f"   Длина trades: {len(trades) if hasattr(trades, '__len__') else 'N/A'}")
                logger.debug(f"   Активных зон: {len(self.active_zones)}")
                
                if len(trades) > 0 and self._tap_call_count <= 2:
                    first_trade = trades[0] if isinstance(trades, list) else trades
                    logger.debug(f"   Первый трейд: {first_trade}")
                    logger.debug(f"   Ключи первого трейда: {list(first_trade.keys()) if isinstance(first_trade, dict) else 'N/A'}")
            
            now = datetime.now(timezone.utc)
            cutoff = now - timedelta(seconds=self.delta_window_sec)
            cutoff_short = now - timedelta(seconds=self.delta_short_window_sec)

            processed = 0
            skipped_ts = 0
            skipped_side = 0
            
            for t in trades:
                ts_ms = t.get("T", 0)
                if ts_ms <= 0: 
                    skipped_ts += 1
                    continue
                
                trade_ts = datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc)
                side = t.get("S", "")
                qty = float(t.get("v", 0) or t.get("qty", 0) or 0.0)
                price = float(t.get("p", 0) or t.get("price", 0) or 0.0)
                
                if side == "Buy": 
                    signed_delta = qty
                elif side == "Sell": 
                    signed_delta = -qty
                else: 
                    skipped_side += 1
                    continue

                self._update_bar_history(ts_ms, price)
                self.delta_buffer.append((trade_ts, signed_delta))
                
                for zone in self.active_zones:
                    if zone.status != ZoneStatus.INVALIDATED:
                        zone.update_cumulative_delta(signed_delta)
                        if zone.status in (ZoneStatus.DEPARTED, ZoneStatus.RETURNING):
                            zone.delta_pullback += signed_delta
                
                processed += 1

            self.delta_buffer = [(ts, d) for ts, d in self.delta_buffer if ts >= cutoff]

            for zone in self.active_zones:
                if zone.status not in (ZoneStatus.DEPARTED, ZoneStatus.RETURNING): 
                    continue
                net_60 = sum(d for _, d in self.delta_buffer)
                gross_60 = sum(abs(d) for _, d in self.delta_buffer)
                net_15 = sum(d for ts, d in self.delta_buffer if ts >= cutoff_short)
                zone.update_delta_metrics(net_60, net_15, gross_60)
            
            # Статистика каждые 10 вызовов
            if self._tap_call_count % 10 == 0:
                logger.info(f"📊 [{self.symbol}] Статистика _on_trade_tape: обработано={processed}, пропущено(ts)={skipped_ts}, пропущено(side)={skipped_side}")
                    
        except Exception as e:
            logger.error(f"❌ [{self.symbol}] Ошибка в _on_trade_tape: {e}", exc_info=True)

    async def _on_orderbook(self, snapshot: Dict[str, Any]):
        try:
            # ✅ Bybit orderbook.200: первое сообщение type=snapshot (200 уровней),
            # далее type=delta (только изменённые уровни). Дельту нужно МЕРДЖИТЬ,
            # а не заменять весь стакан — иначе остаётся 1-2 уровня.
            msg_type = snapshot.get("type", "delta")

            if msg_type == "snapshot" or self._latest_ob_snapshot is None:
                # Полный снапшот — сохраняем целиком (глубокая копия не нужна,
                # т.к. дальше мы мутируем только свой словарь)
                self._latest_ob_snapshot = {
                    "topic": snapshot.get("topic"),
                    "type": "snapshot",
                    "ts": snapshot.get("ts"),
                    "data": {
                        "s": snapshot.get("data", {}).get("s", self.symbol),
                        "b": list(snapshot.get("data", {}).get("b", [])),
                        "a": list(snapshot.get("data", {}).get("a", [])),
                        "u": snapshot.get("data", {}).get("u"),
                        "seq": snapshot.get("data", {}).get("seq"),
                    }
                }
            else:
                # Дельта — обновляем уровни по цене
                delta_data = snapshot.get("data", {})
                book = self._latest_ob_snapshot.setdefault("data", {})

                for side in ("b", "a"):
                    if side not in delta_data:
                        continue

                    # Словарь цена -> объём (ключи строковые, как у Bybit)
                    levels_map = {str(p): str(v) for p, v in book.get(side, [])}

                    for price, vol in delta_data[side]:
                        p_key = str(price)
                        if float(vol) == 0.0:
                            levels_map.pop(p_key, None)   # уровень удалён биржей
                        else:
                            levels_map[p_key] = str(vol)  # уровень обновлён/добавлен

                    # Собираем обратно список и сортируем
                    updated = [[p, v] for p, v in levels_map.items()]
                    updated.sort(key=lambda x: float(x[0]), reverse=(side == "b"))
                    book[side] = updated

                # Обновляем служебные поля
                if "u" in delta_data:
                    book["u"] = delta_data["u"]
                if "seq" in delta_data:
                    book["seq"] = delta_data["seq"]
                self._latest_ob_snapshot["ts"] = snapshot.get("ts")

            now = datetime.now(timezone.utc)
            data = self._latest_ob_snapshot.get("data", {})
            bids = data.get("b", [])
            asks = data.get("a", [])

            current_price = None
            if bids and asks:
                current_price = (float(bids[0][0]) + float(asks[0][0])) / 2
            elif bids:
                current_price = float(bids[0][0])
            elif asks:
                current_price = float(asks[0][0])

            if current_price is not None:
                await self._check_zones_departure(current_price, now)

            instr_cfg = self.config.get("instruments", {}).get(self.symbol, {})
            min_wall_usd = instr_cfg.get("min_wall_value_usd", 50000)

            if bids:
                best_bid_price, best_bid_vol = float(bids[0][0]), float(bids[0][1])
                if best_bid_price * best_bid_vol >= min_wall_usd:
                    event = await self.wall_tracker.update_ob(self.symbol, best_bid_price, best_bid_vol, "bid", now)
                    if event:
                        await self._handle_wall_event(event)
            if asks:
                best_ask_price, best_ask_vol = float(asks[0][0]), float(asks[0][1])
                if best_ask_price * best_ask_vol >= min_wall_usd:
                    event = await self.wall_tracker.update_ob(self.symbol, best_ask_price, best_ask_vol, "ask", now)
                    if event:
                        await self._handle_wall_event(event)
        except Exception as e:
            logger.error(f"[{self.symbol}] Error in _on_orderbook: {e}", exc_info=True)

    async def _check_zones_departure(self, current_price: float, now: datetime):
        multipliers = self._get_session_multipliers()
        current_atr = self._get_current_atr()
        k_retracement = multipliers.get("k_atr_retracement", 1.5)

        for zone in list(self.active_zones):
            if current_atr > 0 and zone.atr_at_creation > 0:
                ratio = current_atr / zone.atr_at_creation
                if ratio < self.min_atr_ratio or ratio > self.max_atr_ratio:
                    await self._invalidate_zone(zone, "REGIME_SHIFT")
                    continue

            if zone.is_expired(now):
                await self._invalidate_zone(zone, "EXPIRED")
                continue

            if zone.status == ZoneStatus.CONFIRMED:
                # Отскок подтверждается свечами в _update_bar_history.
                # Здесь только обновляем extreme_price для fallback-логики.
                if zone.side == "ask":
                    if zone.extreme_price is None or current_price < zone.extreme_price:
                        zone.extreme_price = current_price
                else:
                    if zone.extreme_price is None or current_price > zone.extreme_price:
                        zone.extreme_price = current_price

            elif zone.status == ZoneStatus.DEPARTED:
                if zone.is_return_expired(now):
                    await self._invalidate_zone(zone, "RETURN_TIMEOUT")
                else:
                    # ✅ v3.8: Если ордер уже размещён — зона в режиме ожидания филла.
                    # Не пересчитываем фазы, только следим за kill switch (дельта).
                    if zone.order_placed:
                        bounce_delta = abs(zone.delta_bounce_snapshot)
                        return_delta = abs(zone.cumulative_delta - zone.delta_bounce_snapshot)
                        dar = bounce_delta / max(return_delta, 1.0)
                        
                        if dar < 1.0:
                            logger.info(f"⛔ [{self.symbol}] DELTA_KILL: Zone {zone.id} DAR={dar:.2f} < 1.0, отменяем ордер")
                            await self._cancel_order_and_kill_zone(zone, "DELTA_KILL")
                        # Во всех остальных случаях зона просто ждёт (филл или TTL)
                        continue

                    # ✅ v3.7.2: единое объявление tick_size и hp
                    tick_size_map = {"SOLUSDT": 0.01, "BTCUSDT": 0.1, "ETHUSDT": 0.01,
                                     "LINKUSDT": 0.001, "BNBUSDT": 0.01, "AVAXUSDT": 0.001, "XRPUSDT": 0.0001}
                    tick_size = tick_size_map.get(self.symbol, 0.01)

                    if zone.high_price is None:
                        zone.high_price = zone.price
                    hp: float = zone.high_price

                    # ✅ v3.6: анти-спам
                    if zone.awaiting_corridor_exit:
                        phase1_width = max(current_atr * 0.5, tick_size * 10)
                        in_phase1 = (hp - phase1_width) <= current_price <= (hp + phase1_width)

                        if in_phase1:
                            continue
                        else:
                            zone.awaiting_corridor_exit = False
                            zone.return_phase = 1
                            zone.corridor_entry_time = None
                            zone.wall_touch_time = None
                            logger.info(f"🔄 [{self.symbol}] Zone {zone.id} вышла из коридора, продолжаем мониторинг")

                    # ✅ v3.7: трейлинг extreme
                    if not zone.final_extreme_confirmed:
                        reversal_threshold = max(0.5 * zone.atr_at_creation, 2 * tick_size)

                        if zone.extreme_price is None:
                            continue

                        if zone.side == "ask":
                            if current_price < zone.extreme_price:
                                zone.extreme_price = current_price
                                continue
                            elif current_price > zone.extreme_price + reversal_threshold:
                                zone.final_extreme_confirmed = True
                                zone.final_extreme_price = zone.extreme_price
                                zone.return_phase = 1
                                zone.wall_touch_time = None
                                logger.info(f"🎯 [{self.symbol}] Zone {zone.id} FINAL EXTREME (SHORT): {zone.final_extreme_price:.4f} "
                                            f"(reversal_threshold={reversal_threshold:.4f})")
                                continue
                            else:
                                continue
                        else:
                            if current_price > zone.extreme_price:
                                zone.extreme_price = current_price
                                continue
                            elif current_price < zone.extreme_price - reversal_threshold:
                                zone.final_extreme_confirmed = True
                                zone.final_extreme_price = zone.extreme_price
                                zone.return_phase = 1
                                zone.wall_touch_time = None
                                logger.info(f"🎯 [{self.symbol}] Zone {zone.id} FINAL EXTREME (LONG): {zone.final_extreme_price:.4f} "
                                            f"(reversal_threshold={reversal_threshold:.4f})")
                                continue
                            else:
                                continue

                    # ✅ ДВУХФАЗНАЯ ПРОВЕРКА ВОЗВРАТА
                    phase1_width = max(current_atr * 0.5, tick_size * 10)
                    in_phase1 = (hp - phase1_width) <= current_price <= (hp + phase1_width)

                    if not in_phase1:
                        zone.return_phase = 1
                        continue

                    if zone.return_phase == 1:
                        bounce_delta = abs(zone.delta_bounce_snapshot)
                        return_delta = abs(zone.cumulative_delta - zone.delta_bounce_snapshot)
                        dar = bounce_delta / max(return_delta, 1.0)

                        if dar < 1.0:
                            logger.info(f"⚠️ [{self.symbol}] Агрессивный возврат: DAR={dar:.2f} < 1.0, invalidate")
                            await self._invalidate_zone(zone, "AGGRESSIVE_RETURN")
                            continue

                        zone.return_phase = 2
                        logger.info(f"✅ [{self.symbol}] Фаза 1 пройдена: DAR={dar:.2f}, переходим к Фазе 2")

                    phase2_width = max(current_atr * 0.1, tick_size * 3)
                    in_phase2 = (hp - phase2_width) <= current_price <= (hp + phase2_width)

                    if not in_phase2:
                        continue

                    zone.status = ZoneStatus.RETURNING
                    zone.corridor_entry_time = now

                    if abs(current_price - hp) <= tick_size:
                        if zone.wall_touch_time is None:
                            zone.wall_touch_time = now

                    return_bars = zone.calculate_return_bars()
                    logger.info(f"🔄 [{self.symbol}] ZONE RETURNING: {zone.id} ({zone.trade_side}) @ {zone.price} | "
                                f"return_bars={return_bars} | CumDelta: {zone.cumulative_delta:.2f}")
                    accepted = await self._evaluate_signal(zone, current_price)
                    if accepted:
                        zone.status = ZoneStatus.SIGNAL_READY
                        zone.trade_count += 1
                    else:
                        zone.status = ZoneStatus.DEPARTED
                        zone.corridor_entry_time = None
                        zone.wall_touch_time = None
                        zone.awaiting_corridor_exit = True
                        logger.info(f"🔄 [{self.symbol}] Zone {zone.id} отклонена фильтрами, возвращена в DEPARTED (awaiting_corridor_exit=True)")

        self.active_zones = [z for z in self.active_zones if z.status != ZoneStatus.INVALIDATED]

        try:
            from execution.passport_manager import is_terminal
            terminal_ids = [k for k, p in self._pending_entries.items()
                            if is_terminal(getattr(p, "status", "CLOSED"))]
            for zid in terminal_ids:
                passport = self._pending_entries.pop(zid)
                zone = next((z for z in self.active_zones if z.id == zid), None)
                if zone is None:
                    continue

                passport_status = getattr(passport, "status", "CLOSED")

                # ✅ v3.8: Ордер не исполнился — зона умирает (правило "один ордер на уровень")
                if passport_status == "ORDER_CANCELLED":
                    cancel_source = getattr(passport, "cancel_source", "UNKNOWN")
                    if cancel_source == "SELF_TIMER":
                        reason = "TTL_EXPIRED"
                    elif cancel_source == "SELF_DELTA_KILL":
                        reason = "DELTA_KILL"
                    else:
                        reason = "ORDER_CANCELLED"

                    zone.status = ZoneStatus.INVALIDATED
                    zone.invalidation_reason = reason
                    logger.info(f"⛔ [{self.symbol}] Zone {zone.id} закрыта: {reason}")
                    self._log_autopsy("ZONE_CLOSED", {"zone_id": zone.id, "reason": reason, "trades": zone.trade_count})
                    continue

                # Если сделка была (CLOSED/SL/TP/BE) — полноценный ре-арм
                if self.rearm_enabled and zone.trade_count < self.max_trades_per_zone:
                    self._rearm_zone(zone, f"passport {getattr(passport, 'passport_id', '?')} closed ({passport_status})")
                else:
                    zone.status = ZoneStatus.INVALIDATED
                    zone.invalidation_reason = "MAX_TRADES_REACHED" if zone.trade_count >= self.max_trades_per_zone else "REARM_DISABLED"
                    logger.info(f"⏹ [{self.symbol}] Zone {zone.id} закрыта навсегда: trades={zone.trade_count}, reason={zone.invalidation_reason}")
                    self._log_autopsy("ZONE_CLOSED_FOREVER", {"zone_id": zid, "trades": zone.trade_count, "reason": zone.invalidation_reason})
        except Exception as e:
            logger.error(f"❌ [{self.symbol}] Ошибка в блоке rearm: {e}", exc_info=True)

        self._save_active_zones()

    def _check_instrument_filter(self, zone: GBZone) -> bool:
        if not self.instrument_filters:
            return True
        instr_filter = self.instrument_filters.get(self.symbol)
        if not instr_filter:
            return True
        
        filter_type = instr_filter.get("type")
        threshold = instr_filter.get("threshold", 0)
        
        if filter_type == "return_bars_max":
            return_bars = zone.calculate_return_bars()
            if return_bars is None:
                self._log_autopsy("SIGNAL_REJECTED", {"zone_id": zone.id, "reason": "return_bars_unknown"})
                return False
            if return_bars > threshold:
                self._log_autopsy("SIGNAL_REJECTED", {
                    "zone_id": zone.id, "reason": "return_bars_filter", "return_bars": return_bars,
                    "threshold": threshold, "filter": f"{self.symbol}:{filter_type}"
                })
                logger.info(f"⏱️ [{self.symbol}] RETURN_BARS FILTER: {return_bars} > {threshold}, reject")
                return False
            logger.info(f"✅ [{self.symbol}] RETURN_BARS FILTER PASSED: {return_bars} <= {threshold}")
            return True
        
        elif filter_type == "delta_agree":
            return_delta = zone.calculate_return_delta()
            if zone.trade_side == "LONG":
                if return_delta <= threshold:
                    self._log_autopsy("SIGNAL_REJECTED", {
                        "zone_id": zone.id, "reason": "delta_agree_filter", "return_delta": return_delta,
                        "threshold": threshold, "side": "LONG", "filter": f"{self.symbol}:{filter_type}"
                    })
                    logger.info(f"📉 [{self.symbol}] DELTA_AGREE FILTER (LONG): delta={return_delta:.2f} <= {threshold}, reject")
                    return False
            else:
                if return_delta >= -threshold:
                    self._log_autopsy("SIGNAL_REJECTED", {
                        "zone_id": zone.id, "reason": "delta_agree_filter", "return_delta": return_delta,
                        "threshold": threshold, "side": "SHORT", "filter": f"{self.symbol}:{filter_type}"
                    })
                    logger.info(f"📈 [{self.symbol}] DELTA_AGREE FILTER (SHORT): delta={return_delta:.2f} >= {-threshold}, reject")
                    return False
            logger.info(f"✅ [{self.symbol}] DELTA_AGREE FILTER PASSED: delta={return_delta:.2f}")
            return True
        
        return True

    async def _evaluate_signal(self, zone: GBZone, current_price: float):
        try:
            now = datetime.now(timezone.utc)

            # Проверка cooldown
            if self._last_signal_attempt is not None and (now - self._last_signal_attempt).total_seconds() < self.signal_cooldown_sec:
                self._log_autopsy("SIGNAL_REJECTED", {"zone_id": zone.id, "reason": "cooldown"})
                return False

            # Проверка активной позиции
            if self.monitor is not None and self.monitor.has_active_position(self.symbol):
                self._log_autopsy("SIGNAL_REJECTED", {"zone_id": zone.id, "reason": "position_exists_on_exchange"})
                return False

            # ✅ v3.11: Фильтр минимального времени возврата (1 бар = защита от мусора)
            return_bars = zone.calculate_return_bars()
            if return_bars is not None and return_bars < self.min_return_bars:
                self._log_autopsy("SIGNAL_REJECTED", {
                    "zone_id": zone.id,
                    "reason": "return_too_fast",
                    "return_bars": return_bars,
                    "threshold": self.min_return_bars
                })
                logger.info(f"⏳ [{self.symbol}] RETURN_BARS FILTER: {return_bars} < {self.min_return_bars}, reject (возврат слишком быстрый)")
                return False

            # ✅ ФИЛЬТР: bounce_to_return_ratio
            if getattr(self, 'return_filter_enabled', True):
                ratio = zone.calculate_bounce_to_return_ratio()
                if ratio is not None:
                    if ratio < self.min_bounce_to_return_ratio:
                        self._log_autopsy("SIGNAL_REJECTED", {
                            "zone_id": zone.id,
                            "reason": "weak_bounce_strong_return",
                            "ratio": round(ratio, 2),
                            "threshold": self.min_bounce_to_return_ratio
                        })
                        logger.info(f"⚠️ [{self.symbol}] BOUNCE_RATIO FILTER: ratio={ratio:.2f} < {self.min_bounce_to_return_ratio}, reject")
                        return False
                    else:
                        logger.info(f"✅ [{self.symbol}] BOUNCE_RATIO FILTER PASSED: ratio={ratio:.2f}")

            # Проверка лимита активных паспортов
            if self.monitor is not None and self.max_active_per_symbol > 0:
                from execution.passport_manager import is_terminal
                active = sum(1 for p in getattr(self.monitor, "active_passports", []) if getattr(p, "symbol", None) == self.symbol and not is_terminal(getattr(p, "status", "CLOSED")))
                if active >= self.max_active_per_symbol:
                    self._log_autopsy("SIGNAL_REJECTED", {"zone_id": zone.id, "reason": "soft_guard"})
                    return False

            # Проверка стены
            wall_status = self._get_wall_status(zone)
            if wall_status in ("GONE", "CONSUMED"):
                await self._invalidate_zone(zone, "WALL_GONE" if wall_status == "GONE" else "WALL_CONSUMED")
                return False

            # Проверка инструмента
            if not self._check_instrument_filter(zone):
                return False

            # Получение ATR
            current_atr = self._get_current_atr()
            if current_atr <= 0:
                current_atr = 0.5
            
            # === v3.10: Проверка объёма стены в долларах (вместо штук) ===
            instr_cfg = self.config.get("instruments", {}).get(self.symbol, {})
            min_wall_usd = instr_cfg.get("min_wall_value_usd", 1500)
            zone_volume_usd = zone.peak_volume * zone.price

            if zone_volume_usd < min_wall_usd:
                self._log_autopsy("SIGNAL_REJECTED", {
                    "zone_id": zone.id, 
                    "reason": "zone_volume_too_low_usd", 
                    "zone_volume_usd": round(zone_volume_usd, 2),
                    "threshold_usd": min_wall_usd,
                    "peak_volume_units": zone.peak_volume,
                    "price": zone.price
                })
                logger.info(f"⚠️ [{self.symbol}] ЗОНА ОТКЛОНЕНА: объём стены ${zone_volume_usd:.0f} < ${min_wall_usd:.0f} (слишком слабая)")
                return False

            # Расчёт дельты
            delta_bounce = abs(zone.delta_bounce_snapshot)
            delta_return = abs(zone.cumulative_delta - zone.delta_bounce_snapshot)
            
            extreme = zone.extreme_price if zone.extreme_price else zone.price
            departure_usd = abs(extreme - zone.price)
            departure_atr_mult = departure_usd / current_atr
            
            min_absolute_delta = max(10.0, current_atr * 0.05)
            
            # Фильтр weak_bounce_absolute
            if delta_bounce < min_absolute_delta and departure_atr_mult < 2.0:
                self._log_autopsy("SIGNAL_REJECTED", {"zone_id": zone.id, "reason": "weak_bounce_absolute", "delta_bounce": delta_bounce, "departure_atr_mult": departure_atr_mult})
                return False

            # Фильтр weak_bounce_normalized
            delta_bounce_usd = delta_bounce * zone.price
            normalized_bounce = delta_bounce_usd / current_atr
            
            if normalized_bounce < 0.5:
                self._log_autopsy("SIGNAL_REJECTED", {"zone_id": zone.id, "reason": "weak_bounce_normalized", "norm_delta": normalized_bounce})
                return False

            # === ОБНОВЛЁННЫЙ ФИЛЬТР 2: Агрессивный возврат (DAR) ===
            dar_ratio = delta_bounce / max(delta_return, 1.0)
            
            if dar_ratio < self.min_dar_ratio:
                self._log_autopsy("SIGNAL_REJECTED", {
                    "zone_id": zone.id, 
                    "reason": "aggressive_return_dar", 
                    "dar_ratio": round(dar_ratio, 2), 
                    "delta_return": delta_return,
                    "threshold": self.min_dar_ratio
                })
                logger.info(f"⚠️ [{self.symbol}] ЗОНА ОТКЛОНЕНА: слабый DAR={dar_ratio:.2f} < {self.min_dar_ratio} (агрессивный возврат пробивает стену)")
                return False
                
            if delta_return < 10.0:
                logger.info(f"🎯 [{self.symbol}] Zone {zone.id} ИДЕАЛЬНЫЙ РЕТЕСТ: delta_return={delta_return:.1f}")
                
            logger.info(f"✅ [{self.symbol}] Zone {zone.id} ФИЛЬТР ДЕЛЬТЫ ПРОЙДЕН: bounce={delta_bounce:.1f}, return={delta_return:.1f}, DAR={dar_ratio:.2f}")

            # Установка снапшота стакана
            if self._latest_ob_snapshot:
                if hasattr(zone, 'set_orderbook_snapshot'):
                    zone.set_orderbook_snapshot(self._latest_ob_snapshot)
                else:
                    logger.warning(f"⚠️ [{self.symbol}] Метод set_orderbook_snapshot не найден в GBZone")
            else:
                logger.warning(f"⚠️ [{self.symbol}] Нет актуального снапшота стакана для зоны {zone.id}. Кластерный SL будет недоступен.")

            # Инициализация tick_size и offset
            tick_size_map = {"SOLUSDT": 0.01, "BTCUSDT": 0.1, "ETHUSDT": 0.01, "LINKUSDT": 0.001, "BNBUSDT": 0.01, "AVAXUSDT": 0.001, "XRPUSDT": 0.0001}
            tick_size = tick_size_map.get(self.symbol, 0.01)
            
            gb_cfg = self.config.get("trading", {}).get("strategies", {}).get("golden_bounce", {})
            risk_cfg = gb_cfg.get("risk_management", {})
            offset_ticks = risk_cfg.get("entry_offset_ticks", 0)
            logger.info(f"[{self.symbol}] Entry offset: {offset_ticks} ticks, zone_price={zone.price}, limit_price будет рассчитан")

            # Расчёт entry_price
            if zone.trade_side == "LONG":
                entry_price = zone.price + (tick_size * offset_ticks)
            else:
                entry_price = zone.price - (tick_size * offset_ticks)

            # Конфигурация кластерного SL
            cluster_search_cfg = self.config.get("trading", {}).get("cluster_search", {})
            cluster_sl_cfg = self.config.get("trading", {}).get("cluster_sl", {})
            instr_cfg = self.config.get("instruments", {}).get(self.symbol, {})

            cluster_cfg = {
                **cluster_search_cfg,
                **cluster_sl_cfg,
                "atr": current_atr,
                "min_cluster_volume_usd": instr_cfg.get("min_cluster_volume_usd", 20000),
            }

            # Поиск кластера
            cluster_boundary_price = zone.find_cluster_boundary(tick_size, cluster_cfg)
            
            zone.bar_history = self.bar_history
            
            # Расчёт SL/TP
            levels = zone.calculate_sl_tp(
                entry_price, 
                self.sl_buffer_pct, 
                self.tp1_fraction,
                swing_sl_cfg=self.swing_sl_cfg,
                atr=current_atr,
                cluster_boundary_price=cluster_boundary_price,
                tick_size=tick_size,
                cluster_sl_cfg=cluster_sl_cfg,
                cluster_search_cfg=cluster_cfg
            )
            
            if levels is None:
                rejection_reason = getattr(zone, "last_rejection_reason", None) or "invalid_risk"
                self._log_autopsy("SIGNAL_REJECTED", {
                    "zone_id": zone.id,
                    "reason": rejection_reason,
                    "sl_source_attempted": "cluster" if cluster_boundary_price else "swing"
                })
                zone.last_rejection_reason = None
                return False

            # Проверка дистанции SL
            max_distance_atr_mult = cluster_sl_cfg.get("max_distance_atr_mult", 3.0)
            max_distance_pct = cluster_sl_cfg.get("max_cluster_distance_pct", 0.02)

            sl_source = levels.get("sl_source", "unknown")
            sl_dist = abs(levels["entry"] - levels["sl"])
            final_sl_dist_atr = sl_dist / current_atr if current_atr > 0 else 0
            final_sl_dist_pct = sl_dist / entry_price if entry_price > 0 else 0

            logger.info(f"📏 [{self.symbol}] SL distance: {sl_dist:.4f} "
                        f"({final_sl_dist_atr:.1f} ATR, {final_sl_dist_pct:.2%}), "
                        f"source={sl_source}, "
                        f"caps: ATR≤{max_distance_atr_mult}, pct≤{max_distance_pct}")

            sl_too_far = (final_sl_dist_atr > max_distance_atr_mult or 
                        final_sl_dist_pct > max_distance_pct)

            if sl_too_far:
                if sl_source == "cluster":
                    logger.info(f"⚠️ [{self.symbol}] Cluster SL too far ({final_sl_dist_atr:.1f} ATR, "
                                f"{final_sl_dist_pct:.2%}), trying swing fallback")
                    
                    levels = zone.calculate_sl_tp(
                        entry_price, 
                        self.sl_buffer_pct, 
                        self.tp1_fraction,
                        swing_sl_cfg=self.swing_sl_cfg,
                        atr=current_atr,
                        cluster_boundary_price=None,
                        tick_size=tick_size,
                        cluster_sl_cfg=cluster_sl_cfg,
                        cluster_search_cfg=cluster_cfg
                    )
                    
                    if levels is None:
                        self._log_autopsy("SIGNAL_REJECTED", {
                            "zone_id": zone.id,
                            "reason": "sl_too_far_both",
                            "sl_source": "cluster→swing",
                            "cluster_dist_atr": round(final_sl_dist_atr, 2),
                            "cluster_dist_pct": round(final_sl_dist_pct, 4),
                        })
                        return False
                    
                    sl_source = "swing"
                    sl_dist = abs(levels["entry"] - levels["sl"])
                    final_sl_dist_atr = sl_dist / current_atr if current_atr > 0 else 0
                    final_sl_dist_pct = sl_dist / entry_price if entry_price > 0 else 0
                    
                    logger.info(f"🔄 [{self.symbol}] Swing fallback: {sl_dist:.4f} "
                                f"({final_sl_dist_atr:.1f} ATR, {final_sl_dist_pct:.2%})")
                    
                    if final_sl_dist_atr > max_distance_atr_mult or final_sl_dist_pct > max_distance_pct:
                        self._log_autopsy("SIGNAL_REJECTED", {
                            "zone_id": zone.id,
                            "reason": "sl_too_far_both",
                            "sl_source": "swing",
                            "final_sl_dist_atr": round(final_sl_dist_atr, 2),
                            "final_sl_dist_pct": round(final_sl_dist_pct, 4),
                        })
                        return
                else:
                    self._log_autopsy("SIGNAL_REJECTED", {
                        "zone_id": zone.id,
                        "reason": "sl_too_far",
                        "sl_source": sl_source,
                        "final_sl_dist_atr": round(final_sl_dist_atr, 2),
                        "final_sl_dist_pct": round(final_sl_dist_pct, 4),
                    })
                    return False

            # Финальная проверка R:R
            sl_dist = abs(levels["entry"] - levels["sl"])
            tp1_dist = abs(levels["tp1"] - levels["entry"])
            tp2_dist = abs(levels["tp2"] - levels["entry"])

            if sl_dist <= 0:
                self._log_autopsy("SIGNAL_REJECTED", {"zone_id": zone.id, "reason": "zero_sl_distance"})
                return False

            # === НОВЫЙ ФИЛЬТР: Минимальное расстояние до SL в ATR ===
            final_sl_dist_atr = sl_dist / current_atr if current_atr > 0 else 0
            if final_sl_dist_atr < self.min_sl_distance_atr_mult:
                self._log_autopsy("SIGNAL_REJECTED", {
                    "zone_id": zone.id, 
                    "reason": "sl_too_close_to_entry",
                    "sl_dist_atr": round(final_sl_dist_atr, 3),
                    "threshold": self.min_sl_distance_atr_mult
                })
                logger.info(f"⚠️ [{self.symbol}] ЗОНА ОТКЛОНЕНА: SL слишком близко к входу (ATR={final_sl_dist_atr:.3f} < {self.min_sl_distance_atr_mult})")
                return False

            # === v3.12: Минимальное расстояние до SL в тиках (защита от шума) ===
            sl_dist_ticks = sl_dist / tick_size
            if sl_dist_ticks < self.min_sl_distance_ticks:
                self._log_autopsy("SIGNAL_REJECTED", {
                    "zone_id": zone.id,
                    "reason": "sl_too_close_ticks",
                    "sl_dist_ticks": round(sl_dist_ticks, 1),
                    "threshold": self.min_sl_distance_ticks
                })
                logger.info(f"⚠️ [{self.symbol}] ЗОНА ОТКЛОНЕНА: SL слишком близко ({sl_dist_ticks:.1f} тиков < {self.min_sl_distance_ticks})")
                return False
            
            # === v3.12: Минимальное расстояние до TP1 в тиках (защита от комиссий) ===
            tp1_dist_ticks = tp1_dist / tick_size
            if tp1_dist_ticks < self.min_tp1_distance_ticks:
                self._log_autopsy("SIGNAL_REJECTED", {
                    "zone_id": zone.id,
                    "reason": "tp1_too_close_ticks",
                    "tp1_dist_ticks": round(tp1_dist_ticks, 1),
                    "threshold": self.min_tp1_distance_ticks
                })
                logger.info(f"⚠️ [{self.symbol}] ЗОНА ОТКЛОНЕНА: TP1 слишком близко ({tp1_dist_ticks:.1f} тиков < {self.min_tp1_distance_ticks})")
                return False

            # Проверка TP2 R:R
            rr_ratio = tp2_dist / sl_dist
            if rr_ratio < self.min_rr_ratio:
                self._log_autopsy("SIGNAL_REJECTED", {"zone_id": zone.id, "reason": "poor_RR_ratio", "rr_ratio": round(rr_ratio, 3)})
                return False

            # ✅ НОВОЕ: Проверка TP1 R:R
            rr_tp1 = tp1_dist / sl_dist
            if rr_tp1 < 1.0:
                self._log_autopsy("SIGNAL_REJECTED", {"zone_id": zone.id, "reason": "rr_tp1_too_low", "rr_tp1": round(rr_tp1, 3)})
                return False

            logger.info(f"✅ [{self.symbol}] Zone {zone.id} ПРОШЛА ВСЕ ФИЛЬТРЫ! Создаем паспорт...")
            self._last_signal_attempt = now
            self._passport_attempts.append(now)
            self._passport_attempts = [t for t in self._passport_attempts if (now - t).total_seconds() < 3600]
            
            await self._create_passport(zone, levels, False)
            return True
        except Exception as e:
            logger.error(f"❌ [{self.symbol}] Ошибка в _evaluate_signal: {e}", exc_info=True)
            self._log_autopsy("SIGNAL_REJECTED", {"zone_id": zone.id, "reason": "exception", "error": str(e)})

    def _get_wall_status(self, zone: GBZone) -> str: return zone.wall_status

    async def _create_passport(self, zone: GBZone, levels: dict, is_exhaustion: bool):
        try:
            from execution.passport import TradePassport, SignalSource

            risk_usd = self.config.get("trading", {}).get("risk", {}).get("base_risk_usdt", 30.0)
            max_notional_usd = self.config.get("trading", {}).get("risk", {}).get("max_notional_usd", 50000.0)
            min_notional_usd = self.config.get("trading", {}).get("risk", {}).get("min_notional_usd", 100.0)

            # ✅ Типизированные переменные — чистит 5 ошибок Pylance
            entry_price: float = float(levels["entry"])
            sl_price: float = float(levels["sl"])
            tp1_price: float = float(levels["tp1"])
            tp2_price: float = float(levels["tp2"])

            sl_dist = abs(entry_price - sl_price)
            risk_per_unit = sl_dist

            if risk_per_unit <= 0 or entry_price <= 0:
                logger.error(f"🚫 [{self.symbol}] Zero risk_per_unit or entry_price. Aborting.")
                return

            fee_per_unit = entry_price * self.fee_rate * 1.5
            total_risk_per_unit = risk_per_unit + fee_per_unit

            if total_risk_per_unit <= 0:
                logger.error(f"🚫 [{self.symbol}] total_risk_per_unit <= 0. Aborting.")
                return

            ideal_size = risk_usd / total_risk_per_unit
            ideal_notional = ideal_size * entry_price
            final_notional = max(min_notional_usd, min(ideal_notional, max_notional_usd))
            size = final_notional / entry_price

            actual_risk = size * total_risk_per_unit
            risk_limit = risk_usd * self.risk_slippage_mult

            if actual_risk > risk_limit:
                self._log_autopsy("SIGNAL_REJECTED", {"zone_id": zone.id, "reason": "risk_limit_exceeded", "actual_risk": round(actual_risk, 2)})
                return

            logger.info(f"📐 [{self.symbol}] USDT Sizing: risk=${risk_usd:.2f}, notional=${final_notional:.2f} → size={size:.4f}")

            gross_profit_tp2 = size * abs(tp2_price - entry_price)
            est_commission = final_notional * self.fee_rate * 2
            if gross_profit_tp2 < (est_commission * 1.5):
                self._log_autopsy("SIGNAL_REJECTED", {"zone_id": zone.id, "reason": "positive_ev_failed"})
                return

            early_be_fraction = self.swing_sl_cfg.get("early_be_fraction", 0.5)
            tp1_distance = abs(tp1_price - entry_price)
            be_offset = tp1_distance * early_be_fraction

            min_be_offset = (est_commission * 1.2) / size if size > 0 else 0
            if be_offset < min_be_offset:
                be_offset = min_be_offset

            be_price = entry_price + be_offset if zone.trade_side == "LONG" else entry_price - be_offset
            logger.info(f"🛡️ [{self.symbol}] early_BE: {be_price:.4f} (offset={be_offset:.4f}, {early_be_fraction*100:.0f}% to TP1)")

            rr_tp1 = abs(tp1_price - entry_price) / sl_dist if sl_dist > 0 else 0.0
            rr_tp2 = abs(tp2_price - entry_price) / sl_dist if sl_dist > 0 else 0.0

            passport = TradePassport(
                signal_id=zone.id, strategy="GoldenBounce", signal_source=SignalSource.TEST,
                symbol=self.symbol, side=zone.trade_side, entry_price=entry_price,
                sl_price=sl_price, tp1_price=tp1_price, tp2_price=tp2_price,
                be_price=be_price, planned_size=size, position_size=size,
                target_risk_usdt=risk_usd, status="IDLE",
                rr_tp1=round(rr_tp1, 2), rr_tp2=round(rr_tp2, 2),
                zone_price=zone.price,
                zone_side=zone.side,
                zone_volume=zone.peak_volume,
                zone_atr=zone.atr_at_creation,
                zone_created_at=zone.created_at.isoformat() if zone.created_at else None,
                sl_source=levels.get("sl_source", "unknown"),
                cluster_boundary_price=levels.get("cluster_boundary_price"),
            )

            tick_size_map = {"SOLUSDT": 0.01, "BTCUSDT": 0.1, "ETHUSDT": 0.01, "LINKUSDT": 0.001, "BNBUSDT": 0.01, "AVAXUSDT": 0.001, "XRPUSDT": 0.0001}
            tick_size = tick_size_map.get(self.symbol, 0.01)
            gb_cfg = self.config.get("trading", {}).get("strategies", {}).get("golden_bounce", {})
            risk_cfg = gb_cfg.get("risk_management", {})
            offset_ticks = risk_cfg.get("entry_offset_ticks", 0)
            logger.info(f"[{self.symbol}] Entry offset: {offset_ticks} ticks, zone_price={zone.price}, limit_price будет рассчитан")

            limit_price = zone.price + (tick_size * offset_ticks) if zone.trade_side == "LONG" else zone.price - (tick_size * offset_ticks)
            limit_price = round(limit_price / tick_size) * tick_size

            rr_ratio = abs(tp2_price - entry_price) / risk_per_unit if risk_per_unit > 0 else 0
            logger.info(f"🎯 [{self.symbol}] SIGNAL GENERATED: {zone.id} | {zone.trade_side} @ {entry_price:.2f} | SL: {sl_price:.2f} | TP1: {tp1_price:.2f} | TP2: {tp2_price:.2f} | R:R={rr_ratio:.2f}")

            autopsy_record = {
                "zone_id": zone.id, "side": zone.trade_side, "wall_price": zone.price, "limit_price": limit_price,
                "sl": sl_price, "tp1": tp1_price, "tp2": tp2_price, "risk_per_unit": risk_per_unit,
                "size": size, "notional_usd": round(final_notional, 2), "be_price": be_price,
                "cumulative_delta": zone.cumulative_delta, "rr_ratio": round(rr_ratio, 3), "actual_risk_usd": round(actual_risk, 2),
                "return_bars": zone.calculate_return_bars(), "return_delta": round(zone.calculate_return_delta(), 2),
                "swing_sl_enabled": self.swing_sl_cfg.get("enabled", False),
                "sl_source": levels.get("sl_source", "unknown"),
                "cluster_sl_shadow": levels.get("cluster_sl_shadow"),
                "cluster_boundary_price": levels.get("cluster_boundary_price"),
                "opposite_cluster_found": levels.get("opposite_cluster_found", False),
                "opposite_cluster_price": levels.get("opposite_cluster_price"),
                "tp2_shifted": levels.get("tp2_shifted", False),
                "rr_tp1": round(rr_tp1, 2),
                "rr_tp2": round(rr_tp2, 2),
                "zone_price": zone.price,
                "zone_side": zone.side,
                "zone_volume": zone.peak_volume,
                "zone_atr": zone.atr_at_creation,
                "zone_created_at": zone.created_at.isoformat() if zone.created_at else None,
            }
            self._log_autopsy("SIGNAL_GENERATED", autopsy_record)

            await self.bus.publish("EXEC:NEW_TRADE", passport)
            logger.info(f"📋 [{self.symbol}] Passport registered in PositionMonitor (EXEC:NEW_TRADE)")

            if self.om:
                try:
                    await self.om.place_entry_order(passport, limit_price=str(limit_price), timeout_seconds=int(self.entry_order_ttl_sec), zone_id=zone.id)
                    zone.order_placed = True  # ✅ v3.8: ордер размещён, зона переходит в режим ожидания филла
                    logger.info(f"✅ [{self.symbol}] Passport handed over to OrderManager successfully.")
                    self._pending_entries[zone.id] = passport
                except Exception as om_error:
                    logger.error(f"❌ [{self.symbol}] OrderManager rejected passport. Reason: {om_error}", exc_info=True)
            else:
                logger.warning(f"[{self.symbol}] OrderManager not attached! Paper trade only.")

        except Exception as e:
            logger.error(f"🔥 [{self.symbol}] Critical error in _create_passport: {e}", exc_info=True)
            
    async def _handle_wall_event(self, event: Dict[str, Any]):
        evt_type = event.get("event")
        price = event.get("price")
        side = event.get("side")
        symbol = event.get("symbol", self.symbol)

        if price is None or side is None: return
        logger.info(f"🧱 [{symbol}] WALL EVENT: {evt_type} @ {price} ({side})")

        if evt_type == "WALL_CONFIRMED":
            now = datetime.now(timezone.utc)
            price_f = float(price)
            
            instr_cfg = self.config.get("instruments", {}).get(symbol, {}) if isinstance(self.config, dict) else getattr(self.config, 'get', lambda k, d: {})("instruments", {}).get(symbol, {})
            base_wall_usd = instr_cfg.get("min_wall_value_usd", 50000) if instr_cfg else 50000
            session_mult = self._get_session_multipliers()
            k_wall = session_mult.get("k_wall", 2.0)
            min_wall_usd = base_wall_usd / k_wall  # ✅ Сессионная подстройка
            
            peak_vol = float(event.get("peak_volume", 0))
            wall_value_usd = price_f * peak_vol
            
            if wall_value_usd < min_wall_usd:
                self._log_autopsy("ZONE_REJECTED", {"price": price_f, "reason": "wall_value_too_low", "value": wall_value_usd})
                return

            atr = self._get_current_atr()
            if self._market_is_dead(now, atr, price_f):
                self._log_autopsy("ZONE_REJECTED", {"price": price_f, "reason": "dead_market"})
                return

            radius = max(self.zone_dedup_min_pct * price_f, self.zone_dedup_atr_mult * atr)
            near = self._find_near_zone(price_f, radius)
            if near is not None:
                near.peak_volume = max(near.peak_volume, peak_vol)
                self._log_autopsy("ZONE_REJECTED", {"price": price_f, "reason": "dedup"})
                return

            zone = GBZone(symbol=symbol, price=price_f, side=str(side), created_at=now, atr_at_creation=atr, peak_volume=peak_vol, score_multiplier=1.0)
            zone.bar_history = self.bar_history
            zone.departure_threshold = zone.calculate_departure_threshold(self.atr_multiplier)
            self.active_zones.append(zone)

            self._zone_creations.append(now)
            self._zone_creations = [t for t in self._zone_creations if (now - t).total_seconds() < 3600]
            
            logger.info(f"✅ [{symbol}] ZONE CREATED: {zone.id} ({zone.trade_side}) @ {price} | Peak Vol: {zone.peak_volume:.0f} | ATR: {atr:.3f} | Bars: {len(self.bar_history)}")
            self._log_autopsy("ZONE_CREATED", {"zone_id": zone.id, "price": price_f, "volume": zone.peak_volume, "side": zone.trade_side, "atr": atr, "bars_available": len(self.bar_history)})
            self._save_active_zones()

        elif evt_type == "WALL_PARTIALLY_FILLED":
            for z in self.active_zones:
                if z.price == price and z.side == side and z.status != ZoneStatus.INVALIDATED:
                    z.wall_status = "PARTIALLY_FILLED"; break
        elif evt_type == "WALL_GONE_PULL_EXCEEDED":
            for z in self.active_zones:
                if z.price == price and z.side == side:
                    z.wall_status = "GONE"; await self._invalidate_zone(z, "WALL_GONE"); break
        elif evt_type == "WALL_CONSUMED":
            for z in self.active_zones:
                if z.price == price and z.side == side:
                    z.wall_status = "CONSUMED"; await self._invalidate_zone(z, "WALL_CONSUMED"); break