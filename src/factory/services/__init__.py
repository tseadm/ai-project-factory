"""Сервисный слой: детерминированные компоненты (не LLM).

- Budget Router (раздел 4.1)
- Reality Filter / дедупликация (раздел 2.2)
- GateRegistry / permission-система (раздел 0)
- Notion-синхронизация (раздел 3.3)
- Notifier (Telegram/Slack)
- GitService (исполнитель и QA)
"""

from factory.domain.gate import PermissionDenied
from factory.services.budget_router import (
    Assignment,
    BudgetExhausted,
    BudgetRouter,
)
from factory.services.git_service import GitError, GitService
from factory.services.notifier import Notifier
from factory.services.notion import NotionClient
from factory.services.permissions import GateRegistry
from factory.services.reality_filter import RealityFilter, RealityFilterResult

__all__ = [
    "Assignment",
    "BudgetExhausted",
    "BudgetRouter",
    "GitError",
    "GitService",
    "GateRegistry",
    "Notifier",
    "NotionClient",
    "PermissionDenied",
    "RealityFilter",
    "RealityFilterResult",
]
