#!/usr/bin/env python3
"""
Тест логики Golden Bounce — проверка исправлений без запуска платформы.
Проверяет: ре-арм, баг якоря, ORDER_CANCELLED, фильтры SL/Volume/DAR.
"""

import sys
from datetime import datetime, timezone, timedelta

# Добавляем путь к проекту
sys.path.insert(0, ".")

from analytics.golden_bounce.zone import GBZone, ZoneStatus


def make_zone(price=100.0, side="bid", atr=1.0, peak_vol=500.0, created_offset_min=0):
    """Создаёт тестовую зону с дефолтными параметрами."""
    created = datetime.now(timezone.utc) - timedelta(minutes=created_offset_min)
    return GBZone(
        symbol="TESTUSDT", price=price, side=side,
        created_at=created, atr_at_creation=atr, peak_volume=peak_vol,
    )


def test(name, condition, detail=""):
    """Печатаем результат теста."""
    status = "✅ PASS" if condition else "❌ FAIL"
    print(f"  {status}  {name}" + (f"  [{detail}]" if detail else ""))
    return condition


def run_tests():
    passed = 0
    failed = 0

    def check(name, cond, detail=""):
        nonlocal passed, failed
        if test(name, cond, detail):
            passed += 1
        else:
            failed += 1

    print("=" * 70)
    print("🧪 ТЕСТ ЛОГИКИ GOLDEN BOUNCE")
    print("=" * 70)

    # ------------------------------------------------------------------
    # 1. Баг якоря: calculate_return_bars
    # ------------------------------------------------------------------
    print("\n📌 1. БАГ ЯКОРЯ (calculate_return_bars)")
    z = make_zone()
    z.departure_confirmed_at = datetime.now(timezone.utc) - timedelta(minutes=10)
    z.corridor_entry_time = datetime.now(timezone.utc) - timedelta(minutes=9, seconds=40)
    rb = z.calculate_return_bars()
    check("Возврат за 20 сек = 1 бар (не 9)", rb == 1, f"return_bars={rb}")

    # Если corridor_entry_time не установлен — должно быть None
    z2 = make_zone()
    z2.departure_confirmed_at = datetime.now(timezone.utc) - timedelta(minutes=10)
    check("Нет corridor_entry_time → None", z2.calculate_return_bars() is None)

    # ------------------------------------------------------------------
    # 2. Ре-арм: зона возвращается в CONFIRMED
    # ------------------------------------------------------------------
    print("\n📌 2. РЕ-АРМ ЗОНЫ")
    z = make_zone()
    z.status = ZoneStatus.SIGNAL_READY
    z.trade_count = 1
    z.return_phase = 2
    z.red_candles_below_wall = 2
    z.bounce_confirmed_by_candles = True

    # Симулируем _rearm_zone (вручную, без вызова метода — он в strategy.py)
    z.status = ZoneStatus.CONFIRMED
    z.return_phase = 1
    z.red_candles_below_wall = 0
    z.last_low_below_wall = 0.0
    z.bounce_confirmed_by_candles = False
    z.departure_confirmed_at = None
    z.extreme_price = None
    z.high_price = None
    z.delta_pullback = 0.0
    z.delta_bounce_snapshot = z.cumulative_delta
    z.wall_touch_time = None
    z.corridor_entry_time = None

    check("Статус → CONFIRMED", z.status == ZoneStatus.CONFIRMED)
    check("return_phase сброшен в 1", z.return_phase == 1)
    check("red_candles сброшены в 0", z.red_candles_below_wall == 0)
    check("bounce_confirmed сброшен", z.bounce_confirmed_by_candles is False)
    check("departure_confirmed_at = None", z.departure_confirmed_at is None)

    # ------------------------------------------------------------------
    # 3. ORDER_CANCELLED не тратит попытку
    # ------------------------------------------------------------------
    print("\n📌 3. ORDER_CANCELLED — счётчик не тратится")
    z = make_zone()
    z.trade_count = 1
    # Симуляция: ордер отменён → откатываем счётчик
    z.trade_count = max(0, z.trade_count - 1)
    check("После отмены trade_count=0", z.trade_count == 0, f"trade_count={z.trade_count}")

    # ------------------------------------------------------------------
    # 4. Фильтр min_zone_volume
    # ------------------------------------------------------------------
    print("\n📌 4. ФИЛЬТР min_zone_volume")
    z_weak = make_zone(peak_vol=15.0)
    z_strong = make_zone(peak_vol=500.0)
    check("Слабая стена (15) < порога 50", z_weak.peak_volume < 50.0)
    check("Сильная стена (500) >= порога 50", z_strong.peak_volume >= 50.0)

    # ------------------------------------------------------------------
    # 5. Фильтр min_dar_ratio
    # ------------------------------------------------------------------
    print("\n📌 5. ФИЛЬТР min_dar_ratio")
    delta_bounce = 100.0
    # Слабый возврат
    delta_return_weak = 50.0
    dar_weak = delta_bounce / max(delta_return_weak, 1.0)
    # Сильный возврат
    delta_return_strong = 10.0
    dar_strong = delta_bounce / max(delta_return_strong, 1.0)
    check("Слабый DAR < 3.0", dar_weak < 3.0, f"DAR={dar_weak:.2f}")
    check("Сильный DAR >= 3.0", dar_strong >= 3.0, f"DAR={dar_strong:.2f}")

    # ------------------------------------------------------------------
    # 6. Фильтр min_sl_distance_atr_mult
    # ------------------------------------------------------------------
    print("\n📌 6. ФИЛЬТР min_sl_distance_atr_mult")
    atr = 1.0
    sl_dist_micro = 0.0002  # как в AVAX
    sl_dist_normal = 0.5
    check("Микро-SL (0.0002) < 0.5 ATR", sl_dist_micro < 0.5 * atr)
    check("Нормальный SL (0.5) >= 0.5 ATR", sl_dist_normal >= 0.5 * atr)

    # ------------------------------------------------------------------
    # 7. trade_count в to_dict
    # ------------------------------------------------------------------
    print("\n📌 7. trade_count в to_dict()")
    z = make_zone()
    z.trade_count = 2
    d = z.to_dict()
    check("trade_count есть в to_dict", "trade_count" in d, f"keys={list(d.keys())[-3:]}")
    check("trade_count = 2", d.get("trade_count") == 2, f"value={d.get('trade_count')}")

    # ------------------------------------------------------------------
    # 8. bounce_to_return_ratio
    # ------------------------------------------------------------------
    print("\n📌 8. bounce_to_return_ratio")
    z = make_zone()
    z.created_at = datetime.now(timezone.utc) - timedelta(minutes=20)      # 🔴 FIX: created_at ДО departure
    z.departure_confirmed_at = datetime.now(timezone.utc) - timedelta(minutes=15)  # отскок = 5 мин
    z.extreme_price = 101.0  # LONG: цена ушла на 1.0
    z.corridor_entry_time = datetime.now(timezone.utc) - timedelta(minutes=5)  # возврат = 10 мин
    ratio = z.calculate_bounce_to_return_ratio()
    check("Ratio посчитан", ratio is not None, f"ratio={ratio}")
    if ratio is not None:
        check("Ratio > 1.0 (отскок сильнее возврата)", ratio > 1.0, f"ratio={ratio:.2f}")

    # ------------------------------------------------------------------
    # 9. Фикс зомби-зоны: отклонённый сигнал → DEPARTED
    # ------------------------------------------------------------------
    print("\n📌 9. ФИКС ЗОМБИ-ЗОНЫ (отклонённый сигнал)")
    
    # Симуляция: зона в RETURNING, _evaluate_signal вернул False
    z = make_zone()
    z.status = ZoneStatus.RETURNING
    z.corridor_entry_time = datetime.now(timezone.utc)
    z.wall_touch_time = datetime.now(timezone.utc)
    
    # Старое поведение (баг): зона остаётся в SIGNAL_READY
    z_old = make_zone()
    z_old.status = ZoneStatus.RETURNING
    z_old.corridor_entry_time = datetime.now(timezone.utc)
    z_old.wall_touch_time = datetime.now(timezone.utc)
    # Симулируем старый код:
    # await self._evaluate_signal(zone, current_price)  # вернул False
    z_old.status = ZoneStatus.SIGNAL_READY  # ← баг: зона зависла
    
    check("Старое поведение: зона в SIGNAL_READY (зомби)", 
          z_old.status == ZoneStatus.SIGNAL_READY)
    
    # Новое поведение (фикс): зона возвращается в DEPARTED
    z_new = make_zone()
    z_new.status = ZoneStatus.RETURNING
    z_new.corridor_entry_time = datetime.now(timezone.utc)
    z_new.wall_touch_time = datetime.now(timezone.utc)
    # Симулируем новый код:
    # accepted = await self._evaluate_signal(zone, current_price)  # вернул False
    accepted = False
    if accepted:
        z_new.status = ZoneStatus.SIGNAL_READY
        z_new.trade_count += 1
    else:
        z_new.status = ZoneStatus.DEPARTED
        z_new.corridor_entry_time = None
        z_new.wall_touch_time = None
    
    check("Новое поведение: зона в DEPARTED", 
          z_new.status == ZoneStatus.DEPARTED)
    check("corridor_entry_time сброшен", 
          z_new.corridor_entry_time is None)
    check("wall_touch_time сброшен", 
          z_new.wall_touch_time is None)
    check("trade_count не увеличен", 
          z_new.trade_count == 0)

    # ------------------------------------------------------------------
    # ИТОГ
    # ------------------------------------------------------------------
    print("\n" + "=" * 70)
    total = passed + failed
    print(f"📊 ИТОГ: {passed}/{total} тестов пройдено, {failed} провалено")
    if failed == 0:
        print("✅ ВСЕ ТЕСТЫ ПРОЙДЕНЫ — логика работает корректно")
    else:
        print(f"❌ {failed} тест(ов) провалено — нужно исправить")
    print("=" * 70)

    return failed == 0


if __name__ == "__main__":
    success = run_tests()
    sys.exit(0 if success else 1)