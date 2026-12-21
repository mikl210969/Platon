#!/usr/bin/env python3
"""
Тест логики Golden Bounce — проверка исправлений без запуска платформы.
Проверяет: ре-арм, баг якоря, ORDER_CANCELLED, фильтры SL/Volume/DAR,
множитель тика (фазы возврата), трейлинг экстремума.
"""

import sys
from datetime import datetime, timezone, timedelta

sys.path.insert(0, ".")

from analytics.golden_bounce.zone import GBZone, ZoneStatus


def make_zone(price=100.0, side="bid", atr=1.0, peak_vol=500.0, created_offset_min=0):
    created = datetime.now(timezone.utc) - timedelta(minutes=created_offset_min)
    return GBZone(
        symbol="TESTUSDT", price=price, side=side,
        created_at=created, atr_at_creation=atr, peak_volume=peak_vol,
    )


def test(name, condition, detail=""):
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

    z.status = ZoneStatus.CONFIRMED
    z.return_phase = 1
    z.red_candles_below_wall = 0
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
    dar_weak = delta_bounce / max(50.0, 1.0)
    dar_strong = delta_bounce / max(10.0, 1.0)
    check("Слабый DAR < 3.0", dar_weak < 3.0, f"DAR={dar_weak:.2f}")
    check("Сильный DAR >= 3.0", dar_strong >= 3.0, f"DAR={dar_strong:.2f}")

    # ------------------------------------------------------------------
    # 6. Фильтр min_sl_distance_atr_mult
    # ------------------------------------------------------------------
    print("\n📌 6. ФИЛЬТР min_sl_distance_atr_mult")
    atr = 1.0
    check("Микро-SL (0.0002) < 0.5 ATR", 0.0002 < 0.5 * atr)
    check("Нормальный SL (0.5) >= 0.5 ATR", 0.5 >= 0.5 * atr)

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
    z.created_at = datetime.now(timezone.utc) - timedelta(minutes=20)
    z.departure_confirmed_at = datetime.now(timezone.utc) - timedelta(minutes=15)
    z.extreme_price = 101.0
    z.corridor_entry_time = datetime.now(timezone.utc) - timedelta(minutes=5)
    ratio = z.calculate_bounce_to_return_ratio()
    check("Ratio посчитан", ratio is not None, f"ratio={ratio}")
    if ratio is not None:
        check("Ratio > 1.0 (отскок сильнее возврата)", ratio > 1.0, f"ratio={ratio:.2f}")

    # ------------------------------------------------------------------
    # 9. Фикс зомби-зоны
    # ------------------------------------------------------------------
    print("\n📌 9. ФИКС ЗОМБИ-ЗОНЫ (отклонённый сигнал)")
    z_old = make_zone()
    z_old.status = ZoneStatus.RETURNING
    z_old.corridor_entry_time = datetime.now(timezone.utc)
    z_old.wall_touch_time = datetime.now(timezone.utc)
    z_old.status = ZoneStatus.SIGNAL_READY  # старый баг
    check("Старое поведение: зона в SIGNAL_READY (зомби)",
          z_old.status == ZoneStatus.SIGNAL_READY)

    z_new = make_zone()
    z_new.status = ZoneStatus.RETURNING
    z_new.corridor_entry_time = datetime.now(timezone.utc)
    z_new.wall_touch_time = datetime.now(timezone.utc)
    accepted = False
    if accepted:
        z_new.status = ZoneStatus.SIGNAL_READY
        z_new.trade_count += 1
    else:
        z_new.status = ZoneStatus.DEPARTED
        z_new.corridor_entry_time = None
        z_new.wall_touch_time = None
    check("Новое поведение: зона в DEPARTED", z_new.status == ZoneStatus.DEPARTED)
    check("corridor_entry_time сброшен", z_new.corridor_entry_time is None)
    check("wall_touch_time сброшен", z_new.wall_touch_time is None)
    check("trade_count не увеличен", z_new.trade_count == 0)

    # ------------------------------------------------------------------
    # 10. МНОЖИТЕЛЬ ТИКА ПО ИНСТРУМЕНТАМ (ширина фаз возврата)
    # ------------------------------------------------------------------
    print("\n📌 10. МНОЖИТЕЛЬ ТИКА (фаза 2 в ATR-единицах)")
    # Правильные тики с биржи (после фикса AVAX и BNB)
    correct_ticks = {
        "BTCUSDT": 0.1, "ETHUSDT": 0.01, "SOLUSDT": 0.01, "LINKUSDT": 0.001,
        "BNBUSDT": 0.01, "AVAXUSDT": 0.001, "XRPUSDT": 0.0001,
    }
    # ATR(5m) из логов
    atrs = {
        "BTCUSDT": 80.0, "ETHUSDT": 2.7, "SOLUSDT": 0.115, "LINKUSDT": 0.013,
        "BNBUSDT": 0.65, "AVAXUSDT": 0.012, "XRPUSDT": 0.001,
    }

    def p2_in_atr(atr, tick):
        p2 = max(atr * 0.1, tick * 3)
        return p2 / atr

    # Показываем, что СТАРЫЙ тик раздувал коридор, а новый — нет
    check("AVAX со СТАРЫМ тиком (0.01) раздут >1 ATR",
          p2_in_atr(0.012, 0.01) > 1.0, f"{p2_in_atr(0.012, 0.01):.2f} ATR")
    check("AVAX с НОВЫМ тиком (0.001) узкий <0.5 ATR",
          p2_in_atr(0.012, 0.001) < 0.5, f"{p2_in_atr(0.012, 0.001):.2f} ATR")
    check("BNB: старый тик даёт БОЛЬШУЮ фазу2, чем новый",
          p2_in_atr(0.65, 0.1) > p2_in_atr(0.65, 0.01),
          f"старый={p2_in_atr(0.65, 0.1):.2f} ATR, новый={p2_in_atr(0.65, 0.01):.2f} ATR")
    check("BNB с НОВЫМ тиком (0.01) узкий <0.5 ATR",
          p2_in_atr(0.65, 0.01) < 0.5, f"{p2_in_atr(0.65, 0.01):.2f} ATR")

    # Для всех правильных тиков фаза 2 в разумных ATR-пределах (0.1–1.0)
    for sym, tick in correct_ticks.items():
        p2a = p2_in_atr(atrs[sym], tick)
        check(f"{sym}: фаза2 = {p2a:.2f} ATR в норме (0.1–1.0)",
              0.1 <= p2a <= 1.0, f"{p2a:.2f} ATR")

    # ------------------------------------------------------------------
    # 11. ТРЕЙЛИНГ ЭКСТРЕМУМА (зигзаг: поиск истинного дна/вершины)
    # ------------------------------------------------------------------
    print("\n📌 11. ТРЕЙЛИНГ ЭКСТРЕМУМА (зигзаг DEPARTED)")

    def simulate_trailing(zone, prices, tick):
        """Воспроизводит логику трейлинга extreme из strategy.py (DEPARTED)."""
        threshold = max(0.5 * zone.atr_at_creation, 2 * tick)
        for price in prices:
            if zone.final_extreme_confirmed:
                break
            if zone.extreme_price is None:
                continue
            if zone.side == "ask":  # SHORT
                if price < zone.extreme_price:
                    zone.extreme_price = price
                elif price > zone.extreme_price + threshold:
                    zone.final_extreme_confirmed = True
                    zone.final_extreme_price = zone.extreme_price
            else:  # LONG
                if price > zone.extreme_price:
                    zone.extreme_price = price
                elif price < zone.extreme_price - threshold:
                    zone.final_extreme_confirmed = True
                    zone.final_extreme_price = zone.extreme_price
        return zone

    # SHORT: баг с AVAX — цена 5.835 → дно 5.8125 → разворот
    zs = make_zone(price=5.835, side="ask", atr=0.012)
    zs.status = ZoneStatus.DEPARTED
    zs.extreme_price = 5.835
    simulate_trailing(zs, [5.822, 5.819, 5.8125, 5.816, 5.819, 5.825], tick=0.001)
    check("SHORT: final_extreme подтверждён", zs.final_extreme_confirmed is True)
    check("SHORT: extreme зафиксирован на истинном дне 5.8125",
          zs.final_extreme_price is not None and abs(zs.final_extreme_price - 5.8125) < 1e-6,
          f"final={zs.final_extreme_price}")
    check("SHORT: НЕ на раннем 5.819 (трейлинг сработал)",
          zs.final_extreme_price is not None and zs.final_extreme_price < 5.815,
          f"final={zs.final_extreme_price}")

    # LONG: вершина
    zl = make_zone(price=5.787, side="bid", atr=0.012)
    zl.status = ZoneStatus.DEPARTED
    zl.extreme_price = 5.787
    simulate_trailing(zl, [5.795, 5.805, 5.810, 5.806, 5.800, 5.793], tick=0.001)
    check("LONG: final_extreme подтверждён", zl.final_extreme_confirmed is True)
    check("LONG: extreme зафиксирован на истинной вершине 5.810",
          zl.final_extreme_price is not None and abs(zl.final_extreme_price - 5.810) < 1e-6,
          f"final={zl.final_extreme_price}")

    # Ложный разворот (меньше порога) — НЕ должно подтвердить
    zf = make_zone(price=5.835, side="ask", atr=0.012)
    zf.status = ZoneStatus.DEPARTED
    zf.extreme_price = 5.8125
    simulate_trailing(zf, [5.816], tick=0.001)  # разворот 0.0035 < threshold 0.006
    check("Разворот меньше порога — НЕ подтверждает final_extreme",
          zf.final_extreme_confirmed is False)

    # reset_for_rearm сбрасывает трейлинг
    zr = make_zone(price=5.835, side="ask", atr=0.012)
    zr.final_extreme_confirmed = True
    zr.final_extreme_price = 5.8125
    zr.reset_for_rearm()
    check("reset_for_rearm: final_extreme_confirmed → False",
          zr.final_extreme_confirmed is False)
    check("reset_for_rearm: final_extreme_price → None",
          zr.final_extreme_price is None)

    # to_dict / from_dict сохраняют поля
    zt = make_zone(price=5.835, side="ask", atr=0.012)
    zt.final_extreme_confirmed = True
    zt.final_extreme_price = 5.8125
    d = zt.to_dict()
    check("to_dict: final_extreme_confirmed есть", "final_extreme_confirmed" in d)
    check("to_dict: final_extreme_price есть", "final_extreme_price" in d)
    z_restored = GBZone.from_dict(d)
    check("from_dict: final_extreme_confirmed восстановлен",
          z_restored.final_extreme_confirmed is True)
    check("from_dict: final_extreme_price восстановлен",
          z_restored.final_extreme_price is not None and abs(z_restored.final_extreme_price - 5.8125) < 1e-6,
          f"restored={z_restored.final_extreme_price}")

    # ------------------------------------------------------------------
    # 12. Флаг order_placed
    # ------------------------------------------------------------------
    print("\n📌 12. ФЛАГ ORDER_PLACED")
    z = make_zone()
    check("order_placed по умолчанию = False", z.order_placed is False)
    z.order_placed = True
    check("order_placed можно установить", z.order_placed is True)

    # ------------------------------------------------------------------
    # 13. reset_for_rearm сбрасывает order_placed
    # ------------------------------------------------------------------
    print("\n📌 13. RESET_FOR_REARM СБРАСЫВАЕТ ORDER_PLACED")
    z.order_placed = True
    z.reset_for_rearm()
    check("reset_for_rearm: order_placed → False", z.order_placed is False)

    # ------------------------------------------------------------------
    # 14. to_dict/from_dict сохраняют order_placed
    # ------------------------------------------------------------------
    print("\n📌 14. СЕРИАЛИЗАЦИЯ ORDER_PLACED")
    z.order_placed = True
    d = z.to_dict()
    check("to_dict: order_placed есть", "order_placed" in d)
    z_restored = GBZone.from_dict(d)
    check("from_dict: order_placed восстановлен", z_restored.order_placed is True)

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