"""
Golden Bounce Strategy.
Версия: v4.0 (Шаг 3 — знаковые дельты + DAR со знаком)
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
        
        self._1min_candles: List[Dict] = []
        self._last_5min_boundary: int = 0
        
        self.swing_sl_cfg = self.config.get("trading", {}).get("swing_sl", {})
        self.min_sl_distance_atr_mult = float(self.swing_sl_cfg.get("min_sl_distance_atr_mult", 0.5))
        self.instrument_filters = self.config.get("trading", {}).get("instrument_filters", {})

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
        
        self.min_return_bars = int(health.get("min_return_bars", 1))
        
        self.min_sl_distance_ticks = int(health.get("min_sl_distance_ticks", 10))
        self.min_tp1_distance_ticks = int(health.get("min_tp1_distance_ticks", 5))
        
        self.sl_buffer_pct = float(health.get("sl_buffer_pct", 0.002))
        self.min_bounce_to_return_ratio = float(health.get("min_bounce_to_return_ratio", 0.0))
        self.return_filter_enabled = health.get("return_filter_enabled", True)
        self.tp1_fraction = float(health.get("tp1_fraction", 0.5))
        
        self.min_zone_volume = float(health.get("min_zone_volume", 50.0))
        self.min_dar_ratio = float(health.get("min_dar_ratio", 1.5))

        self.impact_wick_atr_mult = float(health.get("impact_wick_atr_mult", 0.5))
        self.wall_confirmation_window_atr_mult = float(health.get("wall_confirmation_window_atr_mult", 0.1))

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

        self._load_active_zones()

        logger.info(f"✨ [{self.symbol}] GoldenBounceStrategy initialized (v4.0 — знаковые дельты)")


    def _load_active_zones(self):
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
            
            ttl_seconds = 172800.0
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
                    zone.return_phase = z_data.get("return_phase", 1)
                    if "dar_at_phase1" in z_data:
                        zone.dar_at_phase1 = float(z_data["dar_at_phase1"])
                    if "delta_bounce_signed" in z_data:
                        zone.delta_bounce_signed = float(z_data["delta_bounce_signed"])
                    if "delta_return_signed" in z_data:
                        zone.delta_return_signed = float(z_data["delta_return_signed"])
                    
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
        zone.reset_for_rearm()
        logger.info(f"🔁 [{self.symbol}] REARMED: {zone.id} ({zone.trade_side}) @ {zone.price} | "
                    f"trades={zone.trade_count}/{self.max_trades_per_zone} | {reason}")
        self._log_autopsy("ZONE_REARMED", {"zone_id": zone.id, "trades": zone.trade_count, "reason": reason})

    async def _cancel_order_and_kill_zone(self, zone: GBZone, reason: str):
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

        self._log_autopsy("ZONE_KILLED", {"zone_id": zone.id, "reason": reason, "trades": zone.trade_count})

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
                "red_candles_below_wall": z.red_candles_below_wall,
                "bounce_confirmed_by_candles": z.bounce_confirmed_by_candles,
                "corridor_entry_time": z.corridor_entry_time.isoformat() if z.corridor_entry_time else None,
                "wall_touch_time": z.wall_touch_time.isoformat() if z.wall_touch_time else None,
                "dar_at_phase1": round(getattr(z, 'dar_at_phase1', 0.0), 2),
                "delta_bounce_signed": round(getattr(z, 'delta_bounce_signed', 0.0), 2),
                "delta_return_signed": round(getattr(z, 'delta_return_signed', 0.0), 2),
            } for z in self.active_zones]
            with open(zones_file, "w", encoding="utf-8") as f: json.dump(zones_data, f, indent=2, ensure_ascii=False, default=str)
        except Exception as e: logger.error(f"Ошибка записи active_zones: {e}")

    def _update_bar_history(self, ts_ms: int, price: float):
        if price <= 0 or ts_ms <= 0:
            return
        
        min_time_ms = (ts_ms // 60000) * 60000
        
        if not self._1min_candles or self._1min_candles[-1]["time"] < min_time_ms:
            self._1min_candles.append({
                "time": min_time_ms, "open": price, "high": price, "low": price, "close": price
            })
        else:
            last_1min = self._1min_candles[-1]
            last_1min["high"] = max(last_1min["high"], price)
            last_1min["low"] = min(last_1min["low"], price)
            last_1min["close"] = price
        
        if len(self._1min_candles) > 10:
            self._1min_candles = self._1min_candles[-10:]

        current_5min_boundary = (ts_ms // 300000) * 300000
        
        if self._last_5min_boundary == 0:
            self._last_5min_boundary = current_5min_boundary
            return
        
        if current_5min_boundary > self._last_5min_boundary:
            start_time = self._last_5min_boundary
            end_time = current_5min_boundary
            
            candles_in_window = [c for c in self._1min_candles if start_time <= c["time"] < end_time]
            
            if candles_in_window:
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

                for zone in self.active_zones:
                    if zone.status == ZoneStatus.CONFIRMED:
                        # v4.1: не проверяем отскок, пока уровень не подтверждён (3 свечи)
                        if zone.awaiting_confirmation:
                            continue
                        if zone.check_departure(agg_candle, self._get_min_departure_atr_mult()):
                            dept = abs(zone.price - (zone.extreme_price or zone.price))
                            logger.info(f"📉 [{self.symbol}] ZONE DEPARTED: {zone.id} ({zone.trade_side}) @ {zone.price} | Extreme: {zone.extreme_price} | Dept: {dept:.2f}")
                            zone.status = ZoneStatus.DEPARTED
                        else:
                            logger.info(f"⏳ [{self.symbol}] Zone {zone.id} ({zone.trade_side}) @ {zone.price}: отскок не подтверждён (red_candles={zone.red_candles_below_wall})")
                
                current_atr = self._get_current_atr()
                now = datetime.now(timezone.utc)
                self._check_impact_candle_and_create_zone(agg_candle, current_atr, now)
            
            self._last_5min_boundary = current_5min_boundary

    def _check_impact_candle_and_create_zone(self, agg_candle: Dict, current_atr: float, now: datetime):
        # v4.0: отладка
        logger.info(f"🔍 [{self.symbol}] _check_impact_candle: atr={current_atr:.4f}, "
                f"snapshot={'есть' if self._latest_ob_snapshot else 'НЕТ'}, "
                f"candle O={agg_candle.get('open')}, H={agg_candle.get('high')}, "
                f"L={agg_candle.get('low')}, C={agg_candle.get('close')}")
        
        if current_atr <= 0:
            logger.info(f"⚠️ [{self.symbol}] Пропуск: ATR={current_atr}")
            return
        
        if not self._latest_ob_snapshot:
            logger.info(f"⚠️ [{self.symbol}] Пропуск: нет snapshot стакана")
            return
        
        instr_cfg = self.config.get("instruments", {}).get(self.symbol, {})
        min_wall_usd = instr_cfg.get("min_wall_value_usd", 1500)
        
        short_zone = GBZone(symbol=self.symbol, price=0.0, side="ask", 
                           created_at=now, atr_at_creation=current_atr)
        if short_zone.is_impact_candle(agg_candle, current_atr, self.impact_wick_atr_mult):
            impact_level = short_zone.get_impact_level(agg_candle)
            
            radius = max(self.zone_dedup_min_pct * impact_level, self.zone_dedup_atr_mult * current_atr)
            if self._find_near_zone(impact_level, radius) is not None:
                return
            
            confirmed, volume_usd = self.wall_tracker.confirm_wall_at_level(
                price=impact_level,
                snapshot=self._latest_ob_snapshot,
                atr=current_atr,
                window_atr_mult=self.wall_confirmation_window_atr_mult,
                min_volume_usd=min_wall_usd,
                side="ask"
            )

            if confirmed:
                # v4.1: Сначала создаём зону с уровнем impact candle
                zone = GBZone(
                    symbol=self.symbol,
                    price=impact_level,
                    side="ask",
                    created_at=now,
                    atr_at_creation=current_atr,
                    peak_volume=volume_usd / impact_level if impact_level > 0 else 0.0,
                )
                zone.bar_history = list(self.bar_history)

                # v4.1: Проверяем наличие swing high рядом с impact level (SHORT)
                # Если swing структурно лучше (выше) и в пределах 0.5 ATR, используем его
                if current_atr > 0:
                    tolerance_atr = 0.5
                    swing = zone.find_swing(n=3, window=48, lng=False)
                    if swing is not None and swing > impact_level:
                        if (swing - impact_level) <= (tolerance_atr * current_atr):
                            logger.info(f"🎯 [{self.symbol}] Swing high найден: {swing:.4f} (вместо impact {impact_level:.4f}), разница {swing - impact_level:.4f} <= {tolerance_atr * current_atr:.4f} ATR")
                            zone.price = swing

                zone.departure_threshold = zone.calculate_departure_threshold(self.atr_multiplier)
                self.active_zones.append(zone)
                
                self._zone_creations.append(now)
                self._zone_creations = [t for t in self._zone_creations if (now - t).total_seconds() < 3600]
                
                logger.info(f"✅ [{self.symbol}] IMPACT ZONE CREATED (SHORT): {zone.id} @ {impact_level:.4f} "
                           f"(wick={agg_candle['high'] - max(agg_candle['open'], agg_candle['close']):.4f}, "
                           f"ATR={current_atr:.4f}, confirmed by OB)")
                self._log_autopsy("ZONE_CREATED", {
                    "zone_id": zone.id, "price": impact_level, "side": "SHORT",
                    "atr": current_atr, "source": "impact_candle"
                })
                self._save_active_zones()
                return
        
        long_zone = GBZone(symbol=self.symbol, price=0.0, side="bid",
                          created_at=now, atr_at_creation=current_atr)
        if long_zone.is_impact_candle(agg_candle, current_atr, self.impact_wick_atr_mult):
            impact_level = long_zone.get_impact_level(agg_candle)
            
            radius = max(self.zone_dedup_min_pct * impact_level, self.zone_dedup_atr_mult * current_atr)
            if self._find_near_zone(impact_level, radius) is not None:
                return
            
            confirmed, volume_usd = self.wall_tracker.confirm_wall_at_level(
                price=impact_level,
                snapshot=self._latest_ob_snapshot,
                atr=current_atr,
                window_atr_mult=self.wall_confirmation_window_atr_mult,
                min_volume_usd=min_wall_usd,
                side="bid"
            )
            
            if confirmed:
                # v4.1: Сначала создаём зону с уровнем impact candle
                zone = GBZone(
                    symbol=self.symbol,
                    price=impact_level,
                    side="bid",
                    created_at=now,
                    atr_at_creation=current_atr,
                    peak_volume=volume_usd / impact_level if impact_level > 0 else 0.0,
                )
                zone.bar_history = list(self.bar_history)

                # v4.1: Проверяем наличие swing low рядом с impact level (LONG)
                # Если swing структурно лучше (ниже) и в пределах 0.5 ATR, используем его
                if current_atr > 0:
                    tolerance_atr = 0.5
                    swing = zone.find_swing(n=3, window=48, lng=True)
                    if swing is not None and swing < impact_level:
                        if (impact_level - swing) <= (tolerance_atr * current_atr):
                            logger.info(f"🎯 [{self.symbol}] Swing low найден: {swing:.4f} (вместо impact {impact_level:.4f}), разница {impact_level - swing:.4f} <= {tolerance_atr * current_atr:.4f} ATR")
                            zone.price = swing

                zone.departure_threshold = zone.calculate_departure_threshold(self.atr_multiplier)
                self.active_zones.append(zone)
                
                self._zone_creations.append(now)
                self._zone_creations = [t for t in self._zone_creations if (now - t).total_seconds() < 3600]
                
                logger.info(f"✅ [{self.symbol}] IMPACT ZONE CREATED (LONG): {zone.id} @ {impact_level:.4f} "
                           f"(wick={min(agg_candle['open'], agg_candle['close']) - agg_candle['low']:.4f}, "
                           f"ATR={current_atr:.4f}, confirmed by OB)")
                self._log_autopsy("ZONE_CREATED", {
                    "zone_id": zone.id, "price": impact_level, "side": "LONG",
                    "atr": current_atr, "source": "impact_candle"
                })
                self._save_active_zones()

    async def _on_trade_tape(self, trades: List[Dict]):
        try:
            if not hasattr(self, '_tap_call_count'):
                self._tap_call_count = 0
            self._tap_call_count += 1
            
            if self._tap_call_count <= 5:
                logger.info(f"📡 [{self.symbol}] _on_trade_tape вызван #{self._tap_call_count}")
            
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
            
            if self._tap_call_count % 10 == 0:
                logger.info(f"📊 [{self.symbol}] Статистика _on_trade_tape: обработано={processed}, пропущено(ts)={skipped_ts}, пропущено(side)={skipped_side}")
                    
        except Exception as e:
            logger.error(f"❌ [{self.symbol}] Ошибка в _on_trade_tape: {e}", exc_info=True)

    async def _on_orderbook(self, snapshot: Dict[str, Any]):
        try:
            msg_type = snapshot.get("type", "delta")

            if msg_type == "snapshot" or self._latest_ob_snapshot is None:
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
                delta_data = snapshot.get("data", {})
                book = self._latest_ob_snapshot.setdefault("data", {})

                for side in ("b", "a"):
                    if side not in delta_data:
                        continue

                    levels_map = {str(p): str(v) for p, v in book.get(side, [])}

                    for price, vol in delta_data[side]:
                        p_key = str(price)
                        if float(vol) == 0.0:
                            levels_map.pop(p_key, None)
                        else:
                            levels_map[p_key] = str(vol)

                    updated = [[p, v] for p, v in levels_map.items()]
                    updated.sort(key=lambda x: float(x[0]), reverse=(side == "b"))
                    book[side] = updated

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
                # v4.1: проверка подтверждения уровня свечи удара (3 свечи без пробоя)
                if zone.awaiting_confirmation:
                    # v4.1: проверяем, что прошло достаточно времени с момента создания зоны
                    # (минимум 3 свечи = 15 минут)
                    seconds_since_creation = (now - zone.created_at).total_seconds()
                    if seconds_since_creation < 900:  # 15 минут
                        continue  # Ждём, пока не пройдёт 15 минут
                    
                    # Берём последнюю свечу из истории зоны
                    last_bar = zone.bar_history[-1] if zone.bar_history else None
                    if last_bar is not None:
                        result = zone.check_confirmation(last_bar, current_atr)
                        if result == "breakout":
                            logger.info(f"⛔ [{self.symbol}] Zone {zone.id} пробита во время подтверждения, удаляем")
                            await self._invalidate_zone(zone, "CONFIRMATION_BREAKOUT")
                            continue
                        elif result == "confirmed":
                            logger.info(f"✅ [{self.symbol}] Zone {zone.id} подтверждена ({zone.confirmation_bars} свечей без пробоя)")
                        elif result == "sweep":
                            logger.info(f"🔄 [{self.symbol}] Zone {zone.id}: свип уровня при подтверждении, ждём дальше (bars={zone.confirmation_bars})")
                        else:
                            logger.info(f"⏳ [{self.symbol}] Zone {zone.id}: ожидание подтверждения (bars={zone.confirmation_bars}/3)")
                    # Пока awaiting_confirmation=True — не переходим в DEPARTED
                    continue

                # Старая логика для подтверждённых зон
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
                    if zone.order_placed:
                        bounce_delta = abs(zone.delta_bounce_snapshot)
                        return_delta = abs(zone.cumulative_delta - zone.delta_bounce_snapshot)
                        dar = bounce_delta / max(return_delta, 1.0)
                        
                        if dar < 1.0:
                            logger.info(f"⛔ [{self.symbol}] DELTA_KILL: Zone {zone.id} DAR={dar:.2f} < 1.0, отменяем ордер")
                            await self._cancel_order_and_kill_zone(zone, "DELTA_KILL")
                        continue

                    tick_size_map = {"SOLUSDT": 0.01, "BTCUSDT": 0.1, "ETHUSDT": 0.01,
                                     "LINKUSDT": 0.001, "BNBUSDT": 0.01, "AVAXUSDT": 0.001, "XRPUSDT": 0.0001}
                    tick_size = tick_size_map.get(self.symbol, 0.01)

                    if zone.high_price is None:
                        zone.high_price = zone.price
                    hp: float = zone.high_price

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
                                logger.info(f"🎯 [{self.symbol}] Zone {zone.id} FINAL EXTREME (SHORT): {zone.final_extreme_price:.4f}")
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
                                logger.info(f"🎯 [{self.symbol}] Zone {zone.id} FINAL EXTREME (LONG): {zone.final_extreme_price:.4f}")
                                continue
                            else:
                                continue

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

                        zone.dar_at_phase1 = dar
                        zone.return_phase = 2
                        logger.info(f"✅ [{self.symbol}] Фаза 1 пройдена: DAR={dar:.2f}, переходим к Фазе 2")

                    phase2_width = max(current_atr * 0.5, tick_size * 5)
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
                        logger.info(f"🔄 [{self.symbol}] Zone {zone.id} отклонена фильтрами, возвращена в DEPARTED")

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
                self._log_autopsy("SIGNAL_REJECTED", {"zone_id": zone.id, "reason": "return_bars_filter", "return_bars": return_bars, "threshold": threshold})
                logger.info(f"⏱️ [{self.symbol}] RETURN_BARS FILTER: {return_bars} > {threshold}, reject")
                return False
            return True
        
        elif filter_type == "delta_agree":
            return_delta = zone.calculate_return_delta()
            if zone.trade_side == "LONG":
                if return_delta <= threshold:
                    self._log_autopsy("SIGNAL_REJECTED", {"zone_id": zone.id, "reason": "delta_agree_filter", "return_delta": return_delta})
                    logger.info(f"📉 [{self.symbol}] DELTA_AGREE FILTER (LONG): delta={return_delta:.2f} <= {threshold}, reject")
                    return False
            else:
                if return_delta >= -threshold:
                    self._log_autopsy("SIGNAL_REJECTED", {"zone_id": zone.id, "reason": "delta_agree_filter", "return_delta": return_delta})
                    logger.info(f"📈 [{self.symbol}] DELTA_AGREE FILTER (SHORT): delta={return_delta:.2f} >= {-threshold}, reject")
                    return False
            return True
        
        return True

    async def _evaluate_signal(self, zone: GBZone, current_price: float):
        try:
            now = datetime.now(timezone.utc)

            if self._last_signal_attempt is not None and (now - self._last_signal_attempt).total_seconds() < self.signal_cooldown_sec:
                self._log_autopsy("SIGNAL_REJECTED", {"zone_id": zone.id, "reason": "cooldown"})
                return False

            if self.monitor is not None and self.monitor.has_active_position(self.symbol):
                self._log_autopsy("SIGNAL_REJECTED", {"zone_id": zone.id, "reason": "position_exists_on_exchange"})
                return False

            return_bars = zone.calculate_return_bars()
            if return_bars is not None and return_bars < self.min_return_bars:
                self._log_autopsy("SIGNAL_REJECTED", {"zone_id": zone.id, "reason": "return_too_fast", "return_bars": return_bars})
                logger.info(f"⏳ [{self.symbol}] RETURN_BARS FILTER: {return_bars} < {self.min_return_bars}, reject")
                return False

            if getattr(self, 'return_filter_enabled', True):
                ratio = zone.calculate_bounce_to_return_ratio()
                if ratio is not None:
                    if ratio < self.min_bounce_to_return_ratio:
                        self._log_autopsy("SIGNAL_REJECTED", {"zone_id": zone.id, "reason": "weak_bounce_strong_return", "ratio": round(ratio, 2)})
                        logger.info(f"⚠️ [{self.symbol}] BOUNCE_RATIO FILTER: ratio={ratio:.2f} < {self.min_bounce_to_return_ratio}, reject")
                        return False

            if self.monitor is not None and self.max_active_per_symbol > 0:
                from execution.passport_manager import is_terminal
                active = sum(1 for p in getattr(self.monitor, "active_passports", []) if getattr(p, "symbol", None) == self.symbol and not is_terminal(getattr(p, "status", "CLOSED")))
                if active >= self.max_active_per_symbol:
                    self._log_autopsy("SIGNAL_REJECTED", {"zone_id": zone.id, "reason": "soft_guard"})
                    return False

            wall_status = self._get_wall_status(zone)
            if wall_status in ("GONE", "CONSUMED"):
                await self._invalidate_zone(zone, "WALL_GONE" if wall_status == "GONE" else "WALL_CONSUMED")
                return False

            if not self._check_instrument_filter(zone):
                return False

            current_atr = self._get_current_atr()
            if current_atr <= 0:
                current_atr = 0.5
            
            instr_cfg = self.config.get("instruments", {}).get(self.symbol, {})
            min_wall_usd = instr_cfg.get("min_wall_value_usd", 1500)
            zone_volume_usd = zone.peak_volume * zone.price

            if zone_volume_usd < min_wall_usd:
                self._log_autopsy("SIGNAL_REJECTED", {"zone_id": zone.id, "reason": "zone_volume_too_low_usd", "zone_volume_usd": round(zone_volume_usd, 2)})
                logger.info(f"⚠️ [{self.symbol}] ЗОНА ОТКЛОНЕНА: объём стены ${zone_volume_usd:.0f} < ${min_wall_usd:.0f}")
                return False

            # =================================================================
            # v4.0: Знаковые дельты + DAR со знаком
            # =================================================================
            # delta_bounce_signed = дельта в фазе отскока (от создания зоны до departure)
            # delta_return_signed = дельта в фазе возврата (от departure до сейчас)
            delta_bounce_signed = zone.delta_bounce_snapshot
            delta_return_signed = zone.cumulative_delta - zone.delta_bounce_snapshot
            
            delta_bounce = abs(delta_bounce_signed)
            delta_return = abs(delta_return_signed)
            
            extreme = zone.extreme_price if zone.extreme_price else zone.price
            departure_usd = abs(extreme - zone.price)
            departure_atr_mult = departure_usd / current_atr
            
            min_absolute_delta = max(10.0, current_atr * 0.05)
            
            if delta_bounce < min_absolute_delta and departure_atr_mult < 2.0:
                self._log_autopsy("SIGNAL_REJECTED", {"zone_id": zone.id, "reason": "weak_bounce_absolute"})
                return False

            delta_bounce_usd = delta_bounce * zone.price
            normalized_bounce = delta_bounce_usd / current_atr
            
            if normalized_bounce < 0.5:
                self._log_autopsy("SIGNAL_REJECTED", {"zone_id": zone.id, "reason": "weak_bounce_normalized"})
                return False

            # v4.0: Проверка знаков дельт (sweep vs пробой)
            # Для SHORT: отскок вниз (delta_bounce < 0), возврат вверх (delta_return > 0)
            # Для LONG: отскок вверх (delta_bounce > 0), возврат вниз (delta_return < 0)
            if zone.trade_side == "SHORT":
                if delta_bounce_signed >= 0:
                    self._log_autopsy("SIGNAL_REJECTED", {
                        "zone_id": zone.id,
                        "reason": "wrong_bounce_sign_short",
                        "delta_bounce_signed": round(delta_bounce_signed, 2)
                    })
                    logger.info(f"⚠️ [{self.symbol}] ЗОНА ОТКЛОНЕНА: неправильный знак отскока для SHORT (delta={delta_bounce_signed:.2f} >= 0)")
                    return False
                if delta_return_signed <= 0:
                    self._log_autopsy("SIGNAL_REJECTED", {
                        "zone_id": zone.id,
                        "reason": "wrong_return_sign_short",
                        "delta_return_signed": round(delta_return_signed, 2)
                    })
                    logger.info(f"⚠️ [{self.symbol}] ЗОНА ОТКЛОНЕНА: неправильный знак возврата для SHORT (delta={delta_return_signed:.2f} <= 0)")
                    return False
            else:  # LONG
                if delta_bounce_signed <= 0:
                    self._log_autopsy("SIGNAL_REJECTED", {
                        "zone_id": zone.id,
                        "reason": "wrong_bounce_sign_long",
                        "delta_bounce_signed": round(delta_bounce_signed, 2)
                    })
                    logger.info(f"⚠️ [{self.symbol}] ЗОНА ОТКЛОНЕНА: неправильный знак отскока для LONG (delta={delta_bounce_signed:.2f} <= 0)")
                    return False
                if delta_return_signed >= 0:
                    self._log_autopsy("SIGNAL_REJECTED", {
                        "zone_id": zone.id,
                        "reason": "wrong_return_sign_long",
                        "delta_return_signed": round(delta_return_signed, 2)
                    })
                    logger.info(f"⚠️ [{self.symbol}] ЗОНА ОТКЛОНЕНА: неправильный знак возврата для LONG (delta={delta_return_signed:.2f} >= 0)")
                    return False

            # DAR со знаком: модуль для силы, знаки уже проверены выше
            dar_ratio = delta_bounce / max(delta_return, 1.0)
            dar_at_phase1 = getattr(zone, 'dar_at_phase1', dar_ratio)
            effective_dar = max(dar_ratio, dar_at_phase1)
            
            if effective_dar < self.min_dar_ratio:
                self._log_autopsy("SIGNAL_REJECTED", {
                    "zone_id": zone.id,
                    "reason": "aggressive_return_dar",
                    "effective_dar": round(effective_dar, 2),
                    "delta_bounce_signed": round(delta_bounce_signed, 2),
                    "delta_return_signed": round(delta_return_signed, 2)
                })
                logger.info(f"⚠️ [{self.symbol}] ЗОНА ОТКЛОНЕНА: слабый DAR (eval={dar_ratio:.2f}, phase1={dar_at_phase1:.2f}, effective={effective_dar:.2f}) < {self.min_dar_ratio}")
                return False
                
            if delta_return < 10.0:
                logger.info(f"🎯 [{self.symbol}] Zone {zone.id} ИДЕАЛЬНЫЙ РЕТЕСТ: delta_return={delta_return:.1f}")
                
            logger.info(f"✅ [{self.symbol}] Zone {zone.id} ФИЛЬТР ДЕЛЬТЫ ПРОЙДЕН: "
                       f"bounce={delta_bounce:.1f} (sign={delta_bounce_signed:+.1f}), "
                       f"return={delta_return:.1f} (sign={delta_return_signed:+.1f}), "
                       f"DAR={effective_dar:.2f}")

            if self._latest_ob_snapshot:
                if hasattr(zone, 'set_orderbook_snapshot'):
                    zone.set_orderbook_snapshot(self._latest_ob_snapshot)

            tick_size_map = {"SOLUSDT": 0.01, "BTCUSDT": 0.1, "ETHUSDT": 0.01, "LINKUSDT": 0.001, "BNBUSDT": 0.01, "AVAXUSDT": 0.001, "XRPUSDT": 0.0001}
            tick_size = tick_size_map.get(self.symbol, 0.01)
            
            gb_cfg = self.config.get("trading", {}).get("strategies", {}).get("golden_bounce", {})
            risk_cfg = gb_cfg.get("risk_management", {})
            offset_ticks = risk_cfg.get("entry_offset_ticks", 0)

            if zone.trade_side == "LONG":
                entry_price = zone.price + (tick_size * offset_ticks)
            else:
                entry_price = zone.price - (tick_size * offset_ticks)

            cluster_search_cfg = self.config.get("trading", {}).get("cluster_search", {})
            cluster_sl_cfg = self.config.get("trading", {}).get("cluster_sl", {})
            instr_cfg = self.config.get("instruments", {}).get(self.symbol, {})

            cluster_cfg = {
                **cluster_search_cfg, **cluster_sl_cfg,
                "atr": current_atr,
                "min_cluster_volume_usd": instr_cfg.get("min_cluster_volume_usd", 20000),
            }

            cluster_boundary_price = zone.find_cluster_boundary(tick_size, cluster_cfg)
            zone.bar_history = self.bar_history
            
            levels = zone.calculate_sl_tp(
                entry_price, self.sl_buffer_pct, self.tp1_fraction,
                swing_sl_cfg=self.swing_sl_cfg, atr=current_atr,
                cluster_boundary_price=cluster_boundary_price, tick_size=tick_size,
                cluster_sl_cfg=cluster_sl_cfg, cluster_search_cfg=cluster_cfg
            )
            
            if levels is None:
                rejection_reason = getattr(zone, "last_rejection_reason", None) or "invalid_risk"
                self._log_autopsy("SIGNAL_REJECTED", {"zone_id": zone.id, "reason": rejection_reason})
                zone.last_rejection_reason = None
                return False

            max_distance_atr_mult = cluster_sl_cfg.get("max_distance_atr_mult", 3.0)
            max_distance_pct = cluster_sl_cfg.get("max_cluster_distance_pct", 0.02)

            sl_source = levels.get("sl_source", "unknown")
            sl_dist = abs(levels["entry"] - levels["sl"])
            final_sl_dist_atr = sl_dist / current_atr if current_atr > 0 else 0
            final_sl_dist_pct = sl_dist / entry_price if entry_price > 0 else 0

            logger.info(f"📏 [{self.symbol}] SL distance: {sl_dist:.4f} ({final_sl_dist_atr:.1f} ATR, {final_sl_dist_pct:.2%}), source={sl_source}")

            sl_too_far = (final_sl_dist_atr > max_distance_atr_mult or final_sl_dist_pct > max_distance_pct)

            if sl_too_far:
                if sl_source == "cluster":
                    logger.info(f"⚠️ [{self.symbol}] Cluster SL too far, trying swing fallback")
                    levels = zone.calculate_sl_tp(
                        entry_price, self.sl_buffer_pct, self.tp1_fraction,
                        swing_sl_cfg=self.swing_sl_cfg, atr=current_atr,
                        cluster_boundary_price=None, tick_size=tick_size,
                        cluster_sl_cfg=cluster_sl_cfg, cluster_search_cfg=cluster_cfg
                    )
                    if levels is None:
                        self._log_autopsy("SIGNAL_REJECTED", {"zone_id": zone.id, "reason": "sl_too_far_both"})
                        return False
                    sl_source = "swing"
                    sl_dist = abs(levels["entry"] - levels["sl"])
                    final_sl_dist_atr = sl_dist / current_atr if current_atr > 0 else 0
                    final_sl_dist_pct = sl_dist / entry_price if entry_price > 0 else 0
                    if final_sl_dist_atr > max_distance_atr_mult or final_sl_dist_pct > max_distance_pct:
                        self._log_autopsy("SIGNAL_REJECTED", {"zone_id": zone.id, "reason": "sl_too_far_both"})
                        return False
                else:
                    self._log_autopsy("SIGNAL_REJECTED", {"zone_id": zone.id, "reason": "sl_too_far"})
                    return False

            sl_dist = abs(levels["entry"] - levels["sl"])
            tp1_dist = abs(levels["tp1"] - levels["entry"])
            tp2_dist = abs(levels["tp2"] - levels["entry"])

            if sl_dist <= 0:
                self._log_autopsy("SIGNAL_REJECTED", {"zone_id": zone.id, "reason": "zero_sl_distance"})
                return False

            final_sl_dist_atr = sl_dist / current_atr if current_atr > 0 else 0
            if final_sl_dist_atr < self.min_sl_distance_atr_mult:
                self._log_autopsy("SIGNAL_REJECTED", {"zone_id": zone.id, "reason": "sl_too_close_to_entry"})
                return False

            sl_dist_ticks = sl_dist / tick_size
            if sl_dist_ticks < self.min_sl_distance_ticks:
                self._log_autopsy("SIGNAL_REJECTED", {"zone_id": zone.id, "reason": "sl_too_close_ticks"})
                return False
            
            tp1_dist_ticks = tp1_dist / tick_size
            if tp1_dist_ticks < self.min_tp1_distance_ticks:
                self._log_autopsy("SIGNAL_REJECTED", {"zone_id": zone.id, "reason": "tp1_too_close_ticks"})
                return False

            rr_ratio = tp2_dist / sl_dist
            if rr_ratio < self.min_rr_ratio:
                self._log_autopsy("SIGNAL_REJECTED", {"zone_id": zone.id, "reason": "poor_RR_ratio"})
                return False

            rr_tp1 = tp1_dist / sl_dist
            if rr_tp1 < 1.0:
                self._log_autopsy("SIGNAL_REJECTED", {"zone_id": zone.id, "reason": "rr_tp1_too_low"})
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
                self._log_autopsy("SIGNAL_REJECTED", {"zone_id": zone.id, "reason": "risk_limit_exceeded"})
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
            logger.info(f"🛡️ [{self.symbol}] early_BE: {be_price:.4f} (offset={be_offset:.4f})")

            rr_tp1 = abs(tp1_price - entry_price) / sl_dist if sl_dist > 0 else 0.0
            rr_tp2 = abs(tp2_price - entry_price) / sl_dist if sl_dist > 0 else 0.0

            passport = TradePassport(
                signal_id=zone.id, strategy="GoldenBounce", signal_source=SignalSource.TEST,
                symbol=self.symbol, side=zone.trade_side, entry_price=entry_price,
                sl_price=sl_price, tp1_price=tp1_price, tp2_price=tp2_price,
                be_price=be_price, planned_size=size, position_size=size,
                target_risk_usdt=risk_usd, status="IDLE",
                rr_tp1=round(rr_tp1, 2), rr_tp2=round(rr_tp2, 2),
                zone_price=zone.price, zone_side=zone.side, zone_volume=zone.peak_volume,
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

            limit_price = zone.price + (tick_size * offset_ticks) if zone.trade_side == "LONG" else zone.price - (tick_size * offset_ticks)
            limit_price = round(limit_price / tick_size) * tick_size

            rr_ratio = abs(tp2_price - entry_price) / risk_per_unit if risk_per_unit > 0 else 0
            logger.info(f"🎯 [{self.symbol}] SIGNAL GENERATED: {zone.id} | {zone.trade_side} @ {entry_price:.2f} | SL: {sl_price:.2f} | TP1: {tp1_price:.2f} | TP2: {tp2_price:.2f} | R:R={rr_ratio:.2f}")

            await self.bus.publish("EXEC:NEW_TRADE", passport)
            logger.info(f"📋 [{self.symbol}] Passport registered in PositionMonitor")

            if self.om:
                try:
                    await self.om.place_entry_order(passport, limit_price=str(limit_price), timeout_seconds=int(self.entry_order_ttl_sec), zone_id=zone.id)
                    zone.order_placed = True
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

        if price is None or side is None:
            return
        
        logger.info(f"🧱 [{symbol}] WALL EVENT: {evt_type} @ {price} ({side})")

        # v4.0: отключено создание зон через WALL_CONFIRMED
        # Теперь зоны создаются только через _check_impact_candle_and_create_zone
        # (свеча удара + подтверждение стаканом)
        if evt_type == "WALL_CONFIRMED":
            logger.info(f"⚠️ [{symbol}] WALL_CONFIRMED пропущен — v4.0 использует только impact candle")
            return

        # Остальные события работают с существующими зонами (созданными через impact candle)
        if evt_type == "WALL_PARTIALLY_FILLED":
            for z in self.active_zones:
                if z.price == price and z.side == side and z.status != ZoneStatus.INVALIDATED:
                    z.wall_status = "PARTIALLY_FILLED"
                    break
        elif evt_type == "WALL_GONE_PULL_EXCEEDED":
            for z in self.active_zones:
                if z.price == price and z.side == side:
                    z.wall_status = "GONE"
                    await self._invalidate_zone(z, "WALL_GONE")
                    break
        elif evt_type == "WALL_CONSUMED":
            for z in self.active_zones:
                if z.price == price and z.side == side:
                    z.wall_status = "CONSUMED"
                    await self._invalidate_zone(z, "WALL_CONSUMED")
                    break