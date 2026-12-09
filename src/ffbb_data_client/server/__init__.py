"""Modular FastAPI server package for FFBB Data Client."""

from .app import app, custom_openapi, get_client, lifespan

__all__ = ["app", "custom_openapi", "get_client", "lifespan"]
