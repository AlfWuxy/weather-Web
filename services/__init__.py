# -*- coding: utf-8 -*-
"""Service initialization helpers."""


def init_services(app):
    """Initialize services and register dependency injection hooks."""
    from services.weather_service import WeatherService
    from core.weather import register_weather_fetcher

    with app.app_context():
        weather_service = WeatherService()
        register_weather_fetcher(weather_service)
    # 只有应用初始化时显式传入的聚合快照才可以登记。常规启动不查找、不打开任何病例文件。
    snapshots = app.config.pop("CLINIC_REVIEW_SNAPSHOTS", None)
    if app.config.get("CLINIC_PROJECTION_ENABLED") is True:
        from services.clinic_projection import attach_review_registry
        attach_review_registry(app, snapshots)
    return weather_service
