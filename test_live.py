"""Тест онлайн-табло паспорта."""
import sys
from pathlib import Path
sys.path.append(str(Path(__file__).parent))

from execution.passport import TradePassport

# Создаём паспорт как после входа
p = TradePassport(
    symbol="SOLUSDT",
    side="LONG",
    entry_price=70.0,
    sl_price=69.0,
    tp1_price=71.0,
    tp2_price=72.0,
    filled_qty=10.0,
    actual_risk_usdt=10.0,
    status="POSITION_OPEN"
)

# Симулируем движение цены
print("=== Симуляция движения цены ===")
for price in [70.0, 70.5, 71.0, 70.8, 69.5, 69.0]:
    p.update_live(price)
    print(f"Price: {price:.2f} | UPnL: {p.live['unrealized_pnl']:.2f} | "
          f"R: {p.live['unrealized_r']:.2f} | MFE: {p.live['mfe_usd']:.2f} | "
          f"MAE: {p.live['mae_usd']:.2f}")

# Фиксируем TP1
p.mark_hit("tp1")
print(f"\n✅ TP1 hit: {p.live['tp1_hit']}")

# Фиксируем SL
p.mark_hit("sl")
print(f"✅ SL hit: {p.live['sl_hit']}")

# Проверяем сериализацию
d = p.to_dict()
print(f"\n📄 JSON ключи (порядок): {list(d.keys())[:10]}...")
print(f"📊 Live секция: {d['live']}")