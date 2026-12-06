"""
PLATO V22132 — Точка входа. Фаза 2: сбор рыночных данных и аналитика.
V2: добавлен Reconciliation Engine (сверка биржа<->паспорт) и канонические статусы.
✅ МУЛЬТИВАЛЮТНОСТЬ: Поддержка списка символов из конфига.
✅ V3: ОЧИЩЕНО. Оставлена только стратегия GoldenBounce.
✅ V3.1: ЗАГРУЗКА ПАСПОРТОВ ПРИ СТАРТЕ (recovery после рестарта).
"""
import json 
import asyncio
import signal
import sys
from pathlib import Path

sys.path.append(str(Path(__file__).parent))

from core.config import Config
from core.event_bus import EventBus
from core.logger import setup_logger
from adapters.bybit_rest import BybitRestClient
from adapters.bybit_private_ws import BybitPrivateWSClient
from adapters.bybit_public_ws import BybitPublicWSClient
from analytics.market_buffer import MarketBuffer
from execution.order_manager import OrderManager
from execution.position_monitor import PositionMonitor
from execution.passport_storage import PassportStorage
from execution.recon_engine import ReconciliationEngine
from execution.passport_manager import is_terminal

from datetime import datetime
from execution.passport import TradePassport, SignalSource


async def signal_generator(rest, om, monitor, storage, interval_seconds: int = 180):
    """Тестовый генератор сигналов. V2: канонические статусы стейт-машины."""
    logger = setup_logger("plato")
    logger.info(f"🎲 Генератор случайных сигналов запущен. Интервал: {interval_seconds} сек")

    trade_counter = 0
    current_side = "LONG"

    while True:
        trade_counter += 1
        has_position = await om.has_open_position("SOLUSDT")
        if has_position:
            logger.info(f"⏳ [{trade_counter}] Позиция уже открыта. Пропускаем сигнал.")
            await asyncio.sleep(interval_seconds)
            continue

        logger.info(f"\n{'='*60} СИГНАЛ #{trade_counter} ({current_side}) {'='*60}")
        ticker = await rest.get_ticker("linear", "SOLUSDT")
        current_price = float(ticker['list'][0]['lastPrice'])

        passport = TradePassport(
            signal_id=f"SIGNAL_{trade_counter:03d}", strategy="GoldenBounce",
            signal_source=SignalSource.TEST, symbol="SOLUSDT", side=current_side,
            planned_size=7.0, position_size=7.0, entry_price=current_price,
            tp1_price=current_price * 1.005 if current_side == "LONG" else current_price * 0.995,
            tp2_price=current_price * 1.01 if current_side == "LONG" else current_price * 0.99,
            sl_price=current_price * 0.995 if current_side == "LONG" else current_price * 1.005,
        )

        passport.add_event("SIGNAL: GENERATED", f"Сигнал #{trade_counter}: {current_side} @ {current_price}")
        await monitor.bus.publish("EXEC:NEW_TRADE", passport)

        limit_price = str(round(current_price * 0.9998, 2)) if current_side == "LONG" else str(round(current_price * 1.0002, 2))
        success = await om.place_entry_order(passport, limit_price, timeout_seconds=30)

        if success:
            passport.add_event("ACTION: ENTRY_PLACED", f"Лимитный ордер размещен по {limit_price}")
            await asyncio.sleep(60)

            st = passport.status
            if st in ("IDLE", "SIGNAL_GENERATED", "ORDER_PREPARING", "ORDER_SENT", "ORDER_PENDING"):
                if st not in ("ORDER_CANCELLED",):
                    passport.add_event("TIMER: EXPIRED", "Ордер не исполнился за 60 сек")
                logger.info(f"⏱️ [{passport.passport_id}] Статус={st}. Переход к следующему.")
                storage.save(passport)
            elif st in ("POSITION_OPEN", "TP1_PARTIAL_CLOSE", "PARTIAL_FILL"):
                logger.info(f"📂 [{passport.passport_id}] Позиция открыта (статус={st}). Ждем TP1/TP2/SL...")
                await asyncio.sleep(300)
                has_position_now = await om.has_open_position("SOLUSDT")
                if has_position_now:
                    passport.add_event("WARNING: POSITION_STILL_OPEN", "Позиция не закрылась за 5 минут")
                    logger.warning(f"⚠️ [{passport.passport_id}] Позиция все еще открыта!")
                else:
                    passport.add_event("SUCCESS: POSITION_CLOSED", "Позиция закрыта")
                    logger.info(f"✅ [{passport.passport_id}] Позиция закрыта.")
                storage.save(passport)
            elif st in ("CLOSED", "ORDER_CANCELLED", "ORDER_REJECTED", "ERROR_STATE"):
                logger.info(f"⏹ [{passport.passport_id}] Сделка завершена (статус: {st}). Идем дальше.")
                storage.save(passport)
            else:
                logger.info(f" [{passport.passport_id}] Неожиданный статус: {st}. Идем дальше.")
                storage.save(passport)
        else:
            passport.add_event("ERROR: ENTRY_FAILED", "Не удалось разместить ордер")
            storage.save(passport)

        current_side = "SHORT" if current_side == "LONG" else "LONG"
        await asyncio.sleep(interval_seconds)


async def _event_bus_diagnostics(bus: EventBus, interval_sec: int = 60):
    """Периодическая диагностика шины событий."""
    while True:
        await asyncio.sleep(interval_sec)
        log = bus.get_log()
        
        tap_events = 0
        orderbook_events = 0
        trade_events = 0
        kline_events = 0
        other_events = 0
        
        for entry in log:
            event_name = entry.get("event", "")
            if "EVENT:TAP" in event_name:
                tap_events += 1
            elif "PUBLIC:ORDERBOOK" in event_name:
                orderbook_events += 1
            elif "PUBLIC:TRADES" in event_name:
                trade_events += 1
            elif "PUBLIC:KLINE" in event_name:
                kline_events += 1
            else:
                other_events += 1
        
        print(f"\n{'='*60}")
        print(f"📊 ДИАГНОСТИКА EVENT_BUS (всего событий: {len(log)})")
        print(f"   EVENT:TAP:*        = {tap_events}")
        print(f"   PUBLIC:ORDERBOOK:* = {orderbook_events}")
        print(f"   PUBLIC:TRADES:*    = {trade_events}")
        print(f"   PUBLIC:KLINE:*     = {kline_events}")
        print(f"   Другие             = {other_events}")
        
        tap_entries = [e for e in log[-200:] if "EVENT:TAP" in e.get("event", "")]
        if tap_entries:
            print(f"   ✅ Последние TAP: {len(tap_entries)}")
            for e in tap_entries[-3:]:
                data = e.get("data")
                subs = e.get("subscribers", 0)
                if isinstance(data, list):
                    print(f"      - {e['event']}: список из {len(data)} трейдов, подписчиков={subs}")
                else:
                    print(f"      - {e['event']}: {type(data).__name__}, подписчиков={subs}")
        else:
            print(f"   ⚠️  Событий EVENT:TAP НЕ НАЙДЕНО")
        
        all_events = bus.get_all_event_names()
        print(f"\n   📋 Подписки в шине ({len(all_events)} событий):")
        for evt in sorted(all_events):
            count = bus.get_subscribers_count(evt)
            print(f"      {evt}: {count} подписчиков")
        print(f"{'='*60}\n")


async def main():
    config = Config("config.yaml")
    logger = setup_logger("plato", "plato.log", config.get("logging.level", "INFO"))

    logger.info("="*60)
    logger.info("PLATO V2 — ФАЗА 2: АНАЛИТИКА (сбор данных)")
    logger.info("="*60)

    # ✅ 1. БЕЗОПАСНАЯ ЗАГРУЗКА СЕКРЕТОВ
    secrets_file = Path("secrets.json")
    if not secrets_file.exists():
        logger.error("❌ ОШИБКА: Файл secrets.json не найден! Создай его на основе secrets.example.json")
        sys.exit(1)
        
    with open(secrets_file, 'r', encoding='utf-8') as f:
        secrets = json.load(f)
        
    bybit_cfg = secrets.get("bybit", {})
    api_key = bybit_cfg.get("api_key")
    api_secret = bybit_cfg.get("api_secret")
    use_demo = bybit_cfg.get("use_demo", True)

    if not api_key or not api_secret:
        logger.error("❌ ОШИБКА: API ключи пусты в secrets.json. Проверь файл.")
        sys.exit(1)
        
    logger.info("✅ Секреты успешно и безопасно загружены из secrets.json")

    bus = EventBus()
    storage = PassportStorage("data/passports")

    rest_url = "https://api-demo.bybit.com" if use_demo else "https://api-testnet.bybit.com"
    ws_url = "wss://stream-demo.bybit.com/v5/private" if use_demo else "wss://stream-testnet.bybit.com/v5/private"

    rest = BybitRestClient(api_key, api_secret, rest_url, recv_window=20000)
    uds = BybitPrivateWSClient(api_key, api_secret, ws_url, bus)
    
    logger.info("⏱️ Синхронизация времени с сервером Bybit...")
    await rest.sync_time()
    asyncio.create_task(rest.start_periodic_sync(interval_sec=30))
    logger.info("⏱️ Запущена периодическая синхронизация времени (каждые 5 мин)")

    om = OrderManager(rest, category="linear", event_bus=bus)
    monitor = PositionMonitor(config, bus, om, storage)

    try:
        loaded_passports = storage.load_all()
        recovered = 0
        for passport in loaded_passports:
            if not is_terminal(passport.status):
                monitor.active_passports[passport.passport_id] = passport
                monitor._get_manager(passport)
                recovered += 1
                logger.info(f"📂 Подхвачен активный паспорт: {passport.passport_id} "
                            f"[{passport.symbol} {passport.side} @ {passport.entry_price}] "
                            f"status={passport.status} SL={passport.sl_price} TP1={passport.tp1_price} TP2={passport.tp2_price}")
        logger.info(f"📦 Recovery: загружено {len(loaded_passports)} паспортов, активных подхвачено: {recovered}")
    except Exception as e:
        logger.error(f"❌ Ошибка загрузки паспортов при старте: {e}", exc_info=True)

    symbols = config.get("trading.symbols", ["SOLUSDT"])
    instruments_cfg = config.get("instruments", {})
    
    active_symbols = [
        s for s in symbols 
        if instruments_cfg.get(s, {}).get("enabled", False)
    ]
    
    if not active_symbols:
        logger.error("❌ Нет активных символов в конфиге!")
        sys.exit(1)
        
    logger.info(f" Активные инструменты: {', '.join(active_symbols)}")

    public_ws_clients = []
    market_buffers = {}
    
    for symbol in active_symbols:
        pub_ws = BybitPublicWSClient(symbol=symbol, event_bus=bus)
        public_ws_clients.append(pub_ws)
        
        mb = MarketBuffer(event_bus=bus, symbol=symbol)
        market_buffers[symbol] = mb
        
        logger.info(f"📡 Подписка на публичные данные: {symbol}")

    recons = []
    for symbol in active_symbols:
        recon = ReconciliationEngine(
            event_bus=bus,
            rest=rest,
            storage=storage,
            get_active_passports=lambda: monitor.active_passports,
            get_manager=lambda p: monitor._get_manager(p),
            order_manager=om,
            symbol=symbol,
            category="linear",
            interval_sec=30,
            silence_sec=300,
        )
        recons.append(recon)

    try:
        logger.info("🚀 Запуск компонентов...")
        uds_task = asyncio.create_task(uds.connect())
        
        public_ws_tasks = [asyncio.create_task(ws.connect()) for ws in public_ws_clients]

        # ✅ СТРАТЕГИИ СОЗДАЁМ ПЕРВЫМИ (подписываются на события ДО старта MarketBuffer)
        from analytics.statistics_engine import StatisticsEngine
        from analytics.golden_bounce.strategy import GoldenBounceStrategy

        shadow_mode = config.get("system.shadow_mode", True)
        
        stats_engines = {}
        strategies = {}
        
        for symbol in active_symbols:
            stats_engine = StatisticsEngine(
                event_bus=bus, 
                window_size=100, 
                min_observations=60,
                symbol=symbol
            )
            stats_engines[symbol] = stats_engine
        
        for symbol in active_symbols:
            try:
                gb_strategy = GoldenBounceStrategy(
                    event_bus=bus,
                    order_manager=om,
                    passport_storage=storage,
                    position_monitor=monitor,
                    market_buffer=market_buffers.get(symbol),
                    config=config,
                    symbol=symbol
                )
                strategies[symbol] = gb_strategy
                
                if shadow_mode:
                    logger.info(f"👻 [{symbol}] GoldenBounceStrategy работает в ТЕНЕВОМ режиме")
                else:
                    logger.info(f"🎯 [{symbol}] GoldenBounceStrategy работает в БОЕВОМ режиме")
                
                logger.info(f"✅ [{symbol}] Стратегия создана, active_zones={len(gb_strategy.active_zones)}")
                    
            except Exception as e:
                logger.error(f"❌ [{symbol}] Критическая ошибка инициализации GoldenBounceStrategy: {e}", exc_info=True)

        # ✅ ТЕПЕРЬ запускаем MarketBuffer (стратегии уже подписаны)
        for symbol, mb in market_buffers.items():
            await mb.bootstrap_atr(rest, "spot", symbol)
            await mb.start()

        logger.info("🔄 Проверка наличия открытых позиций...")
        try:
            positions = await rest._request("GET", "/v5/position/list", {"category": "linear", "settleCoin": "USDT"}, signed=True)
            for pos in positions.get("list", []):
                sym = pos.get("symbol")
                if sym in active_symbols and float(pos.get("size", 0)) > 0:
                    logger.warning(f"⚠️ Найдена открытая позиция: {pos.get('size')} {sym}")
        except Exception as e:
            logger.error(f"❌ Ошибка проверки позиций: {e}")

        for recon in recons:
            await recon.start()

        signal_source = config.get("system.signal_source", "off")
        if signal_source == "random":
            asyncio.create_task(signal_generator(rest, om, monitor, storage, interval_seconds=180))
            logger.info("🎲 Источник сигналов: RANDOM (тестовый генератор)")
        else:
            logger.info("🔕 Источник сигналов: ВЫКЛЮЧЕН (только сбор рыночных данных)")

        stop_event = asyncio.Event()
        def signal_handler(sig, frame):
            logger.info("🛑 Получен сигнал завершения (Ctrl+C)...")
            stop_event.set()

        signal.signal(signal.SIGINT, signal_handler)
        signal.signal(signal.SIGTERM, signal_handler)

        logger.info("✅ Платформа работает. Сбор публичных данных активен.")

        asyncio.create_task(_event_bus_diagnostics(bus, interval_sec=60))
        logger.info("🔍 Запущена диагностика EVENT_BUS (вывод в консоль каждые 60 сек)")

        await stop_event.wait()                

    finally:
        logger.info("🛑 Остановка платформы...")
        for recon in recons:
            await recon.stop()
        for mb in market_buffers.values():
            await mb.stop()
        for ws in public_ws_clients:
            await ws.stop()
        await uds.stop()
        await rest.close()
        logger.info("✅ Платформа остановлена")

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n🛑 Завершение по Ctrl+C")