"""Агентский слой фабрики."""

from factory.agents.base import Agent
from factory.agents.executor import DiffSchema, ExecutorResult, TaskExecutor
from factory.agents.growth import ContentDraft, GrowthAgent, ReportAgent
from factory.agents.ideation import IdeaScoutAgent, ScoutOutcome, scout_ideas
from factory.agents.pitch import PitchAgent
from factory.agents.planner import PlanningCouncil
from factory.agents.qa import PatchProposal, QACouncil, QAOutcome

__all__ = [
    "Agent",
    "ContentDraft",
    "DiffSchema",
    "ExecutorResult",
    "GrowthAgent",
    "IdeaScoutAgent",
    "PatchProposal",
    "PitchAgent",
    "PlanningCouncil",
    "QACouncil",
    "QAOutcome",
    "ReportAgent",
    "ScoutOutcome",
    "TaskExecutor",
    "scout_ideas",
]
