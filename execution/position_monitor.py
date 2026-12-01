"""
Монитор позиций V2. Слушает UDS, управляет жизненным циклом через PassportManager,
сохраняет паспорта. Все смены статуса — только через manager.set_state().
"""
import logging
from datetime import datetime, timezone
from typing import Optional
from core.event_bus import EventBus
from execution.passport import TradePassport, CloseReason
from execution.passport_manager import PassportManager, TransitionError
from execution.order_manager import OrderManager
from execution.passport_storage import PassportStorage

logger = logging.getLogger("plato.position_monitor")


class PositionMonitor:
    def __init__(self, config, event_bus: EventBus, order_manager: OrderManager, storage: PassportStorage):
        self.config = config
        self.bus = event_bus
        self.om = order_manager
        self.storage = storage
        self.active_passports: dict[str, TradePassport] = {}
        self.managers: dict[str, PassportManager] = {}

        self.bus.subscribe("UDS:ORDER_UPDATE", self._on_order_update)
        self.bus.subscribe("EXEC:NEW_TRADE", self._on_new_trade)
        self.bus.subscribe("ORDER:TIMER_CANCELLED", self._on_timer_cancelled)
        self.bus.subscribe("UDS:POSITION_UPDATE", self._on_position_update)
        
        # ✅ ПУТЬ Б: Подписка на отклонение ордера Order Manager-ом (страховочная сетка)
        self.bus.subscribe("EXEC:ORDER_REJECTED", self._on_order_rejected_event)

    def _get_manager(self, passport: TradePassport) -> PassportManager:
        if passport.passport_id not in self.managers:
            self.managers[passport.passport_id] = PassportManager(passport)
        return self.managers[passport.passport_id]

    def _safe_transition(self, passport, new_status: str, 
                         reason: str = "", details: str = "", source: str = "SYSTEM") -> bool:
        mgr = self._get_manager(passport)
        if mgr.current_state() == "CLOSED":
            return False
        try:
            return mgr.set_state(new_status, reason, details, source)
        except TransitionError as e:
            logger.warning(f"⚠️ [{passport.passport_id}] Переход проигнорирован: {e}")
            return False

    def _on_new_trade(self, passport: TradePassport):
        self.active_passports[passport.passport_id] = passport
        self._get_manager(passport)
        
        # ✅ FIX: Если паспорт пришёл от RECON (exchange_verified=True), сразу переводим в POSITION_OPEN
        if passport.exchange_verified and passport.status == "IDLE":
            self._safe_transition(passport, "POSITION_OPEN", 
                                reason="recon confirmed position", source="RECON")
            logger.info(f"🛰️ [{passport.passport_id}] RECON паспорт переведён в POSITION_OPEN")
        
        logger.info(f"📋 [{passport.passport_id}] Паспорт добавлен в мониторинг")

    # ✅ ПУТЬ А: Метод для стратегии, чтобы проверить наличие позиции ДО создания паспорта
    def has_active_position(self, symbol: str) -> bool:
        """Возвращает True, если по символу уже есть активный (незакрытый) паспорт."""
        for p in self.active_passports.values():
            if p.symbol == symbol:
                status = self._get_manager(p).current_state()
                if status not in ("CLOSED", "ORDER_CANCELLED", "ORDER_REJECTED"):
                    return True
        return False

    # ✅ ПУТЬ Б: Обработчик события отклонения от Order Manager
    async def _on_order_rejected_event(self, data: dict):
        passport_id = data.get("passport_id")
        reason = data.get("reason", "UNKNOWN")
        
        # ✅ ПРОВЕРКА: если passport_id отсутствует, логируем и выходим
        if not passport_id:
            logger.warning(f"🛑 ORDER_REJECTED: получено событие без passport_id. Reason: {reason}")
            return
            
        await self._handle_order_rejected(passport_id, reason)

    async def _handle_order_rejected(self, passport_id: str, reason: str):
        """
        Обрабатывает отклонение ордера (например, POSITION_EXISTS или Qty invalid).
        Переводит паспорт в ORDER_REJECTED и гарантированно удаляет его из активных словарей,
        предотвращая появление "зомби-паспортов" и ERROR_STATE.
        """
        passport = self.active_passports.get(passport_id)
        if not passport:
            return
            
        # 1. Переводим в терминальное состояние
        self._safe_transition(passport, "ORDER_REJECTED", reason=reason, source="SYSTEM")
        passport.add_event("ERROR: ENTRY_FAILED", details=reason, source="SYSTEM")
        
        # 2. Сохраняем финальное состояние
        self.storage.save(passport)
        
        # 3. КРИТИЧЕСКАЯ ОЧИСТКА: удаляем зомби из словарей мониторинга
        self.active_passports.pop(passport_id, None)
        self.managers.pop(passport_id, None)
        
        logger.warning(f"🛑 [{passport_id}] Ордер отклонен ({reason}). Паспорт закрыт и удален из мониторинга.")        

    def _find_passport_by_order_id(self, order_id: Optional[str]) -> Optional[TradePassport]:
        if not order_id:
            return None
        for passport in self.active_passports.values():
            for order in passport.orders:
                if order.get("order_id") == order_id:
                    return passport
        return None

    def _update_order_status(self, passport: TradePassport, order_id: str, new_status: str):
        for order in passport.orders:
            if order.get("order_id") == order_id:
                order["status"] = new_status
                order["updated_at"] = datetime.now(timezone.utc).isoformat()
                break

    def _finalize_closed(self, passport: TradePassport, exit_reason: str,
                         exit_price: float, exit_qty: float, exec_fee: float,
                         leg_field: str, close_status: str = "CLOSED"):
        commission = exec_fee if exec_fee > 0 else passport.calculate_commission(exit_price, exit_qty)
        passport.commission += commission
        leg_pnl = passport.calculate_leg_pnl(exit_price, exit_qty)
        setattr(passport, leg_field, leg_pnl)

        passport.exit_reason = exit_reason
        passport.exit_price = exit_price
        passport.gross_pnl = passport.tp1_pnl + passport.tp2_pnl + passport.sl_pnl
        passport.realized_pnl = passport.gross_pnl - passport.commission

        passport.add_event(
            "EXCHANGE: CLOSED",
            f"Причина: {exit_reason}, Gross: {passport.gross_pnl:.2f}, "
            f"Comm: {passport.commission:.4f}, Realized: {passport.realized_pnl:.2f}",
            source="UDS",
        )
        logger.info(f"🏁 [{passport.passport_id}] Закрыта. {exit_reason}, Realized P&L: {passport.realized_pnl:.2f} USDT")

        self._safe_transition(passport, close_status, reason=exit_reason, source="UDS")
        self.storage.save(passport)
        self.active_passports.pop(passport.passport_id, None)
        self.managers.pop(passport.passport_id, None)
        return leg_pnl

    async def _on_timer_cancelled(self, data: dict):
        order_id = data.get("order_id")
        if not order_id:
            return

        cancelled_qty = data.get("cancelled_qty", 0)
        filled_qty = data.get("filled_qty", 0)

        passport = self._find_passport_by_order_id(order_id)
        if not passport:
            return

        self._update_order_status(passport, order_id, "Cancelled")

        if filled_qty > 0:
            passport.filled_qty = filled_qty
            passport.position_size = filled_qty
            passport.fill_price = passport.entry_price if passport.fill_price == 0 else passport.fill_price
            passport.add_event("TIMER: PARTIAL_FILL",
                               f"Частичное исполнение: {filled_qty}, отменено: {cancelled_qty}",
                               source="TIMER")
            self._safe_transition(passport, "PARTIAL_FILL",
                                  reason=f"filled={filled_qty}, cancelled={cancelled_qty}", source="TIMER")
            logger.info(f"⚠️ [{passport.passport_id}] Частичное исполнение: {filled_qty} {passport.symbol}")
            await self.om.place_protective_orders(passport)
        else:
            passport.add_event("TIMER: CANCELLED",
                               f"Ордер {order_id} отменён таймером. Объём: {cancelled_qty}",
                               source="TIMER")
            self._safe_transition(passport, "ORDER_CANCELLED",
                                  reason="TTL expired, no fill", source="TIMER")
            logger.info(f"⏱️ [{passport.passport_id}] Ордер отменён таймером")

        self.storage.save(passport)
        if self._get_manager(passport).current_state() in ("ORDER_CANCELLED",):
            self.active_passports.pop(passport.passport_id, None)
            self.managers.pop(passport.passport_id, None)

    async def _on_position_update(self, data: list):
        for pos_info in data:
            symbol = pos_info.get("symbol")
            size = float(pos_info.get("size", 0))

            if not symbol:
                continue

            if size == 0:
                for passport in list(self.active_passports.values()):
                    if passport.symbol != symbol:
                        continue
                        
                    mgr = self._get_manager(passport)
                    current_state = mgr.current_state()
                    
                    if current_state in ("ORDER_PREPARING", "ORDER_SENT", "ORDER_PENDING", "PARTIAL_FILL"):
                        continue
                    
                    if current_state in ("POSITION_OPEN", "TP1_PARTIAL_CLOSE"):
                        # ✅ ИСПРАВЛЕНО: Находим exit_price из исполненных ордеров
                        exit_price = 0.0
                        exit_reason = "UNKNOWN"
                        exit_qty = passport.position_size
                        
                        # Ищем последний исполненный ордер (SL, TP1, TP2)
                        for order in reversed(passport.orders):
                            if order.get("status") == "Filled" and order.get("type") in ("STOP_SL", "STOP_SL_BE", "STOP_SL_PROTECT", "LIMIT_TP1", "LIMIT_TP2"):
                                exit_price = float(order.get("price", 0))
                                order_type = order.get("type", "")
                                if "TP1" in order_type:
                                    exit_reason = "TP1"
                                elif "TP2" in order_type:
                                    exit_reason = "TP2"
                                elif "SL" in order_type:
                                    exit_reason = "SL"
                                exit_qty = float(order.get("qty", exit_qty))
                                break
                        
                        # Если не нашли исполненный ордер — используем SL как fallback
                        if exit_price == 0.0:
                            exit_price = passport.sl_price
                            exit_reason = "SL"
                            logger.warning(f"⚠️ [{passport.passport_id}] Не найден исполненный ордер, используем SL={exit_price}")
                        
                        # ✅ ИСПРАВЛЕНО: Считаем PnL
                        passport.is_closing = True
                        passport.closing_source = "UDS"
                        
                        await self.om.cancel_all_protective_orders(passport)
                        
                        # Считаем PnL для оставшегося количества
                        if exit_qty > 0:
                            leg_pnl = passport.calculate_leg_pnl(exit_price, exit_qty)
                            if exit_reason == "TP1":
                                passport.tp1_pnl = leg_pnl
                            elif exit_reason == "TP2":
                                passport.tp2_pnl = leg_pnl
                            else:
                                passport.sl_pnl = leg_pnl
                        
                        passport.exit_reason = exit_reason
                        passport.exit_price = exit_price
                        passport.gross_pnl = passport.tp1_pnl + passport.tp2_pnl + passport.sl_pnl
                        passport.realized_pnl = passport.gross_pnl - passport.commission

                        # ✅ Онлайн-табло: фиксируем закрытие
                        level = "tp1" if exit_reason == "TP1" else ("tp2" if exit_reason == "TP2" else "sl")
                        passport.mark_hit(level)
                        passport.update_live(exit_price)                        
                        
                        passport.add_event("EXCHANGE: POSITION_CLOSED",
                                           f"Позиция закрыта биржей (size=0). Exit: {exit_price}, Reason: {exit_reason}, PnL: {passport.realized_pnl:.2f}",
                                           source="UDS")
                        
                        if not self._safe_transition(passport, "CLOSED",
                                                     reason=f"position size=0, exit={exit_reason}", source="UDS"):
                            passport.status = "CLOSED"
                            passport.closed_at = datetime.now(timezone.utc)
                        if not passport.closed_at:
                            passport.closed_at = datetime.now(timezone.utc)
                            
                        logger.info(f"🏁 [{passport.passport_id}] Позиция закрыта биржей → CLOSED. Exit: {exit_price}, PnL: {passport.realized_pnl:.2f}")
                        self.storage.save(passport)
                        self.active_passports.pop(passport.passport_id, None)
                        self.managers.pop(passport.passport_id, None)

    async def _on_order_update(self, data: list):
        for order_info in data:
            order_id = order_info.get("orderId")
            if not order_id:
                continue

            status = order_info.get("orderStatus")
            passport = self._find_passport_by_order_id(order_id)
            if not passport:
                continue

            logger.info(f"📡 [Monitor] order_id={order_id}, status={status}")
            exec_fee = float(order_info.get("cumExecFee", 0))
            is_entry = bool(passport.orders and passport.orders[0].get("order_id") == order_id)
            order_type = next((o.get("type") for o in passport.orders if o.get("order_id") == order_id), "")

            if status == "Cancelled":
                self._update_order_status(passport, order_id, "Cancelled")
                passport.add_event("EXCHANGE: ORDER_CANCELLED",
                                   f"Ордер {order_id} ({order_type}) отменён биржей", source="UDS")
                if is_entry and passport.filled_qty == 0:
                    self._safe_transition(passport, "ORDER_CANCELLED",
                                          reason="entry cancelled by exchange", source="UDS")
                    self.storage.save(passport)
                    self.active_passports.pop(passport.passport_id, None)
                    self.managers.pop(passport.passport_id, None)
                    continue
                self.storage.save(passport)

            elif status == "PartiallyFilled" and is_entry:
                self._update_order_status(passport, order_id, "PartiallyFilled")
                cum_qty = float(order_info.get("cumExecQty", 0))
                passport.filled_qty = cum_qty
                passport.position_size = cum_qty
                avg = float(order_info.get("avgPrice", passport.entry_price))
                if avg > 0:
                    passport.entry_price = avg
                    passport.fill_price = avg
                passport.add_event("EXCHANGE: PARTIAL_FILL",
                                   f"Исполнено {cum_qty} из {passport.planned_size}", source="UDS")
                self._safe_transition(passport, "PARTIAL_FILL",
                                      reason=f"partial {cum_qty}", source="UDS")
                logger.info(f"📊 [{passport.passport_id}] Частичное исполнение: {cum_qty} {passport.symbol}")
                self.storage.save(passport)

            elif is_entry and status == "Filled":
                self.om.order_timer.cancel_timer(order_id)
                self._update_order_status(passport, order_id, "Filled")

                avg = float(order_info.get("avgPrice", passport.entry_price))
                if avg > 0:
                    passport.entry_price = avg
                    passport.fill_price = avg
                passport.filled_qty = float(order_info.get("cumExecQty", passport.planned_size))
                passport.position_size = passport.filled_qty
                passport.exchange_verified = True

                # ✅ Инициализация онлайн-табло
                passport.update_live(passport.entry_price)
                passport.live["tp1_hit"] = False
                passport.live["tp2_hit"] = False
                passport.live["sl_hit"] = False
                passport.live["be_activated"] = False

                entry_comm = exec_fee if exec_fee > 0 else passport.calculate_commission(passport.entry_price, passport.filled_qty)
                passport.commission += entry_comm

                sl_dist = abs(passport.entry_price - passport.sl_price)
                passport.actual_risk_usdt = passport.filled_qty * sl_dist
                passport.cap_applied = passport.filled_qty < (passport.target_risk_usdt / sl_dist - 1e-9) if sl_dist > 0 else False

                passport.add_event("EXCHANGE: FILLED",
                                   f"Вход исполнен по {passport.entry_price}. Комиссия: {entry_comm:.4f}",
                                   source="UDS")
                self._get_manager(passport).log_exchange_verified(order_id, passport.entry_price, passport.filled_qty)

                cur = self._get_manager(passport).current_state()
                if cur == "PARTIAL_FILL":
                    self._safe_transition(passport, "POSITION_OPEN", reason="entry fully filled", source="UDS")
                else:
                    self._safe_transition(passport, "POSITION_OPEN", reason="entry filled", source="UDS")

                passport.add_event("GUARD_REGISTERED",
                                   f"Защита: SL={passport.sl_price}, TP1={passport.tp1_price}, TP2={passport.tp2_price}",
                                   source="GUARD")
                logger.info(f"🎯 [{passport.passport_id}] Вход по {passport.entry_price}. Ставлю защиту...")
                await self.om.place_protective_orders(passport)
                self.storage.save(passport)

            elif order_type == "LIMIT_TP1" and status in ("Filled", "PartiallyFilled"):
                self._update_order_status(passport, order_id, "Filled")
                tp1_qty = passport.position_size / 2.0
                tp1_pnl = passport.calculate_leg_pnl(passport.tp1_price, tp1_qty)
                tp1_comm = exec_fee if exec_fee > 0 else passport.calculate_commission(passport.tp1_price, tp1_qty)
                passport.commission += tp1_comm
                passport.tp1_pnl = tp1_pnl
                passport.gross_pnl = passport.tp1_pnl + passport.tp2_pnl + passport.sl_pnl
                passport.realized_pnl = passport.gross_pnl - passport.commission

                # ✅ Онлайн-табло: TP1 достигнут
                passport.mark_hit("tp1")
                passport.update_live(passport.tp1_price)

                passport.add_event("EXCHANGE: TP1_FILLED",
                                f"TP1 исполнен. P&L: {tp1_pnl:.2f}, комиссия: {tp1_comm:.4f}", source="UDS")
                self._safe_transition(passport, "TP1_PARTIAL_CLOSE",
                                    reason=f"TP1 filled, pnl={tp1_pnl:.2f}", source="UDS")

                try:
                    commission_rate = self.config.get("trading", {}).get("structure_validation", {}).get("commission_rate", 0.0004)
                    buffer_mult = self.config.get("trading", {}).get("structure_validation", {}).get("tp2_protection_buffer_mult", 3.0)
                    buffer = passport.entry_price * commission_rate * buffer_mult

                    # ✅ FIX: получаем текущую цену для проверки trigger direction
                    current_price = passport.live.get("current_price", 0)
                    if current_price == 0:
                        current_price = float(order_info.get("avgPrice", passport.tp1_price))

                    if passport.side == "LONG":
                        new_sl_price = passport.entry_price + buffer
                        # Bybit требует trigger < current для LONG stop-sell (Falling)
                        if new_sl_price >= current_price:
                            new_sl_price = round(current_price * 0.9995, 5)
                            passport.add_event("INFO: BE_SL_ADJUSTED",
                                f"SL скорректирован: {new_sl_price:.4f} < current {current_price:.4f}")
                    else:
                        new_sl_price = passport.entry_price - buffer
                        # Bybit требует trigger > current для SHORT stop-buy (Rising)
                        if new_sl_price <= current_price:
                            new_sl_price = round(current_price * 1.0005, 5)
                            passport.add_event("INFO: BE_SL_ADJUSTED",
                                f"SL скорректирован: {new_sl_price:.4f} > current {current_price:.4f}")

                    filled_tp1_qty = next(
                        (o.get("qty", 0) for o in passport.orders
                        if o.get("type") == "LIMIT_TP1" and o.get("status") == "Filled"),
                        0
                    )

                    # ✅ ИСПРАВЛЕНИЕ FLOATING POINT: Считаем остаток и округляем до шага биржи
                    min_step_map = {
                        "SOLUSDT": 0.1, "LINKUSDT": 1.0, "ETHUSDT": 0.01,
                        "BTCUSDT": 0.001, "BNBUSDT": 0.01, "AVAXUSDT": 0.1
                    }
                    min_step = min_step_map.get(passport.symbol, 0.01)
                    import math
                    raw_remaining = passport.position_size - filled_tp1_qty
                    remaining_qty = math.floor(raw_remaining / min_step) * min_step
                    decimals = len(str(min_step).split('.')[-1]) if '.' in str(min_step) else 0
                    remaining_qty_str = f"{remaining_qty:.{decimals}f}"

                    if remaining_qty > 0:
                        old_sl = next((o for o in passport.orders if o.get("type") == "STOP_SL" and o.get("status") == "New"), None)
                        if old_sl:
                            await self.om.rest.cancel_order(self.om.category, passport.symbol, old_sl["order_id"])
                            old_sl["status"] = "Cancelled"
                            passport.add_event("ACTION: SL_RESIZED", f"Старый SL ({old_sl['order_id']}) отменен для breakeven protect")

                        trigger_dir = 1 if passport.side == "SHORT" else 2

                        new_sl_res = await self.om.rest.place_order(
                            category=self.om.category, symbol=passport.symbol,
                            side="Buy" if passport.side == "SHORT" else "Sell",
                            qty=remaining_qty_str, price="", order_type="Market",
                            trigger_price=str(new_sl_price), trigger_direction=trigger_dir,
                            reduce_only=True
                        )
                        new_sl_id = new_sl_res.get("orderId")
                        if new_sl_id:
                            passport.add_order_record(new_sl_id, "STOP_SL_BE", "New", float(new_sl_price), float(remaining_qty))
                            passport.add_event("SUCCESS: BREAKEVEN_PROTECT_ACTIVE", f"SL перенесен в безубыток: {new_sl_price:.4f} на {remaining_qty_str} {passport.symbol}")
                            logger.info(f"🛡️ [{passport.passport_id}] BREAKEVEN_PROTECT: SL moved to {new_sl_price:.4f} for {remaining_qty_str} {passport.symbol}")
                        else:
                            passport.add_event("ERROR: BREAKEVEN_PROTECT_FAILED", "Биржа не вернула orderId для нового SL")
                            logger.error(f"❌ [{passport.passport_id}] Ошибка breakeven_protect: нет orderId")
                except Exception as e:
                    passport.add_event("ERROR: BREAKEVEN_PROTECT_EXCEPTION", str(e))
                    logger.error(f"❌ [{passport.passport_id}] Исключение при breakeven_protect: {e}")

                self.storage.save(passport)

            elif order_type in ("LIMIT_TP2", "STOP_SL", "STOP_SL_BE", "STOP_SL_PROTECT") and status == "Filled":
                # КРИТИЧЕСКОЕ ИСПРАВЛЕНИЕ: Ставим флаг перед финализацией
                passport.is_closing = True
                passport.closing_source = "UDS"
                
                self._update_order_status(passport, order_id, "Filled")
                await self.om.cancel_all_protective_orders(passport)

                exit_qty = float(order_info.get("cumExecQty", passport.position_size))

                if order_type == "LIMIT_TP2":
                    reason = "TP2"
                    price = passport.tp2_price
                    leg = "tp2_pnl"
                elif order_type in ("STOP_SL_BE", "STOP_SL_PROTECT"):
                    reason = "TP2_PROTECT" if order_type == "STOP_SL_PROTECT" else "BE"
                    price = float(order_info.get("avgPrice", passport.entry_price)) or passport.entry_price
                    leg = "sl_pnl"
                else:
                    reason = "SL"
                    price = float(order_info.get("avgPrice", passport.sl_price)) or passport.sl_price
                    leg = "sl_pnl"

                commission = exec_fee if exec_fee > 0 else passport.calculate_commission(price, exit_qty)
                passport.commission += commission
                leg_pnl = passport.calculate_leg_pnl(price, exit_qty)
                setattr(passport, leg, leg_pnl)
                passport.exit_reason = reason
                passport.exit_price = price
                passport.gross_pnl = passport.tp1_pnl + passport.tp2_pnl + passport.sl_pnl
                passport.realized_pnl = passport.gross_pnl - passport.commission

                # ✅ Онлайн-табло: фиксируем уровень и финальную цену
                level = "tp2" if order_type == "LIMIT_TP2" else ("be" if order_type in ("STOP_SL_BE",) else "sl")
                passport.mark_hit(level)
                passport.update_live(price)                

                passport.add_event("EXCHANGE: CLOSED",
                                   f"Причина: {reason}, Gross: {passport.gross_pnl:.2f}, "
                                   f"Comm: {passport.commission:.4f}, Realized: {passport.realized_pnl:.2f}",
                                   source="UDS")
                logger.info(f"🏁 [{passport.passport_id}] Закрыта. {reason}, Realized: {passport.realized_pnl:.2f}")

                if order_type == "LIMIT_TP2":
                    self._safe_transition(passport, "TP_FULL_CLOSE", reason=reason, source="UDS")
                    self._safe_transition(passport, "CLOSED", reason=reason, source="UDS")
                else:
                    self._safe_transition(passport, "SL_TRIGGERED", reason=reason, source="UDS")
                    self._safe_transition(passport, "CLOSED", reason=reason, source="UDS")

                self.storage.save(passport)
                self.active_passports.pop(passport.passport_id, None)
                self.managers.pop(passport.passport_id, None)