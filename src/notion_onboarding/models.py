"""Modelos normalizados del workbook."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date


@dataclass(slots=True)
class Project:
    key: str
    name: str
    client: str
    start_date: date | None
    launch_date: date | None
    last_updated: date | None
    objective: str = ""
    success_criteria: str = ""
    app_url: str = ""
    web_url: str = ""
    admin_url: str = ""


@dataclass(slots=True)
class Week:
    key: str
    name: str
    start_date: date | None
    end_date: date | None
    project_key: str
    order: int


@dataclass(slots=True)
class Module:
    key: str
    name: str
    area: str
    plan: str
    original_status: str
    original_progress: float | None
    week_key: str | None
    will_implement: bool
    visible: bool
    tutorial_label: str
    tutorial_url: str
    source_sheet: str
    project_key: str
    order: int


@dataclass(slots=True)
class Task:
    key: str
    title: str
    detail: str
    task_type: str
    original_status: str
    completed: bool
    section: str
    section_url: str
    detail_url: str
    tutorial_label: str
    tutorial_url: str
    module_key: str | None
    week_key: str | None
    project_key: str
    source_sheet: str
    source_row: int
    order: int


@dataclass(slots=True)
class Dataset:
    project: Project
    weeks: list[Week]
    modules: list[Module]
    tasks: list[Task]
    issues: list[str] = field(default_factory=list)

    @property
    def completed_tasks(self) -> int:
        return sum(task.completed for task in self.tasks)
