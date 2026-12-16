"""兼容既有导入，静态值与运行时校验由 core 提供。"""
from core.config import validate_production_config
from core.constants import (
    AI_ALLOWED_MODELS, CITY_LOCATION_MAP, COMMUNITY_COORDS_GCJ, DEFAULT_CITY,
    DEFAULT_LOCATION, WEAK_SECRET_KEYWORDS,
)

__all__ = [
    'validate_production_config', 'AI_ALLOWED_MODELS', 'CITY_LOCATION_MAP',
    'COMMUNITY_COORDS_GCJ', 'DEFAULT_CITY', 'DEFAULT_LOCATION', 'WEAK_SECRET_KEYWORDS',
]
