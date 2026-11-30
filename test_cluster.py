"""
Отладка кластерного SL: показывает каждый шаг сканирования стакана.
"""
import asyncio
import aiohttp
import sys
from pathlib import Path
from datetime import datetime, timezone

sys.path.append(str(Path(__file__).parent))

INSTRUMENTS = {
    "SOLUSDT":  {"tick_size": 0.01,  "atr": 0.25,  "min_cluster_usd": 15000},
    "BTCUSDT":  {"tick_size": 0.1,   "atr": 300.0, "min_cluster_usd": 50000},
    "AVAXUSDT": {"tick_size": 0.001, "atr": 0.012, "min_cluster_usd": 800},
    "BNBUSDT":  {"tick_size": 0.01,  "atr": 1.4,   "min_cluster_usd": 50},
    "XRPUSDT":  {"tick_size": 0.0001,"atr": 0.002, "min_cluster_usd": 5000},
    "ETHUSDT":  {"tick_size": 0.01,  "atr": 5.5,   "min_cluster_usd": 12000},
    "LINKUSDT": {"tick_size": 0.001, "atr": 0.032, "min_cluster_usd": 800},
}

BYBIT_URL = "https://api.bybit.com/v5/market/orderbook"


async def get_orderbook(session, symbol):
    params = {"category": "linear", "symbol": symbol, "limit": 200}
    async with session.get(BYBIT_URL, params=params) as resp:
        data = await resp.json()
    result = data["result"]
    asks = [[float(p), float(v)] for p, v in result.get("a", [])]
    bids = [[float(p), float(v)] for p, v in result.get("b", [])]
    return asks, bids


def debug_scan(levels, start_price, max_distance, tick_size, cfg):
    """Повторяет логику find_cluster_boundary с подробным выводом."""
    k_median = cfg["k_median"]
    break_coeff = cfg["break_coefficient"]
    quick_coeff = cfg["quick_signal_coefficient"]
    min_liquid_levels = cfg["min_liquid_levels"]
    min_liquid_width = cfg["min_liquid_width_ticks"]
    max_liquid_pct = cfg["max_liquid_volume_pct"]
    min_cluster_usd = cfg["min_cluster_volume_usd"]

    # Находим стартовый индекс
    start_idx = 0
    for i, (p, v) in enumerate(levels):
        if (p >= start_price and levels == sorted(levels, key=lambda x: x[0])) or \
           (p <= start_price and levels == sorted(levels, key=lambda x: -x[0])):
            start_idx = i
            break

    print(f"  Старт с индекса {start_idx}, цена {levels[start_idx][0]:.4f}")
    print(f"  Окно сканирования: ±{max_distance:.4f}")
    print()
    print(f"  {'idx':>4} {'price':>10} {'vol':>10} {'vol_usd':>10} {'delta':>8} {'med':>8} {'status':<20}")
    print(f"  {'-'*4} {'-'*10} {'-'*10} {'-'*10} {'-'*8} {'-'*8} {'-'*20}")

    cluster_volume_usd = 0.0
    prev_volumes = []
    is_liquid_zone = False
    liquid_zone_volume_usd = 0.0
    liquid_levels_count = 0
    first_liquid_price = None

    for i in range(start_idx, len(levels)):
        price, vol = levels[i]
        vol_usd = vol * price

        # Проверка окна
        if abs(price - start_price) > max_distance:
            print(f"  {i:>4} {price:>10.4f} {vol:>10.2f} {vol_usd:>10.0f} {'':>8} {'':>8} {'>> ВЫШЛО ЗА ОКНО'}")
            print(f"\n  ❌ ВЫХОД: прошли {max_distance:.4f}, cluster_vol=${cluster_volume_usd:.0f}")
            return None

        if not is_liquid_zone:
            cluster_volume_usd += vol_usd
            prev_volumes.append(vol_usd)
            if len(prev_volumes) > k_median:
                prev_volumes.pop(0)

            median = sorted(prev_volumes)[len(prev_volumes)//2] if len(prev_volumes) >= k_median else 0
            prev_vol_usd = levels[i-1][1] * levels[i-1][0] if i > start_idx else 0

            quick_break = vol_usd < (prev_vol_usd / quick_coeff) if prev_vol_usd > 0 else False
            median_break = vol_usd < (median / break_coeff) if median > 0 else False

            status = ""
            if len(prev_volumes) < k_median:
                status = f"накопление ({len(prev_volumes)}/{k_median})"
            elif quick_break or median_break:
                is_liquid_zone = True
                liquid_zone_volume_usd = vol_usd
                liquid_levels_count = 1
                first_liquid_price = price
                status = "⚡ ОБРЫВ → liquid zone"
            else:
                status = f"cluster=${cluster_volume_usd:.0f}"

            print(f"  {i:>4} {price:>10.4f} {vol:>10.2f} {vol_usd:>10.0f} "
                  f"{vol_usd/prev_vol_usd if prev_vol_usd else 0:>8.2f} {median:>8.0f} {status}")

        else:
            liquid_zone_volume_usd += vol_usd
            liquid_levels_count += 1
            width_ticks = abs(price - first_liquid_price) / tick_size

            threshold = cluster_volume_usd * max_liquid_pct
            qualifies = (liquid_levels_count >= min_liquid_levels and
                        width_ticks >= min_liquid_width and
                        liquid_zone_volume_usd < threshold)

            if qualifies:
                if cluster_volume_usd >= min_cluster_usd:
                    print(f"  {i:>4} {price:>10.4f} {vol:>10.2f} {vol_usd:>10.0f} "
                          f"{'':>8} {'':>8} ✅ CLUSTER @ {price:.4f}")
                    return price
                else:
                    print(f"  {i:>4} {price:>10.4f} {vol:>10.2f} {vol_usd:>10.0f} "
                          f"{'':>8} {'':>8} ❌ vol ${cluster_volume_usd:.0f} < ${min_cluster_usd}")
                    return None
            else:
                reasons = []
                if liquid_levels_count < min_liquid_levels:
                    reasons.append(f"levels={liquid_levels_count}<{min_liquid_levels}")
                if width_ticks < min_liquid_width:
                    reasons.append(f"width={width_ticks:.1f}<{min_liquid_width}")
                if liquid_zone_volume_usd >= threshold:
                    reasons.append(f"liq=${liquid_zone_volume_usd:.0f}>={threshold:.0f}")
                print(f"  {i:>4} {price:>10.4f} {vol:>10.2f} {vol_usd:>10.0f} "
                      f"{'':>8} {'':>8} liquid scan: {', '.join(reasons) or 'ok'}")

    print(f"\n  ❌ ВЫХОД: дошли до конца стакана без квалификации")
    return None


async def main():
    async with aiohttp.ClientSession() as session:
        for symbol, cfg in INSTRUMENTS.items():
            print(f"\n{'='*70}")
            print(f"🧪 {symbol} | tick={cfg['tick_size']} | atr={cfg['atr']} | min_cluster=${cfg['min_cluster_usd']}")
            print(f"{'='*70}")

            asks, bids = await get_orderbook(session, symbol)
            best_ask = asks[0][0]
            best_bid = bids[0][0]
            mid = (best_ask + best_bid) / 2
            print(f"Mid: {mid:.4f} | Ask: {best_ask:.4f} | Bid: {best_bid:.4f}")

            max_distance = min(cfg["atr"] * 3.0, mid * 0.02)

            # Тестируем bid (для LONG — ищем поддержку под ценой)
            print(f"\n--- BID (поддержка для LONG) ---")
            debug_scan(bids, best_bid, max_distance, cfg["tick_size"], {
                "k_median": 4, "break_coefficient": 3.0, "quick_signal_coefficient": 2.0,
                "min_liquid_levels": 3, "min_liquid_width_ticks": 5,
                "max_liquid_volume_pct": 2.0, "min_cluster_volume_usd": cfg["min_cluster_usd"],
            })

            # Тестируем ask (для SHORT — ищем сопротивление над ценой)
            print(f"\n--- ASK (сопротивление для SHORT) ---")
            debug_scan(asks, best_ask, max_distance, cfg["tick_size"], {
                "k_median": 4, "break_coefficient": 3.0, "quick_signal_coefficient": 2.0,
                "min_liquid_levels": 3, "min_liquid_width_ticks": 5,
                "max_liquid_volume_pct": 2.0, "min_cluster_volume_usd": cfg["min_cluster_usd"],
            })


if __name__ == "__main__":
    asyncio.run(main())