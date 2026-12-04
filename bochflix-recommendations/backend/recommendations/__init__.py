"""
Модуль рекомендательной системы Bochflix (изолированный пакет).
Подключение — одна строка в точке входа: `setup_recommendations(app)`.
Ядро (service, pipeline, repository) не импортирует FastAPI.
"""

from .integration import setup_recommendations

__all__ = ["setup_recommendations"]
