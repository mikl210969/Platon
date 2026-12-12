import json
import pandas as pd
from pathlib import Path
from datetime import datetime, timedelta

# Настройки
AUTOPSY_FILE = Path("strategy_autopsy.jsonl")
HOURS_BACK = 24  # Анализируем последние 24 часа

def load_autopsy_data():
    if not AUTOPSY_FILE.exists():
        print("❌ Файл strategy_autopsy.jsonl не найден.")
        return []
    
    data = []
    cutoff_time = datetime.now() - timedelta(hours=HOURS_BACK)
    
    with open(AUTOPSY_FILE, 'r', encoding='utf-8') as f:
        for line in f:
            try:
                record = json.loads(line)
                # Простая проверка времени по строке (если есть timestamp, иначе берем все)
                ts_str = record.get("timestamp", "")
                if ts_str:
                    try:
                        ts = datetime.fromisoformat(ts_str.replace('Z', '+00:00'))
                        # Убираем timezone для простого сравнения, если нужно
                        ts = ts.replace(tzinfo=None)
                        if ts < cutoff_time:
                            continue
                    except ValueError:
                        pass # Если парсинг времени не удался, включаем запись
                
                data.append(record)
            except json.JSONDecodeError:
                continue
    return data

def main():
    print("=" * 80)
    print(f"📊 АНАЛИЗ ФИЛЬТРОВ СЕССИИ (последние {HOURS_BACK} ч.)")
    print("=" * 80)
    
    data = load_autopsy_data()
    if not data:
        print("⚠️ Нет данных за указанный период.")
        return

    df = pd.DataFrame(data)
    
    # Разделяем на принятые и отклоненные
    rejected = df[df['event'] == 'SIGNAL_REJECTED'].copy()
    accepted = df[df['event'] == 'SIGNAL_GENERATED'].copy()
    
    # 1. ОБЩАЯ СВОДКА
    print("\n📈 ОБЩАЯ СВОДКА")
    print("-" * 80)
    total = len(df)
    rej_count = len(rejected)
    acc_count = len(accepted)
    pass_rate = (acc_count / total * 100) if total > 0 else 0
    
    print(f"Всего сигналов:       {total}")
    print(f"✅ Принято (Generated): {acc_count}")
    print(f"❌ Отклонено (Rejected):{rej_count}")
    print(f"Процент прохождения:   {pass_rate:.1f}%")

    # 2. АНАЛИЗ ОТКЛОНЕНИЙ (Самое важное!)
    print("\n🚫 ПОЧЕМУ ОТКЛОНЯЕМ? (Средние значения метрик)")
    print("-" * 80)
    if not rejected.empty:
        # Группируем по причине и считаем средние значения ключевых метрик
        agg_funcs = {
            'zone_volume': 'mean',
            'peak_volume': 'mean',
            'dar_ratio': 'mean',
            'ratio': 'mean',
            'sl_dist_atr': 'mean'
        }
        # Оставляем только те колонки, которые есть в данных
        agg_funcs = {k: v for k, v in agg_funcs.items() if k in rejected.columns}
        
        rej_summary = rejected.groupby('reason').agg(agg_funcs).round(2)
        rej_summary['count'] = rejected.groupby('reason').size()
        rej_summary = rej_summary[['count'] + [c for c in agg_funcs.keys() if c in rej_summary.columns]]
        
        # Переименуем колонки для краткости
        rej_summary.rename(columns={
            'zone_volume': 'Avg_Vol', 
            'peak_volume': 'Avg_PeakVol',
            'dar_ratio': 'Avg_DAR',
            'ratio': 'Avg_Ratio',
            'sl_dist_atr': 'Avg_SL_ATR'
        }, inplace=True)
        
        print(rej_summary.to_string())
        print("\n💡 Подсказка: Если видишь 'zone_volume_too_low' с Avg_Vol=15, значит фильтр min_zone_volume=50 работает!")
    else:
        print("✅ Отклонений не было (или рынок очень сильный).")

    # 3. ПОСЛЕДНИЕ ПРИНЯТЫЕ СИГНАЛЫ
    print("\n✅ ПОСЛЕДНИЕ 5 ПРИНЯТЫХ СИГНАЛОВ")
    print("-" * 80)
    if not accepted.empty:
        last_accepted = accepted.tail(5)
        
        # Выбираем только нужные колонки для минимализма
        cols_to_show = ['timestamp', 'symbol', 'side', 'zone_volume', 'dar_ratio', 'ratio', 'sl_dist_atr']
        cols_to_show = [c for c in cols_to_show if c in last_accepted.columns]
        
        display_df = last_accepted[cols_to_show].copy()
        if 'timestamp' in display_df.columns:
            display_df['timestamp'] = display_df['timestamp'].str[11:19] # Оставляем только время ЧЧ:ММ:СС
            
        display_df.rename(columns={
            'timestamp': 'Time',
            'symbol': 'Symbol',
            'side': 'Side',
            'zone_volume': 'Wall_Vol',
            'dar_ratio': 'DAR',
            'ratio': 'Ratio',
            'sl_dist_atr': 'SL_ATR'
        }, inplace=True)
        
        print(display_df.to_string(index=False))
    else:
        print("⚠️ Принятых сигналов не было.")

    print("\n" + "=" * 80)

if __name__ == "__main__":
    main()