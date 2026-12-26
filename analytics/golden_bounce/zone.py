"""
GB Zone — торговая зона стратегии Golden Bounce.
Логика: ОТСКАК от стены (не пробой). Версия: Кумулятивная дельта + 48ч TTL.
v4.1: awaiting_confirmation (3 свечи) + буфер SL 0.3 ATR ниже swing.
"""

import math
import uuid
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone, timedelta
from enum import Enum
from typing import Optional, List, Dict, Any

logger = logging.getLogger("plato.zone")


class ZoneStatus(Enum):
    CONFIRMED = "CONFIRMED"
    DEPARTED = "DEPARTED"
    RETURNING = "RETURNING"
    SIGNAL_READY = "SIGNAL_READY"
    INVALIDATED = "INVALIDATED"


@dataclass
class GBZone:
    symbol: str
    price: float
    side: str
    created_at: datetime
    atr_at_creation: float

    id: str = field(default_factory=lambda: f"GB_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M')}_{uuid.uuid4().hex[:6]}")
    status: ZoneStatus = ZoneStatus.CONFIRMED

    peak_volume: float = 0.0
    score_multiplier: float = 1.0
    fill_refills: int = 0
    pull_cycles: int = 0
    wall_status: str = "CONFIRMED"
    invalidation_reason: Optional[str] = None

    departure_threshold: float = 0.0
    extreme_price: Optional[float] = None
    high_price: Optional[float] = None
    departure_confirmed_at: Optional[datetime] = None

    delta_recent: float = 0.0
    delta_pullback: float = 0.0
    delta_z_score: float = 0.0
    delta_short: float = 0.0
    absorption_score: float = 0.0
    cumulative_delta: float = 0.0
    delta_bounce_snapshot: float = 0.0
    
    # v4.0: знаковые дельты для различения sweep vs пробой
    delta_bounce_signed: float = 0.0
    delta_return_signed: float = 0.0
    
    wall_touch_time: Optional[datetime] = None
    corridor_entry_time: Optional[datetime] = None
    return_phase: int = 1
    trade_count: int = 0

    red_candles_below_wall: int = 0
    last_low_below_wall: float = 0.0
    bounce_confirmed_by_candles: bool = False

    ttl_seconds: float = 172800.0
    return_ttl_seconds: float = 3600.0
    return_window_pct: float = 0.005
    _last_return_check: Optional[datetime] = None

    bounce_start_time: Optional[datetime] = None
    bounce_confirmed: bool = False

    bar_history: List[Dict] = field(default_factory=list)

    orderbook_snapshot: Optional[Dict[str, Any]] = None
    last_rejection_reason: Optional[str] = None

    awaiting_corridor_exit: bool = False
    
    final_extreme_confirmed: bool = False
    final_extreme_price: Optional[float] = None
    
    order_placed: bool = False

    dar_at_phase1: float = 0.0

    # v4.1: подтверждение уровня свечи удара (3 свечи без пробоя)
    awaiting_confirmation: bool = True
    confirmation_bars: int = 0
    last_confirmation_bar_time: Optional[str] = None

    @property
    def trade_side(self) -> str:
        return "LONG" if self.side == "bid" else "SHORT"

    def add_bar(self, bar: Dict):
        self.bar_history.append(bar)
        if len(self.bar_history) > 200:
            self.bar_history = self.bar_history[-200:]

    # =================================================================
    # v4.0: Проверка свечи удара (impact candle)
    # =================================================================
    def is_impact_candle(self, bar: Dict, atr: float, wick_atr_mult: float = 0.5) -> bool:
        if atr <= 0:
            return False
        
        high = float(bar.get("high", 0))
        low = float(bar.get("low", 0))
        open_p = float(bar.get("open", 0))
        close = float(bar.get("close", 0))
        
        if high <= 0 or low <= 0:
            return False
        
        min_wick = atr * wick_atr_mult
        
        if self.side == "ask":
            body_top = max(open_p, close)
            upper_wick = high - body_top
            if upper_wick < min_wick:
                return False
            is_bearish = close <= open_p
            is_doji = abs(close - open_p) < (high - low) * 0.1
            return is_bearish or is_doji
        else:
            body_bottom = min(open_p, close)
            lower_wick = body_bottom - low
            if lower_wick < min_wick:
                return False
            is_bullish = close >= open_p
            is_doji = abs(close - open_p) < (high - low) * 0.1
            return is_bullish or is_doji

    def get_impact_level(self, bar: Dict) -> float:
        if self.side == "ask":
            return float(bar.get("high", self.price))
        else:
            return float(bar.get("low", self.price))

    # =================================================================
    # v4.1: Подтверждение уровня свечи удара (3 свечи без пробоя)
    # =================================================================
    def check_confirmation(self, bar: Dict, atr: float) -> str:
        """
        Проверяет подтверждение уровня свечи удара.
        Returns: 'confirmed', 'sweep', 'breakout', 'waiting'
        """
        # v4.1: проверяем, что свеча новая по time (timestamp закрытия)
        bar_time = bar.get("time")
        if bar_time and bar_time == self.last_confirmation_bar_time:
            return "waiting"  # Время не изменилось — свеча та же
        
        if self.side == "ask":  # SHORT
            if bar["close"] > self.price:
                self.last_confirmation_bar_time = bar_time
                return "breakout"
            elif bar["high"] > self.price:
                self.last_confirmation_bar_time = bar_time
                return "sweep"
            else:
                self.confirmation_bars += 1
                self.last_confirmation_bar_time = bar_time
                if self.confirmation_bars >= 3:
                    self.awaiting_confirmation = False
                    return "confirmed"
        else:  # LONG
            if bar["close"] < self.price:
                self.last_confirmation_bar_time = bar_time
                return "breakout"
            elif bar["low"] < self.price:
                self.last_confirmation_bar_time = bar_time
                return "sweep"
            else:
                self.confirmation_bars += 1
                self.last_confirmation_bar_time = bar_time
                if self.confirmation_bars >= 3:
                    self.awaiting_confirmation = False
                    return "confirmed"
        return "waiting"

    # =================================================================
    # Остальные методы
    # =================================================================
    def find_swing(self, n: int = 5, window: int = 48, lng: bool = True) -> Optional[float]:
        if len(self.bar_history) < 2 * n + 1:
            return None

        end = len(self.bar_history)
        search_start = max(n, end - window - n)
        search_end = end - n

        if search_end <= search_start:
            return None

        swings = []
        for i in range(search_start, search_end):
            if lng:
                current_low = self.bar_history[i]["low"]
                is_swing = all(
                    current_low <= self.bar_history[j]["low"]
                    for j in range(i - n, i + n + 1)
                    if j != i and 0 <= j < len(self.bar_history)
                )
                if is_swing:
                    swings.append(current_low)
            else:
                current_high = self.bar_history[i]["high"]
                is_swing = all(
                    current_high >= self.bar_history[j]["high"]
                    for j in range(i - n, i + n + 1)
                    if j != i and 0 <= j < len(self.bar_history)
                )
                if is_swing:
                    swings.append(current_high)

        return swings[-1] if swings else None

    def calculate_departure_threshold(self, atr_multiplier: float = 1.5) -> float:
        distance = atr_multiplier * self.atr_at_creation
        max_distance_pct = self.price * 0.04
        actual_distance = min(distance, max_distance_pct)
        return self.price - actual_distance if self.side == "bid" else self.price + actual_distance

    def check_bounce_candles(self, bar: Dict) -> bool:
        if self.status != ZoneStatus.CONFIRMED:
            return False

        logger.info(f"🕯️ [{self.symbol}] Zone {self.id} ({self.trade_side}) @ {self.price}: bar close={bar['close']}, open={bar['open']}, low={bar['low']}, high={bar['high']}, red_candles={self.red_candles_below_wall}")

        if self.side == "ask":
            if bar["close"] >= self.price:
                if self.red_candles_below_wall > 0:
                    logger.info(f"❌ [{self.symbol}] Zone {self.id}: свеча закрылась выше стены {self.price}, сброс счётчика")
                self.red_candles_below_wall = 0
                self.last_low_below_wall = 0.0
                return False

            if bar["close"] < bar["open"]:
                if self.last_low_below_wall == 0.0 or bar["low"] < self.last_low_below_wall:
                    self.red_candles_below_wall += 1
                    self.last_low_below_wall = bar["low"]
                    logger.info(f"📊 [{self.symbol}] Zone {self.id}: красная свеча #{self.red_candles_below_wall}, close={bar['close']:.5f}, low={bar['low']:.5f}")

                    if self.red_candles_below_wall >= 2:
                        self.bounce_confirmed_by_candles = True
                        logger.info(f"🎯 [{self.symbol}] Zone {self.id}: отскок подтверждён ({self.red_candles_below_wall} красных свечей)")
                        return True
                else:
                    logger.info(f"⚠️ [{self.symbol}] Zone {self.id}: минимум не обновлён ({bar['low']} >= {self.last_low_below_wall}), сброс")
                    self.red_candles_below_wall = 0
                    self.last_low_below_wall = 0.0
            elif bar["close"] > bar["open"]:
                logger.info(f"❌ [{self.symbol}] Zone {self.id}: зелёная свеча, сброс счётчика")
                self.red_candles_below_wall = 0
                self.last_low_below_wall = 0.0
            else:
                logger.info(f"⏸️ [{self.symbol}] Zone {self.id}: doji-свеча, пропускаем")

        else:
            if bar["close"] <= self.price:
                if self.red_candles_below_wall > 0:
                    logger.info(f"❌ [{self.symbol}] Zone {self.id}: свеча закрылась ниже стены {self.price}, сброс счётчика")
                self.red_candles_below_wall = 0
                self.last_low_below_wall = 0.0
                return False

            if bar["close"] > bar["open"]:
                if self.last_low_below_wall == 0.0 or bar["high"] > self.last_low_below_wall:
                    self.red_candles_below_wall += 1
                    self.last_low_below_wall = bar["high"]
                    logger.info(f"📊 [{self.symbol}] Zone {self.id}: зелёная свеча #{self.red_candles_below_wall}, close={bar['close']:.5f}, high={bar['high']:.5f}")

                    if self.red_candles_below_wall >= 2:
                        self.bounce_confirmed_by_candles = True
                        logger.info(f"🎯 [{self.symbol}] Zone {self.id}: отскок подтверждён ({self.red_candles_below_wall} зелёных свечей)")
                        return True
                else:
                    logger.info(f"⚠️ [{self.symbol}] Zone {self.id}: максимум не обновлён ({bar['high']} <= {self.last_low_below_wall}), сброс")
                    self.red_candles_below_wall = 0
                    self.last_low_below_wall = 0.0
            elif bar["close"] < bar["open"]:
                logger.info(f"❌ [{self.symbol}] Zone {self.id}: красная свеча, сброс счётчика")
                self.red_candles_below_wall = 0
                self.last_low_below_wall = 0.0
            else:
                logger.info(f"⏸️ [{self.symbol}] Zone {self.id}: doji-свеча, пропускаем")

        return False

    def check_departure(self, bar: Optional[Dict] = None,
                        min_departure_atr_mult: float = 0.8) -> bool:
        if self.status != ZoneStatus.CONFIRMED:
            return False

        if bar is not None:
            if self.check_bounce_candles(bar):
                self.departure_confirmed_at = datetime.now(timezone.utc)
                self.high_price = self.price
                self.delta_bounce_snapshot = self.cumulative_delta
                logger.info(f"✅ [{self.symbol}] Отскок подтверждён свечами: {self.id} ({self.red_candles_below_wall} свечей)")
                return True
            return False

        required_distance = min_departure_atr_mult * self.atr_at_creation
        max_distance_pct = self.price * 0.04
        actual_required = min(required_distance, max_distance_pct)

        if self.extreme_price is None:
            return False

        if self.side == "ask":
            current_distance = self.price - self.extreme_price
        else:
            current_distance = self.extreme_price - self.price

        if current_distance >= actual_required:
            self.departure_confirmed_at = datetime.now(timezone.utc)
            self.high_price = self.price
            self.delta_bounce_snapshot = self.cumulative_delta
            return True

        return False

    def calculate_return_bars(self) -> Optional[int]:
        if self.departure_confirmed_at is None or self.corridor_entry_time is None:
            return None

        seconds = (self.corridor_entry_time - self.departure_confirmed_at).total_seconds()
        if seconds < 0:
            logger.warning(f"⚠️ [{self.symbol}] Zone {self.id}: отрицательное время возврата {seconds:.0f}с")
            return None
        return max(1, int(seconds / 300))

    def calculate_bounce_to_return_ratio(self) -> Optional[float]:
        if self.departure_confirmed_at is None:
            return None
        if self.extreme_price is None:
            return None
        if self.created_at is None:
            return None

        bounce_distance = abs(self.extreme_price - self.price)
        if bounce_distance == 0:
            return None

        bounce_seconds = (self.departure_confirmed_at - self.created_at).total_seconds()
        if bounce_seconds <= 0:
            return None

        bounce_bars = bounce_seconds / 300.0
        if bounce_bars == 0:
            return None

        return_bars = self.calculate_return_bars()
        if return_bars is None:
            return None

        if return_bars == 0:
            return 0.0

        if return_bars < 0:
            return None

        bounce_velocity = bounce_distance / bounce_bars / self.atr_at_creation
        return_velocity = bounce_distance / return_bars / self.atr_at_creation

        if return_velocity == 0:
            return None

        return bounce_velocity / return_velocity

    def update_cumulative_delta(self, signed_delta: float):
        self.cumulative_delta += signed_delta

    def update_delta_metrics(self, delta_recent: float, delta_short: float, gross_60: float):
        self.delta_recent = delta_recent
        self.delta_short = delta_short
        self.delta_z_score = (delta_recent / math.sqrt(gross_60)) if gross_60 > 0 else 0.0

        if self.high_price is not None and self.extreme_price is not None:
            price_range = abs(self.high_price - self.extreme_price)
            if price_range > 0 and self.atr_at_creation > 0:
                normalized_range = price_range / self.atr_at_creation
                self.absorption_score = abs(self.delta_pullback) / normalized_range

    def is_expired(self, now: Optional[datetime] = None) -> bool:
        now = now or datetime.now(timezone.utc)
        return (now - self.created_at).total_seconds() > self.ttl_seconds

    def is_return_expired(self, now: Optional[datetime] = None) -> bool:
        if self.departure_confirmed_at is None:
            return False
        now = now or datetime.now(timezone.utc)
        return (now - self.departure_confirmed_at).total_seconds() > self.return_ttl_seconds

    def calculate_return_delta(self) -> float:
        return self.cumulative_delta - self.delta_bounce_snapshot

    def set_orderbook_snapshot(self, snapshot: Dict[str, Any]):
        self.orderbook_snapshot = snapshot

    def reset_for_rearm(self):
        self.status = ZoneStatus.CONFIRMED
        self.return_phase = 1
        self.red_candles_below_wall = 0
        self.last_low_below_wall = 0.0
        self.bounce_confirmed_by_candles = False
        self.departure_confirmed_at = None
        self.extreme_price = None
        self.high_price = None
        self.delta_pullback = 0.0
        self.delta_bounce_snapshot = self.cumulative_delta
        self.delta_bounce_signed = 0.0
        self.delta_return_signed = 0.0
        self.wall_touch_time = None
        self.corridor_entry_time = None
        self.orderbook_snapshot = None
        self.last_rejection_reason = None
        self.awaiting_corridor_exit = False
        self.final_extreme_confirmed = False
        self.final_extreme_price = None
        self.order_placed = False
        self.dar_at_phase1 = 0.0
        # v4.1: сброс подтверждения
        self.awaiting_confirmation = True
        self.confirmation_bars = 0
        self.last_confirmation_bar_time = None

    def find_cluster_boundary(self, tick_size: float, cfg: Optional[dict] = None,
                              start_price: Optional[float] = None,
                              scan_side: Optional[str] = None) -> Optional[float]:
        logger.info(f"🔎 [{self.symbol}] find_cluster_boundary вызван: side={self.side}, snapshot={'есть' if self.orderbook_snapshot else 'НЕТ'}, start={start_price}, scan={scan_side}")

        if not self.orderbook_snapshot:
            logger.info(f"⚠️ [{self.symbol}] find_cluster_boundary прерван: snapshot пустой")
            return None

        if cfg is None:
            cfg = {}

        window_width_pct = cfg.get("window_width_pct", 0.001)
        min_window_ticks = cfg.get("min_window_ticks", 5)
        max_window_ticks = cfg.get("max_window_ticks", 20)
        volume_threshold_mult = cfg.get("volume_threshold_mult", 2.5)
        min_cluster_volume_usd = cfg.get("min_cluster_volume_usd", 20000)

        max_distance_atr_mult = cfg.get("max_distance_atr_mult", 3.0)
        max_distance_pct = cfg.get("max_cluster_distance_pct", 0.02)
        atr = cfg.get("atr")

        data = self.orderbook_snapshot.get("data", {})
        side_key_raw = scan_side if scan_side else self.side
        side_key = 'a' if side_key_raw == 'ask' else 'b'
        levels = data.get(side_key, [])

        logger.info(f"🔍 [{self.symbol}] find_cluster_boundary: ищем в ключе '{side_key}', найдено уровней: {len(levels)}")

        if not levels:
            logger.info(f"⚠️ [{self.symbol}] find_cluster_boundary прерван: уровней нет в ключе '{side_key}'. Доступные ключи: {list(data.keys())}")
            return None

        parsed_levels = [(float(p), float(v)) for p, v in levels]

        effective_start = start_price if start_price is not None else self.price

        start_idx = 0
        if scan_side == "ask" or (scan_side is None and self.side == "ask"):
            for i, (p, v) in enumerate(parsed_levels):
                if p >= effective_start:
                    start_idx = i
                    break
        else:
            for i, (p, v) in enumerate(parsed_levels):
                if p <= effective_start:
                    start_idx = i
                    break

        if atr and atr > 0:
            max_distance = min(atr * max_distance_atr_mult, effective_start * max_distance_pct)
        else:
            max_distance = effective_start * max_distance_pct

        logger.info(f"📏 [{self.symbol}] scan window: {max_distance:.4f} "
                    f"(atr×{max_distance_atr_mult}={atr * max_distance_atr_mult if atr else 'N/A'}, "
                    f"pct×{max_distance_pct}={effective_start * max_distance_pct:.4f})")

        window_width_ticks = max(min_window_ticks,
                                  min(max_window_ticks,
                                      int(effective_start * window_width_pct / tick_size)))
        window_width_price = window_width_ticks * tick_size

        logger.info(f"📐 [{self.symbol}] window width: {window_width_ticks} ticks ({window_width_price:.4f})")

        best_window = None
        best_volume_usd = 0.0
        all_window_volumes = []

        for i in range(start_idx, len(parsed_levels)):
            price, vol = parsed_levels[i]

            if abs(price - effective_start) > max_distance:
                break

            window_levels = []
            for j in range(i, len(parsed_levels)):
                p2, v2 = parsed_levels[j]
                if abs(p2 - price) <= window_width_price:
                    window_levels.append((p2, v2))
                else:
                    break

            if len(window_levels) < min_window_ticks:
                continue

            window_volume_usd = sum(v * p for p, v in window_levels)
            all_window_volumes.append(window_volume_usd)

            if window_volume_usd > best_volume_usd:
                best_window = window_levels
                best_volume_usd = window_volume_usd

        if not best_window:
            logger.info(f"⚠️ [{self.symbol}] find_cluster_boundary: окна не найдены")
            return None

        if len(all_window_volumes) > 0:
            median_volume = sorted(all_window_volumes)[len(all_window_volumes) // 2]
            threshold_volume = median_volume * volume_threshold_mult

            logger.info(f"📊 [{self.symbol}] best window: vol=${best_volume_usd:.0f}, "
                       f"median=${median_volume:.0f}, threshold=${threshold_volume:.0f}")

            if best_volume_usd < threshold_volume:
                logger.info(f"⚠️ [{self.symbol}] find_cluster_boundary: объём окна ${best_volume_usd:.0f} < порога ${threshold_volume:.0f}")
                return None

            if best_volume_usd < min_cluster_volume_usd:
                logger.info(f"⚠️ [{self.symbol}] find_cluster_boundary: объём окна ${best_volume_usd:.0f} < минимума ${min_cluster_volume_usd}")
                return None

        far_edge_price = best_window[-1][0]
        near_edge_price = best_window[0][0]
        width_ticks = len(best_window)

        logger.info(f"🔍 [{self.symbol}] Cluster boundary at {far_edge_price:.4f}, "
                   f"vol=${best_volume_usd:.0f}, width={width_ticks} ticks, "
                   f"near={near_edge_price:.4f}, far={far_edge_price:.4f}")

        return far_edge_price

    def _check_opposite_cluster(self, entry_price: float, tp1: float, tp2: float,
                                tick_size: float, cfg: Optional[dict] = None,
                                cluster_sl_cfg: Optional[dict] = None) -> dict:
        result = {
            "found": False,
            "price": None,
            "volume_usd": 0.0,
            "tp1_blocked": False,
            "tp2_shift": None,
            "skip_reason": None
        }

        if not self.orderbook_snapshot:
            result["skip_reason"] = "no_snapshot"
            return result

        if cluster_sl_cfg is None:
            cluster_sl_cfg = {}
        tp_buffer_ticks = cluster_sl_cfg.get("tp_buffer_ticks", 3)

        opposite_side = "ask" if self.side == "bid" else "bid"

        data = self.orderbook_snapshot.get("data", {})
        opposite_levels = data.get(opposite_side, [])
        if not opposite_levels:
            result["skip_reason"] = "no_opposite_levels"
            return result

        best_opposite_price = float(opposite_levels[0][0])

        cluster_price = self.find_cluster_boundary(
            tick_size, cfg,
            start_price=best_opposite_price,
            scan_side=opposite_side
        )

        if cluster_price is None:
            return result

        result["found"] = True
        result["price"] = cluster_price
        result["volume_usd"] = 0.0

        buffer_price = tp_buffer_ticks * tick_size

        if self.side == "bid":
            cluster_near_edge = cluster_price - buffer_price

            if cluster_near_edge <= tp1:
                result["tp1_blocked"] = True
                logger.info(f"🚫 [{self.symbol}] TP1 blocked by opposite cluster at {cluster_price:.4f}")
            elif cluster_near_edge < tp2:
                result["tp2_shift"] = cluster_near_edge
                logger.info(f"📉 [{self.symbol}] TP2 shifted from {tp2:.4f} to {cluster_near_edge:.4f} "
                            f"(opposite cluster at {cluster_price:.4f})")
        else:
            cluster_near_edge = cluster_price + buffer_price

            if cluster_near_edge >= tp1:
                result["tp1_blocked"] = True
                logger.info(f"🚫 [{self.symbol}] TP1 blocked by opposite cluster at {cluster_price:.4f}")
            elif cluster_near_edge > tp2:
                result["tp2_shift"] = cluster_near_edge
                logger.info(f"📈 [{self.symbol}] TP2 shifted from {tp2:.4f} to {cluster_near_edge:.4f} "
                            f"(opposite cluster at {cluster_price:.4f})")

        return result

    def _calculate_cluster_sl(self, current_entry_price: float, cluster_boundary_price: float,
                            tick_size: float, atr: float, cfg: Optional[dict] = None,
                            cluster_search_cfg: Optional[dict] = None) -> Optional[dict]:
        self.last_rejection_reason = None

        if atr is None or atr <= 0:
            logger.info(f"⚠️ [{self.symbol}] Cluster SL skipped: ATR not ready (atr={atr})")
            return None

        if cfg is None:
            cfg = {}
        buffer_atr_mult = cfg.get("buffer_atr_mult", 0.1)
        buffer_min_ticks = cfg.get("buffer_min_ticks", 3)
        tp1_mult = cfg.get("tp1_mult", 1.0)
        tp2_mult = cfg.get("tp2_mult", 2.0)
        min_distance_atr_mult = cfg.get("min_distance_atr_mult", 1.2)

        buffer_price = max(buffer_atr_mult * atr, buffer_min_ticks * tick_size)

        lng = self.side == "bid"
        if lng:
            sl = cluster_boundary_price - buffer_price
            if sl >= current_entry_price:
                self.last_rejection_reason = "cluster_sl_above_entry"
                logger.warning(f"⚠️ [{self.symbol}] Cluster SL >= entry for LONG, invalid")
                return None
            sl_distance = current_entry_price - sl
            tp1 = current_entry_price + sl_distance * tp1_mult
            tp2 = current_entry_price + sl_distance * tp2_mult
        else:
            sl = cluster_boundary_price + buffer_price
            if sl <= current_entry_price:
                self.last_rejection_reason = "cluster_sl_below_entry"
                logger.warning(f"⚠️ [{self.symbol}] Cluster SL <= entry for SHORT, invalid")
                return None
            sl_distance = sl - current_entry_price
            tp1 = current_entry_price - sl_distance * tp1_mult
            tp2 = current_entry_price - sl_distance * tp2_mult

        min_sl_distance = min_distance_atr_mult * atr
        if sl_distance < min_sl_distance:
            logger.info(f"⚠️ [{self.symbol}] Cluster SL too close: {sl_distance:.4f} < {min_sl_distance:.4f} "
                        f"({min_distance_atr_mult} ATR), fallback to swing")
            return None

        if lng:
            sl = math.floor(sl / tick_size) * tick_size
        else:
            sl = math.ceil(sl / tick_size) * tick_size

        logger.info(f"🛡️ [{self.symbol}] Cluster SL: {sl:.4f} (boundary={cluster_boundary_price:.4f}, "
                    f"buffer={buffer_price:.4f}, distance={sl_distance:.4f} = {sl_distance/atr:.2f} ATR)")

        opposite_result = self._check_opposite_cluster(
            current_entry_price, tp1, tp2, tick_size,
            cfg=cluster_search_cfg, cluster_sl_cfg=cfg
        )

        if opposite_result.get("skip_reason"):
            logger.info(f"ℹ️ [{self.symbol}] Opposite cluster check skipped: {opposite_result['skip_reason']}")
        else:
            if opposite_result.get("tp1_blocked"):
                self.last_rejection_reason = "tp1_blocked_by_opposite_cluster"
                logger.warning(f"🚫 [{self.symbol}] Trade rejected: TP1 blocked by opposite cluster")
                return None

            tp2_shift = opposite_result.get("tp2_shift")
            if tp2_shift is not None:
                tp2 = tp2_shift

                if lng and tp2 <= tp1:
                    self.last_rejection_reason = "tp2_shifted_below_tp1"
                    logger.warning(f"🚫 [{self.symbol}] Trade rejected: shifted TP2 ({tp2:.4f}) <= TP1 ({tp1:.4f})")
                    return None
                if not lng and tp2 >= tp1:
                    self.last_rejection_reason = "tp2_shifted_above_tp1"
                    logger.warning(f"🚫 [{self.symbol}] Trade rejected: shifted TP2 ({tp2:.4f}) >= TP1 ({tp1:.4f})")
                    return None

                if lng:
                    tp2 = math.floor(tp2 / tick_size) * tick_size
                else:
                    tp2 = math.ceil(tp2 / tick_size) * tick_size

                rr_after_shift = abs(tp2 - current_entry_price) / sl_distance
                if rr_after_shift < 1.5:
                    self.last_rejection_reason = "rr_too_low_after_cluster_adjust"
                    logger.warning(f"🚫 [{self.symbol}] Trade rejected: R:R after shift = {rr_after_shift:.2f} < 1.5")
                    return None

                logger.info(f"✅ [{self.symbol}] TP2 shifted to {tp2:.4f}, R:R after shift = {rr_after_shift:.2f}")

        return {
            "entry": current_entry_price,
            "sl": sl,
            "tp1": tp1,
            "tp2": tp2,
            "risk_per_unit": sl_distance,
            "departure_abs": abs(self.price - (self.extreme_price or self.price)),
            "sl_source": "cluster",
            "cluster_boundary_price": cluster_boundary_price,
            "opposite_cluster_found": opposite_result.get("found", False),
            "opposite_cluster_price": opposite_result.get("price"),
            "tp2_shifted": opposite_result.get("tp2_shift") is not None
        }

    def calculate_sl_tp(self, current_entry_price: float, sl_buffer_pct: float = 0.002,
                        tp1_fraction: float = 0.5, swing_sl_cfg: Optional[dict] = None,
                        atr: float = 0.0, cluster_boundary_price: Optional[float] = None,
                        tick_size: float = 0.01, cluster_sl_cfg: Optional[dict] = None,
                        cluster_search_cfg: Optional[dict] = None) -> Optional[dict]:
        cluster_sl_shadow_price: Optional[float] = None

        if (cluster_boundary_price is not None and cluster_sl_cfg
                and cluster_sl_cfg.get("enabled", False)):
            cluster_result = self._calculate_cluster_sl(
                current_entry_price, cluster_boundary_price, tick_size, atr,
                cfg=cluster_sl_cfg, cluster_search_cfg=cluster_search_cfg
            )
            if cluster_result:
                cluster_result["sl_source"] = "cluster"
                return cluster_result

        if (cluster_boundary_price is not None and cluster_sl_cfg
                and not cluster_sl_cfg.get("enabled", False)):
            shadow_result = self._calculate_cluster_sl(
                current_entry_price, cluster_boundary_price, tick_size, atr,
                cfg=cluster_sl_cfg, cluster_search_cfg=cluster_search_cfg
            )
            if shadow_result:
                cluster_sl_shadow_price = shadow_result["sl"]
                logger.info(
                    f"👻 [{self.symbol}] SHADOW cluster SL: {cluster_sl_shadow_price:.4f} "
                    f"(boundary={cluster_boundary_price:.4f}) — не используется, идёт Swing"
                )

        if swing_sl_cfg and swing_sl_cfg.get("enabled", False) and atr > 0:
            swing_result = self._calculate_sl_tp_swing(current_entry_price, swing_sl_cfg, atr, tick_size)
            if swing_result:
                if cluster_sl_shadow_price is not None:
                    swing_result["cluster_sl_shadow"] = cluster_sl_shadow_price
                swing_result["sl_source"] = "swing"
                swing_result["cluster_boundary_price"] = cluster_boundary_price
                return swing_result

        legacy_result = self._calculate_sl_tp_legacy(
            current_entry_price, sl_buffer_pct,
            tp1_mult=swing_sl_cfg.get("tp1_mult", 1.0) if swing_sl_cfg else 1.0,
            tp2_mult=swing_sl_cfg.get("tp2_mult", 2.0) if swing_sl_cfg else 2.0,
            tick_size=tick_size,
            atr=atr
        )
        if legacy_result:
            legacy_result["sl_source"] = "legacy"
            if cluster_sl_shadow_price is not None:
                legacy_result["cluster_sl_shadow"] = cluster_sl_shadow_price
            legacy_result["cluster_boundary_price"] = cluster_boundary_price
        return legacy_result

    def _calculate_sl_tp_swing(self, current_entry_price: float, cfg: dict, atr: float,
                            tick_size: float = 0.01) -> Optional[dict]:
        lng = self.side == "bid"
        n = cfg.get("swing_n", 3)
        window = cfg.get("swing_window", 48)
        sl_buffer_atr_mult = cfg.get("sl_buffer_atr_mult", 0.5)
        tp1_mult = cfg.get("tp1_mult", 1.0)
        tp2_mult = cfg.get("tp2_mult", 2.0)
        
        # v4.1: дополнительный буфер для защиты от выбивания на swing low
        additional_buffer_atr = 0.3

        swing = self.find_swing(n, window, lng)
        if swing is None:
            logger.warning(f"⚠️ [{self.symbol}] Swing not found, falling back to legacy SL")
            return self._calculate_sl_tp_legacy(
                current_entry_price, 0.002,
                tp1_mult=tp1_mult,
                tp2_mult=tp2_mult,
                tick_size=tick_size,
                atr=atr
            )

        if lng:
            sl = swing - (sl_buffer_atr_mult + additional_buffer_atr) * atr
            if sl >= current_entry_price:
                logger.warning(f"⚠️ [{self.symbol}] Swing SL >= entry for LONG, invalid")
                return None
            sl_distance = current_entry_price - sl
            tp1 = current_entry_price + sl_distance * tp1_mult
            tp2 = current_entry_price + sl_distance * tp2_mult
        else:
            sl = swing + (sl_buffer_atr_mult + additional_buffer_atr) * atr
            if sl <= current_entry_price:
                logger.warning(f"⚠️ [{self.symbol}] Swing SL <= entry for SHORT, invalid")
                return None
            sl_distance = sl - current_entry_price
            tp1 = current_entry_price - sl_distance * tp1_mult
            tp2 = current_entry_price - sl_distance * tp2_mult

        logger.info(f"🎯 [{self.symbol}] SWING SL: swing={swing:.4f}, SL={sl:.4f}, TP1={tp1:.4f}, TP2={tp2:.4f} "
                    f"(buffer={(sl_buffer_atr_mult + additional_buffer_atr):.2f} ATR)")

        departure_abs = abs(self.price - (self.extreme_price or self.price))

        return {
            "entry": current_entry_price,
            "sl": sl,
            "tp1": tp1,
            "tp2": tp2,
            "risk_per_unit": sl_distance,
            "departure_abs": departure_abs
        }

    def _calculate_sl_tp_legacy(self, current_entry_price: float, sl_buffer_pct: float,
                                tp1_mult: float = 1.0, tp2_mult: float = 2.0,
                                tick_size: float = 0.01, atr: float = 0.0) -> Optional[dict]:
        if self.high_price is None or self.price is None or self.extreme_price is None:
            return None

        departure_abs = abs(self.price - self.extreme_price)
        buffer = max(self.price * sl_buffer_pct, 0.01)

        lng = self.side == "bid"
        if lng:
            sl = self.price - buffer
            sl_distance = current_entry_price - sl
            if sl_distance <= 0:
                logger.warning(f"⚠️ [{self.symbol}] Legacy SL >= entry for LONG, invalid")
                return None
            tp1 = current_entry_price + sl_distance * tp1_mult
            tp2 = current_entry_price + sl_distance * tp2_mult
        else:
            sl = self.price + buffer
            sl_distance = sl - current_entry_price
            if sl_distance <= 0:
                logger.warning(f"⚠️ [{self.symbol}] Legacy SL <= entry for SHORT, invalid")
                return None
            tp1 = current_entry_price - sl_distance * tp1_mult
            tp2 = current_entry_price - sl_distance * tp2_mult

        if tp1_mult < 1.0:
            logger.warning(f"⚠️ [{self.symbol}] Legacy SL: tp1_mult={tp1_mult:.2f} < 1.0, invalid")
            return None

        if lng:
            sl = math.floor(sl / tick_size) * tick_size
            tp1 = math.ceil(tp1 / tick_size) * tick_size
            tp2 = math.ceil(tp2 / tick_size) * tick_size
        else:
            sl = math.ceil(sl / tick_size) * tick_size
            tp1 = math.floor(tp1 / tick_size) * tick_size
            tp2 = math.floor(tp2 / tick_size) * tick_size

        if atr > 0:
            logger.info(f"🎯 [{self.symbol}] LEGACY SL: sl={sl:.4f}, TP1={tp1:.4f}, TP2={tp2:.4f}, "
                        f"distance={sl_distance:.4f} ({sl_distance/atr:.2f} ATR)")
        else:
            logger.info(f"🎯 [{self.symbol}] LEGACY SL: sl={sl:.4f}, TP1={tp1:.4f}, TP2={tp2:.4f}, "
                        f"distance={sl_distance:.4f}")

        return {
            "entry": current_entry_price,
            "sl": sl,
            "tp1": tp1,
            "tp2": tp2,
            "risk_per_unit": sl_distance,
            "departure_abs": departure_abs,
            "sl_source": "legacy"
        }

    # =================================================================
    # v4.0: Проверка знаков дельт (sweep vs пробой)
    # =================================================================
    @staticmethod
    def check_delta_signs(trade_side: str, delta_bounce_signed: float, 
                          delta_return_signed: float) -> tuple:
        if trade_side == "SHORT":
            if delta_bounce_signed >= 0:
                return False, f"wrong_bounce_sign_short (delta={delta_bounce_signed:+.2f} >= 0)"
            if delta_return_signed <= 0:
                return False, f"wrong_return_sign_short (delta={delta_return_signed:+.2f} <= 0)"
        else:
            if delta_bounce_signed <= 0:
                return False, f"wrong_bounce_sign_long (delta={delta_bounce_signed:+.2f} <= 0)"
            if delta_return_signed >= 0:
                return False, f"wrong_return_sign_long (delta={delta_return_signed:+.2f} >= 0)"
        return True, "ok"

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "symbol": self.symbol,
            "price": self.price,
            "side": self.side,
            "trade_side": self.trade_side,
            "status": self.status.value,
            "peak_volume": self.peak_volume,
            "score_multiplier": self.score_multiplier,
            "atr_at_creation": self.atr_at_creation,
            "departure_threshold": self.departure_threshold,
            "extreme_price": self.extreme_price,
            "high_price": self.high_price,
            "departure_confirmed_at": self.departure_confirmed_at.isoformat() if self.departure_confirmed_at else None,
            "delta_pullback": round(self.delta_pullback, 2),
            "delta_recent": round(self.delta_recent, 2),
            "delta_z_score": round(self.delta_z_score, 2),
            "delta_short": round(self.delta_short, 2),
            "cumulative_delta": round(self.cumulative_delta, 2),
            "delta_bounce_snapshot": round(self.delta_bounce_snapshot, 2),
            "delta_bounce_signed": round(self.delta_bounce_signed, 2),
            "delta_return_signed": round(self.delta_return_signed, 2),
            "absorption_score": round(self.absorption_score, 2),
            "fill_refills": self.fill_refills,
            "pull_cycles": self.pull_cycles,
            "wall_status": self.wall_status,
            "invalidation_reason": self.invalidation_reason,
            "created_at": self.created_at.isoformat(),
            "return_bars": self.calculate_return_bars(),
            "return_delta": round(self.calculate_return_delta(), 2),
            "red_candles_below_wall": self.red_candles_below_wall,
            "last_low_below_wall": self.last_low_below_wall,
            "bounce_confirmed_by_candles": self.bounce_confirmed_by_candles,
            "corridor_entry_time": self.corridor_entry_time.isoformat() if self.corridor_entry_time else None,
            "wall_touch_time": self.wall_touch_time.isoformat() if self.wall_touch_time else None,
            "return_phase": self.return_phase,
            "trade_count": self.trade_count,
            "ttl_seconds": self.ttl_seconds,
            "return_ttl_seconds": self.return_ttl_seconds,
            "awaiting_corridor_exit": self.awaiting_corridor_exit,
            "final_extreme_confirmed": self.final_extreme_confirmed,
            "final_extreme_price": self.final_extreme_price,
            "order_placed": self.order_placed,
            "dar_at_phase1": round(self.dar_at_phase1, 2),
            # v4.1: подтверждение уровня
            "awaiting_confirmation": self.awaiting_confirmation,
            "confirmation_bars": self.confirmation_bars,
            "last_confirmation_bar_time": self.last_confirmation_bar_time,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "GBZone":
        def parse_dt(val):
            if val is None:
                return None
            if isinstance(val, datetime):
                return val
            try:
                return datetime.fromisoformat(val)
            except (ValueError, TypeError):
                return None

        status_val = data.get("status", "CONFIRMED")
        try:
            status = ZoneStatus(status_val)
        except ValueError:
            status = ZoneStatus.CONFIRMED

        zone = cls(
            symbol=data["symbol"],
            price=data["price"],
            side=data["side"],
            created_at=parse_dt(data.get("created_at")) or datetime.now(timezone.utc),
            atr_at_creation=data.get("atr_at_creation", 0.0),
            id=data.get("id", f"GB_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M')}_{uuid.uuid4().hex[:6]}"),
            status=status,
            peak_volume=data.get("peak_volume", 0.0),
            score_multiplier=data.get("score_multiplier", 1.0),
            fill_refills=data.get("fill_refills", 0),
            pull_cycles=data.get("pull_cycles", 0),
            wall_status=data.get("wall_status", "CONFIRMED"),
            invalidation_reason=data.get("invalidation_reason"),
            departure_threshold=data.get("departure_threshold", 0.0),
            extreme_price=data.get("extreme_price"),
            high_price=data.get("high_price"),
            departure_confirmed_at=parse_dt(data.get("departure_confirmed_at")),
            delta_recent=data.get("delta_recent", 0.0),
            delta_pullback=data.get("delta_pullback", 0.0),
            delta_z_score=data.get("delta_z_score", 0.0),
            delta_short=data.get("delta_short", 0.0),
            absorption_score=data.get("absorption_score", 0.0),
            cumulative_delta=data.get("cumulative_delta", 0.0),
            delta_bounce_snapshot=data.get("delta_bounce_snapshot", 0.0),
            delta_bounce_signed=data.get("delta_bounce_signed", 0.0),
            delta_return_signed=data.get("delta_return_signed", 0.0),
            wall_touch_time=parse_dt(data.get("wall_touch_time")),
            corridor_entry_time=parse_dt(data.get("corridor_entry_time")),
            return_phase=data.get("return_phase", 1),
            trade_count=data.get("trade_count", 0),
            red_candles_below_wall=data.get("red_candles_below_wall", 0),
            last_low_below_wall=data.get("last_low_below_wall", 0.0),
            bounce_confirmed_by_candles=data.get("bounce_confirmed_by_candles", False),
            ttl_seconds=data.get("ttl_seconds", 172800.0),
            return_ttl_seconds=data.get("return_ttl_seconds", 3600.0),
            return_window_pct=data.get("return_window_pct", 0.005),
            bounce_start_time=parse_dt(data.get("bounce_start_time")),
            bounce_confirmed=data.get("bounce_confirmed", False),
            bar_history=data.get("bar_history", []),
            orderbook_snapshot=data.get("orderbook_snapshot"),
            last_rejection_reason=data.get("last_rejection_reason"),
            awaiting_corridor_exit=data.get("awaiting_corridor_exit", False),
            final_extreme_confirmed=data.get("final_extreme_confirmed", False),
            final_extreme_price=data.get("final_extreme_price"),
            order_placed=data.get("order_placed", False),
            dar_at_phase1=data.get("dar_at_phase1", 0.0),
            # v4.1: подтверждение уровня
            awaiting_confirmation=data.get("awaiting_confirmation", True),
            confirmation_bars=data.get("confirmation_bars", 0),
            last_confirmation_bar_time=data.get("last_confirmation_bar_time"),
        )
        return zone