"""FastAPI routers for the AI Companion backend."""

from app.routers import (
    agents,
    auth,
    browser,
    characters,
    chat,
    media,
    notifications,
    payments,
    skills,
    system,
    tools,
)

__all__ = [
    "agents",
    "auth",
    "browser",
    "characters",
    "chat",
    "media",
    "notifications",
    "payments",
    "skills",
    "system",
    "tools",
]
