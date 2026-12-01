"""
Анализ паспортов PLATO V3.
Работает с новой структурой: группировка полей + секция live (MAE/MFE).
Фильтрует фантомы (RECON sync) и показывает качество входа.
v3.1: ORDER_CANCELLED/ORDER_REJECTED вынесены в отдельный блок, не искажают метрики.
"""
import json
import sys
from pathlib import Path
from datetime import datetime
from collections import defaultdict

PASSPORTS_DIR = Path("data/passports")


def load_passports():
    """Загружает все паспорта, сортирует по времени."""
    files = sorted(PASSPORTS_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime)
    passports = []
    for f in files:
        try:
            with open(f, "r", encoding="utf-8-sig") as fh:
                passports.append(json.load(fh))
        except Exception as e:
            print(f"⚠️ Ошибка чтения {f.name}: {e}")
    return passports


def is_phantom(p):
    """Фантом = первая запись в timeline это ENTRY_GUARD (RECON подхват)."""
    timeline = p.get("timeline", [])
    if timeline and timeline[0].get("event") == "ERROR: ENTRY_GUARD":
        return True
    return False


def analyze(all_passports):
    # Фильтруем фантомы
    passports = [p for p in all_passports if not is_phantom(p)]

    if not passports:
        print("\n⚠️ Паспортов нет. Запусти платформу и дождись первой сделки.")
        return

    # Разделяем на три категории
    terminal_cancelled = {"ORDER_CANCELLED", "ORDER_REJECTED"}
    closed = [p for p in passports if p.get("status") == "CLOSED"]
    cancelled = [p for p in passports if p.get("status") in terminal_cancelled]
    active = [p for p in passports if p.get("status") not in {"CLOSED", *terminal_cancelled}]

    print(f"\n{'='*70}")
    print(f"📊 АНАЛИЗ ПАСПОРТОВ PLATO V3 | {datetime.now().strftime('%Y-%m-%d %H:%M')}")
    print(f"{'='*70}")
    print(f"\n📁 Загружено: {len(all_passports)} | Фантомов отфильтровано: {len(all_passports) - len(passports)}")
    print(f"   Активных: {len(active)} | Закрытых (CLOSED): {len(closed)} | Отменённых: {len(cancelled)}")

    # === БЛОК ОТМЕНЁННЫХ (до основных метрик, чтобы сразу было видно) ===
    if cancelled:
        print(f"\n🚫 ОТМЕНЁННЫЕ ОРДЕРА ({len(cancelled)})")
        print(f"{'─'*70}")
        for p in cancelled:
            status = p.get("status", "?")
            symbol = p.get("symbol", "?")
            side = p.get("side", "?")
            entry = p.get("entry_price", 0)
            cancel_src = p.get("cancel_source") or "N/A"
            reason = p.get("exit_reason") or "—"
            print(f"  [{status}] {symbol} {side} @ {entry} | cancel_source={cancel_src} | reason={reason}")

    if not closed:
        print("\n⚠️ Закрытых сделок (CLOSED) нет. Ждём первую.")
        return

    # === ОБЩИЕ МЕТРИКИ (только по CLOSED) ===
    wins = [p for p in closed if p.get("realized_pnl", 0) > 0]
    losses = [p for p in closed if p.get("realized_pnl", 0) < 0]
    breakeven = [p for p in closed if p.get("realized_pnl", 0) == 0]

    net_pnl = sum(p.get("realized_pnl", 0) for p in closed)
    gross_profit = sum(p.get("realized_pnl", 0) for p in wins)
    gross_loss = sum(p.get("realized_pnl", 0) for p in losses)
    total_commission = sum(p.get("commission", 0) for p in closed)

    win_rate = len(wins) / len(closed) * 100 if closed else 0
    profit_factor = abs(gross_profit / gross_loss) if gross_loss != 0 else 0.0
    avg_win = gross_profit / len(wins) if wins else 0
    avg_loss = gross_loss / len(losses) if losses else 0

    print(f"\n📈 ОБЩИЕ МЕТРИКИ ({len(closed)} закрытых сделок)")
    print(f"{'─'*70}")
    print(f"  Выигрышных:       {len(wins)}")
    print(f"  Проигрышных:      {len(losses)}")
    print(f"  Безубыточных:     {len(breakeven)}")
    print(f"  Net P&L:          {net_pnl:+.2f} USDT")
    print(f"  Gross Profit:     {gross_profit:+.2f} USDT")
    print(f"  Gross Loss:       {gross_loss:+.2f} USDT")
    print(f"  Commission:       {total_commission:.2f} USDT")
    print(f"  Win Rate:         {win_rate:.1f}%")
    print(f"  Profit Factor:    {profit_factor:.2f}")
    print(f"  Avg Win:          {avg_win:+.2f} USDT")
    print(f"  Avg Loss:         {avg_loss:+.2f} USDT")
    print(f"  Avg P&L/trade:    {net_pnl/len(closed):+.2f} USDT")

    # === РАЗБИВКА ПО ПРИЧИНЕ ВЫХОДА (только CLOSED) ===
    by_reason = defaultdict(list)
    for p in closed:
        reason = p.get("exit_reason") or "UNKNOWN"
        by_reason[reason].append(p)

    print(f"\n🎯 РАЗБИВКА ПО ПРИЧИНЕ ВЫХОДА")
    print(f"{'─'*70}")
    print(f"  {'Reason':<15} | {'Count':>5} | {'Win%':>6} | {'P&L':>12}")
    print(f"  {'─'*15}-+-{'─'*5}-+-{'─'*6}-+-{'─'*12}")
    for reason, deals in sorted(by_reason.items()):
        w = sum(1 for d in deals if d.get("realized_pnl", 0) > 0)
        wr = w / len(deals) * 100
        pnl = sum(d.get("realized_pnl", 0) for d in deals)
        print(f"  {reason:<15} | {len(deals):>5} | {wr:>5.1f}% | {pnl:>+11.2f} USDT")

    # === РАЗБИВКА ПО ИСТОЧНИКУ SL (только CLOSED) ===
    by_sl_source = defaultdict(list)
    for p in closed:
        src = p.get("sl_source") or "unknown"
        by_sl_source[src].append(p)

    print(f"\n🔍 РАЗБИВКА ПО ИСТОЧНИКУ SL")
    print(f"{'─'*70}")
    for src, deals in sorted(by_sl_source.items()):
        pnl = sum(d.get("realized_pnl", 0) for d in deals)
        print(f"  {src:<12} | {len(deals):>3} сделок | P&L: {pnl:+.2f} USDT")

    # === ОНЛАЙН-ТАБЛО: MAE/MFE анализ (только CLOSED) ===
    passports_with_live = [p for p in closed if p.get("live")]
    if passports_with_live:
        print(f"\n📡 КАЧЕСТВО ВХОДА (MAE/MFE из live-табло)")
        print(f"{'─'*70}")
        mae_values = [p["live"].get("mae_usd", 0) for p in passports_with_live if p["live"].get("mae_usd")]
        mfe_values = [p["live"].get("mfe_usd", 0) for p in passports_with_live if p["live"].get("mfe_usd")]
        if mae_values:
            print(f"  Средний MAE (худшее отклонение): {sum(mae_values)/len(mae_values):+.2f} USDT")
        if mfe_values:
            print(f"  Средний MFE (лучшее отклонение): {sum(mfe_values)/len(mfe_values):+.2f} USDT")

        tp1_hits = sum(1 for p in passports_with_live if p["live"].get("tp1_hit"))
        tp2_hits = sum(1 for p in passports_with_live if p["live"].get("tp2_hit"))
        sl_hits = sum(1 for p in passports_with_live if p["live"].get("sl_hit"))
        be_hits = sum(1 for p in passports_with_live if p["live"].get("be_activated"))
        print(f"\n  Достижения уровней:")
        print(f"    TP1 hit:  {tp1_hits}/{len(passports_with_live)}")
        print(f"    TP2 hit:  {tp2_hits}/{len(passports_with_live)}")
        print(f"    SL hit:   {sl_hits}/{len(passports_with_live)}")
        print(f"    BE hit:   {be_hits}/{len(passports_with_live)}")

    # === ДЕТАЛИ ПО ИНСТРУМЕНТАМ (только CLOSED) ===
    by_symbol = defaultdict(list)
    for p in closed:
        by_symbol[p.get("symbol", "UNKNOWN")].append(p)

    print(f"\n{'='*70}")
    print(f"📊 ДЕТАЛЬНЫЙ АНАЛИЗ ПО ИНСТРУМЕНТАМ")
    print(f"{'='*70}")

    for symbol, deals in sorted(by_symbol.items()):
        long_deals = [d for d in deals if d.get("side") == "LONG"]
        short_deals = [d for d in deals if d.get("side") == "SHORT"]
        wins_s = [d for d in deals if d.get("realized_pnl", 0) > 0]
        losses_s = [d for d in deals if d.get("realized_pnl", 0) < 0]
        net_s = sum(d.get("realized_pnl", 0) for d in deals)
        gp_s = sum(d.get("realized_pnl", 0) for d in wins_s)
        gl_s = sum(d.get("realized_pnl", 0) for d in losses_s)
        wr_s = len(wins_s) / len(deals) * 100 if deals else 0
        pf_s = abs(gp_s / gl_s) if gl_s != 0 else 0.0

        print(f"\n{'─'*70}")
        print(f"📊 {symbol}")
        print(f"{'─'*70}")
        print(f"  LONG сделок:   {len(long_deals)}")
        print(f"  SHORT сделок:  {len(short_deals)}")
        print(f"\n  МЕТРИКИ")
        print(f"  {'─'*70}")
        print(f"  Всего паспортов:      {len(deals)}")
        print(f"  Выигрышных:           {len(wins_s)}")
        print(f"  Проигрышных:          {len(losses_s)}")
        print(f"  Net P&L:              {net_s:+.2f} USDT")
        print(f"  Gross Profit:         {gp_s:+.2f} USDT")
        print(f"  Gross Loss:           {gl_s:+.2f} USDT")
        print(f"  Win Rate:             {wr_s:.1f}%")
        print(f"  Profit Factor:        {pf_s:.2f}")
        print(f"  Avg P&L per trade:    {net_s/len(deals):+.2f} USDT")

        # Разбивка по причинам
        by_reason_s = defaultdict(list)
        for d in deals:
            by_reason_s[d.get("exit_reason") or "UNKNOWN"].append(d)

        print(f"\n  🎯 РАЗБИВКА ПО ПРИЧИНЕ ВЫХОДА")
        for reason, sub_deals in sorted(by_reason_s.items()):
            w = sum(1 for d in sub_deals if d.get("realized_pnl", 0) > 0)
            wr = w / len(sub_deals) * 100
            pnl = sum(d.get("realized_pnl", 0) for d in sub_deals)
            print(f"    {reason:<12} | Сделок: {len(sub_deals):>2} | Win: {wr:>5.1f}% | P&L: {pnl:+.2f} USDT")

        # Последние 5 сделок
        print(f"\n  🕐 ПОСЛЕДНИЕ 5 СДЕЛОК ПО {symbol}")
        print(f"  {'─'*70}")
        for d in deals[-5:]:
            emoji = "✅" if d.get("realized_pnl", 0) >= 0 else "❌"
            side = d.get("side", "?")
            entry = d.get("entry_price", 0)
            exit_p = d.get("exit_price", 0)
            reason = d.get("exit_reason", "?")
            pnl = d.get("realized_pnl", 0)
            print(f"    {emoji} {side:<5} | Entry: {entry:<10} | Exit: {exit_p:<10} | {reason:<8} | P&L: {pnl:+.2f} USDT")

    # === СРАВНИТЕЛЬНАЯ ТАБЛИЦА (только CLOSED) ===
    print(f"\n{'='*70}")
    print(f"📊 СРАВНИТЕЛЬНАЯ ТАБЛИЦА ПО ИНСТРУМЕНТАМ")
    print(f"{'='*70}")
    print(f"{'Символ':<10} | {'Сделок':>6} | {'Win Rate':>8} | {'PF':>6} | {'Net P&L':>10}")
    print(f"{'─'*10}-+-{'─'*6}-+-{'─'*8}-+-{'─'*6}-+-{'─'*10}")
    for symbol, deals in sorted(by_symbol.items()):
        wins_s = [d for d in deals if d.get("realized_pnl", 0) > 0]
        losses_s = [d for d in deals if d.get("realized_pnl", 0) < 0]
        net_s = sum(d.get("realized_pnl", 0) for d in deals)
        gp_s = sum(d.get("realized_pnl", 0) for d in wins_s)
        gl_s = sum(d.get("realized_pnl", 0) for d in losses_s)
        wr_s = len(wins_s) / len(deals) * 100 if deals else 0
        pf_s = abs(gp_s / gl_s) if gl_s != 0 else 0.0
        print(f"{symbol:<10} | {len(deals):>6} | {wr_s:>7.1f}% | {pf_s:>6.2f} | {net_s:>+9.2f}")

    print(f"\n{'='*70}")
    print(f"✅ Анализ завершён.")
    print(f"{'='*70}")


if __name__ == "__main__":
    passports = load_passports()
    analyze(passports)