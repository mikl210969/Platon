"""
EventBus — шина событий для связи между модулями 2131.
Модули не знают друг о друге, они только публикуют и подписываются на события.
"""

import asyncio
import logging
from typing import Callable, Dict, List, Any
from datetime import datetime

logger = logging.getLogger("plato.event_bus")


class EventBus:
    """Асинхронная шина событий."""
    
    def __init__(self):
        self._subscribers: Dict[str, List[Callable]] = {}
        self._message_log: List[Dict[str, Any]] = []
    
    def subscribe(self, event_name: str, callback: Callable) -> None:
        """Подписаться на событие."""
        if event_name not in self._subscribers:
            self._subscribers[event_name] = []
        self._subscribers[event_name].append(callback)
        logger.debug(f"📥 Подписка на '{event_name}'. Всего подписчиков: {len(self._subscribers[event_name])}")
    
    async def publish(self, event_name: str, data: Any = None) -> None:
        """Опубликовать событие и вызвать всех подписчиков."""
        # Логируем событие (с именем!)
        self._message_log.append({
            "event": event_name,
            "timestamp": datetime.now().isoformat(),
            "subscribers": len(self._subscribers.get(event_name, [])),
            "data": data
        })
        
        # Вызываем подписчиков
        if event_name in self._subscribers:
            for callback in self._subscribers[event_name]:
                try:
                    if asyncio.iscoroutinefunction(callback):
                        await callback(data)
                    else:
                        callback(data)
                except Exception as e:
                    logger.error(f"❌ Ошибка в обработчике события {event_name}: {e}", exc_info=True)
        else:
            # Логируем, что событие опубликовано, но подписчиков нет
            # Это помогает найти разрывы в подписках
            logger.debug(f"⚠️ Событие '{event_name}' опубликовано, но подписчиков нет")
    
    def get_log(self) -> List[Dict[str, Any]]:
        """Вернуть историю событий."""
        return self._message_log.copy()
    
    def get_subscribers_count(self, event_name: str) -> int:
        """Вернуть количество подписчиков на событие."""
        return len(self._subscribers.get(event_name, []))
    
    def get_all_event_names(self) -> List[str]:
        """Вернуть список всех событий, на которые есть подписчики."""
        return list(self._subscribers.keys())