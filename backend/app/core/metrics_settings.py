"""Listener configuration for processes that cannot reach the application DB."""

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings


class MetricsSettings(BaseSettings):
    metrics_enabled: bool = False
    metrics_host: str = "127.0.0.1"
    metrics_port: int = Field(default=9100, ge=1, le=65535)


@lru_cache(maxsize=1)
def get_local_metrics_settings() -> MetricsSettings:
    return MetricsSettings()
