"""
Тесты v4.0: свеча удара + подтверждение стаканом + знаковые дельты.
Запуск: python test_v4_impact.py
"""

import sys
import os
sys.path.insert(0, os.path.dirname(__file__))

from datetime import datetime, timezone
from analytics.golden_bounce.zone import GBZone
from analytics.golden_bounce.wall_tracker import WallPersistenceTracker


def test_impact_candle_short_valid():
    """SHORT: длинный верхний фитиль + медвежья свеча → должна быть свечой удара"""
    zone = GBZone(symbol="BTCUSDT", price=0.0, side="ask",
                  created_at=datetime.now(timezone.utc), atr_at_creation=100.0)
    bar = {"open": 47200, "high": 47300, "low": 47150, "close": 47180}
    # Фитиль = 47300 - max(47200, 47180) = 100 = 1.0 ATR >= 0.5 ATR ✓
    # Свеча медвежья (close < open) ✓
    assert zone.is_impact_candle(bar, atr=100.0, wick_atr_mult=0.5) is True
    assert zone.get_impact_level(bar) == 47300.0
    print("✅ test_impact_candle_short_valid")


def test_impact_candle_short_too_short_wick():
    """SHORT: фитиль меньше 0.5 ATR → НЕ свеча удара"""
    zone = GBZone(symbol="BTCUSDT", price=0.0, side="ask",
                  created_at=datetime.now(timezone.utc), atr_at_creation=100.0)
    bar = {"open": 47200, "high": 47230, "low": 47150, "close": 47180}
    # Фитиль = 47230 - 47200 = 30 < 50 (0.5 ATR) ✗
    assert zone.is_impact_candle(bar, atr=100.0, wick_atr_mult=0.5) is False
    print("✅ test_impact_candle_short_too_short_wick")


def test_impact_candle_short_bullish_reject():
    """SHORT: большой фитиль, но свеча бычья → НЕ свеча удара"""
    zone = GBZone(symbol="BTCUSDT", price=0.0, side="ask",
                  created_at=datetime.now(timezone.utc), atr_at_creation=100.0)
    bar = {"open": 47100, "high": 47300, "low": 47080, "close": 47250}
    # Фитиль = 47300 - 47250 = 50 = 0.5 ATR ✓
    # Но свеча бычья (close > open) и не дожи ✗
    assert zone.is_impact_candle(bar, atr=100.0, wick_atr_mult=0.5) is False
    print("✅ test_impact_candle_short_bullish_reject")


def test_impact_candle_long_valid():
    """LONG: длинный нижний фитиль + бычья свеча → должна быть свечой удара"""
    zone = GBZone(symbol="BTCUSDT", price=0.0, side="bid",
                  created_at=datetime.now(timezone.utc), atr_at_creation=100.0)
    bar = {"open": 47100, "high": 47200, "low": 46900, "close": 47150}
    # Фитиль = min(47100, 47150) - 46900 = 200 = 2.0 ATR >= 0.5 ATR ✓
    # Свеча бычья (close > open) ✓
    assert zone.is_impact_candle(bar, atr=100.0, wick_atr_mult=0.5) is True
    assert zone.get_impact_level(bar) == 46900.0
    print("✅ test_impact_candle_long_valid")


def test_impact_candle_doji_short():
    """SHORT: дожи с длинным фитилем → должна быть свечой удара"""
    zone = GBZone(symbol="BTCUSDT", price=0.0, side="ask",
                  created_at=datetime.now(timezone.utc), atr_at_creation=100.0)
    bar = {"open": 47200, "high": 47350, "low": 47190, "close": 47205}
    # Фитиль = 47350 - 47205 = 145 = 1.45 ATR ✓
    # Дожи: |close - open| = 5 < (350-190)*0.1 = 16 ✓
    assert zone.is_impact_candle(bar, atr=100.0, wick_atr_mult=0.5) is True
    print("✅ test_impact_candle_doji_short")


def test_confirm_wall_sufficient_volume():
    """Стакан с достаточным объёмом в окне → подтверждение"""
    tracker = WallPersistenceTracker({
        "min_consecutive_ticks": 2, "detect_window_sec": 1.0,
        "same_wall_price_tolerance_ticks": 5, "min_wall_duration_sec": 2.0,
        "half_life_sec": 25, "partial_fill_min_ratio": 0.25,
        "min_timeout_sec": 3, "max_timeout_sec": 8,
        "tape_window_ms": 400, "tape_price_tolerance_ticks": 3,
        "refill_ttl_sec": 60, "refill_boost_per_event": 0.25,
        "refill_boost_max": 2.0, "pull_cycle_demerit": 0.5, "max_pull_cycles": 3
    })
    
    # Снапшот: на уровне 47250 ± 10$ (окно 0.1 ATR при ATR=100) висит 1 BTC = 47250$
    snapshot = {
        "data": {
            "a": [["47245", "0.5"], ["47250", "0.3"], ["47255", "0.2"]],  # ask side
            "b": [["47200", "1.0"]]
        }
    }
    
    # Сумма: 0.5*47245 + 0.3*47250 + 0.2*47255 = 23622.5 + 14175 + 9451 = 47248.5$ >= 1500$ ✓
    result = tracker.confirm_wall_at_level(
        price=47250.0, snapshot=snapshot, atr=100.0,
        window_atr_mult=0.1, min_volume_usd=1500.0, side="ask"
    )
    assert result is True
    print("✅ test_confirm_wall_sufficient_volume")


def test_confirm_wall_insufficient_volume():
    """Стакан с малым объёмом → отказ"""
    tracker = WallPersistenceTracker({
        "min_consecutive_ticks": 2, "detect_window_sec": 1.0,
        "same_wall_price_tolerance_ticks": 5, "min_wall_duration_sec": 2.0,
        "half_life_sec": 25, "partial_fill_min_ratio": 0.25,
        "min_timeout_sec": 3, "max_timeout_sec": 8,
        "tape_window_ms": 400, "tape_price_tolerance_ticks": 3,
        "refill_ttl_sec": 60, "refill_boost_per_event": 0.25,
        "refill_boost_max": 2.0, "pull_cycle_demerit": 0.5, "max_pull_cycles": 3
    })
    
    snapshot = {
        "data": {
            "a": [["47250", "0.01"]],  # всего 472.5$ < 1500$
            "b": [["47200", "1.0"]]
        }
    }
    
    result = tracker.confirm_wall_at_level(
        price=47250.0, snapshot=snapshot, atr=100.0,
        window_atr_mult=0.1, min_volume_usd=1500.0, side="ask"
    )
    assert result is False
    print("✅ test_confirm_wall_insufficient_volume")


def test_confirm_wall_no_snapshot():
    """Пустой снапшот → отказ"""
    tracker = WallPersistenceTracker({
        "min_consecutive_ticks": 2, "detect_window_sec": 1.0,
        "same_wall_price_tolerance_ticks": 5, "min_wall_duration_sec": 2.0,
        "half_life_sec": 25, "partial_fill_min_ratio": 0.25,
        "min_timeout_sec": 3, "max_timeout_sec": 8,
        "tape_window_ms": 400, "tape_price_tolerance_ticks": 3,
        "refill_ttl_sec": 60, "refill_boost_per_event": 0.25,
        "refill_boost_max": 2.0, "pull_cycle_demerit": 0.5, "max_pull_cycles": 3
    })
    
    result = tracker.confirm_wall_at_level(
        price=47250.0, snapshot=None, atr=100.0,
        window_atr_mult=0.1, min_volume_usd=1500.0, side="ask"
    )
    assert result is False
    print("✅ test_confirm_wall_no_snapshot")


def test_delta_signs_short_correct():
    """SHORT: правильные знаки (bounce < 0, return > 0) → пройдено"""
    passed, reason = GBZone.check_delta_signs("SHORT", -500.0, 200.0)
    assert passed is True
    assert reason == "ok"
    print("✅ test_delta_signs_short_correct")


def test_delta_signs_short_wrong_bounce():
    """SHORT: неправильный знак bounce (>= 0) → отклонено"""
    passed, reason = GBZone.check_delta_signs("SHORT", 500.0, 200.0)
    assert passed is False
    assert "wrong_bounce_sign_short" in reason
    print("✅ test_delta_signs_short_wrong_bounce")


def test_delta_signs_short_wrong_return():
    """SHORT: неправильный знак return (<= 0) → отклонено"""
    passed, reason = GBZone.check_delta_signs("SHORT", -500.0, -200.0)
    assert passed is False
    assert "wrong_return_sign_short" in reason
    print("✅ test_delta_signs_short_wrong_return")


def test_delta_signs_long_correct():
    """LONG: правильные знаки (bounce > 0, return < 0) → пройдено"""
    passed, reason = GBZone.check_delta_signs("LONG", 500.0, -200.0)
    assert passed is True
    assert reason == "ok"
    print("✅ test_delta_signs_long_correct")


def test_delta_signs_long_wrong_bounce():
    """LONG: неправильный знак bounce (<= 0) → отклонено"""
    passed, reason = GBZone.check_delta_signs("LONG", -500.0, -200.0)
    assert passed is False
    assert "wrong_bounce_sign_long" in reason
    print("✅ test_delta_signs_long_wrong_bounce")


def test_delta_signs_long_wrong_return():
    """LONG: неправильный знак return (>= 0) → отклонено"""
    passed, reason = GBZone.check_delta_signs("LONG", 500.0, 200.0)
    assert passed is False
    assert "wrong_return_sign_long" in reason
    print("✅ test_delta_signs_long_wrong_return")


def test_impact_candle_atr_zero():
    """ATR = 0 → всегда False (защита от деления)"""
    zone = GBZone(symbol="BTCUSDT", price=0.0, side="ask",
                  created_at=datetime.now(timezone.utc), atr_at_creation=0.0)
    bar = {"open": 47200, "high": 47300, "low": 47150, "close": 47180}
    assert zone.is_impact_candle(bar, atr=0.0, wick_atr_mult=0.5) is False
    print("✅ test_impact_candle_atr_zero")


def test_impact_candle_short_doji_boundary():
    """SHORT: пограничный дожи — тело < 10% от range → должен пройти"""
    zone = GBZone(symbol="BTCUSDT", price=0.0, side="ask",
                  created_at=datetime.now(timezone.utc), atr_at_creation=100.0)
    # range = 200, 10% = 20, |close - open| = 5 < 20 → дожи ✓
    bar = {"open": 47200, "high": 47300, "low": 47100, "close": 47205}
    # Фитиль = 47300 - max(47200, 47205) = 95 >= 50 (0.5 ATR) ✓
    assert zone.is_impact_candle(bar, atr=100.0, wick_atr_mult=0.5) is True
    print("✅ test_impact_candle_short_doji_boundary")


if __name__ == "__main__":
    tests = [
        test_impact_candle_short_valid,
        test_impact_candle_short_too_short_wick,
        test_impact_candle_short_bullish_reject,
        test_impact_candle_long_valid,
        test_impact_candle_doji_short,
        test_confirm_wall_sufficient_volume,
        test_confirm_wall_insufficient_volume,
        test_confirm_wall_no_snapshot,
        test_delta_signs_short_correct,
        test_delta_signs_short_wrong_bounce,
        test_delta_signs_short_wrong_return,
        test_delta_signs_long_correct,
        test_delta_signs_long_wrong_bounce,
        test_delta_signs_long_wrong_return,
        test_impact_candle_atr_zero,
        test_impact_candle_short_doji_boundary,
    ]
    
    passed = 0
    failed = 0
    
    for test in tests:
        try:
            test()
            passed += 1
        except Exception as e:
            print(f"❌ {test.__name__}: {e}")
            failed += 1
    
    print(f"\n{'='*50}")
    print(f"Итого: {passed}/{passed+failed} тестов пройдено")
    if failed == 0:
        print("🎉 Все тесты прошли!")
    else:
        print(f"⚠️ {failed} тестов упали")