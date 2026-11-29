"""
Хранилище паспортов сделок. Сохраняет их в формате JSON.
V2: Один файл на паспорт (перезаписывается при каждом обновлении).
V3: Добавлен метод load_all() для загрузки паспортов при старте.
V3.1: Исправлен BOM-баг (utf-8-sig вместо utf-8).
"""
import json
import logging
from pathlib import Path
from execution.passport import TradePassport

logger = logging.getLogger("plato.passport_storage")

class PassportStorage:
    def __init__(self, base_dir: str = "data/passports"):
        self.storage_dir = Path(base_dir)
        self.storage_dir.mkdir(parents=True, exist_ok=True)
        logger.info(f"💾 Хранилище паспортов инициализировано: {self.storage_dir.absolute()}")

    def save(self, passport: TradePassport):
        filename = f"{passport.passport_id}_{passport.symbol}.json"
        file_path = self.storage_dir / filename
        
        try:
            data = passport.to_dict()
            with open(file_path, 'w', encoding='utf-8') as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
        except Exception as e:
            logger.error(f"❌ Ошибка сохранения паспорта {passport.passport_id}: {e}")

    def load_all(self) -> list:
        """Загружает все паспорта из папки хранения."""
        passports = []
        
        try:
            for file_path in self.storage_dir.glob("*.json"):
                try:
                    # ✅ ИСПРАВЛЕНО: utf-8-sig читает BOM, если он есть, и игнорирует его
                    with open(file_path, 'r', encoding='utf-8-sig') as f:
                        data = json.load(f)
                    
                    passport = TradePassport.from_dict(data)
                    passports.append(passport)
                    logger.debug(f"📂 Загружен паспорт: {file_path.name} (status={passport.status})")
                    
                except Exception as e:
                    logger.error(f"❌ Ошибка загрузки паспорта {file_path.name}: {e}")
            
            logger.info(f"📦 Загружено паспортов из хранилища: {len(passports)}")
            
        except Exception as e:
            logger.error(f"❌ Ошибка чтения папки паспортов: {e}")
        
        return passports