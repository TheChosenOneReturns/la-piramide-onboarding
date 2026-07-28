"""Extracción y normalización del workbook XLSX."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from datetime import date, datetime
from pathlib import Path
from typing import Any

import openpyxl
from openpyxl.cell.cell import Cell
from openpyxl.worksheet.worksheet import Worksheet

from .models import Dataset, Module, Project, Task, Week

PROJECT_KEY = "proyecto:optica-la-piramide"
PLAN_SHEET = "Plan_Implementacion"
BRIEF_SHEET = "Brief"
DUPLICATE_SHEET = "Accesos Rapidos"
USERS_MODULE = "Usuarios y Segmentaciones"
NO_IMPLEMENTATION = "No se implementará aun"
URL_PATTERN = re.compile(r"https?://[^\s]+", re.IGNORECASE)


def slugify(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", value)
    ascii_value = normalized.encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", "-", ascii_value.lower()).strip("-")


def _text(value: Any) -> str:
    if value is None:
        return ""
    return "\n".join(line.rstrip() for line in str(value).strip().splitlines())


def _date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return None


def _url(cell: Cell) -> str:
    if cell.hyperlink and cell.hyperlink.target:
        return cell.hyperlink.target.strip()
    match = URL_PATTERN.search(_text(cell.value))
    return match.group(0).rstrip(".,)") if match else ""


def _task_title(detail: str) -> str:
    for raw_line in detail.splitlines():
        line = raw_line.strip().strip('"')
        if line:
            return line[:180]
    return "Tarea sin título"


def _week_key(name: str) -> str | None:
    return f"semana:{slugify(name)}" if name.startswith("Semana ") else None


def _task_key(namespace: str, *identity_parts: str) -> str:
    """Crea una identidad estable ante movimientos de filas en el workbook."""
    normalized = "\0".join(part.strip().casefold() for part in identity_parts)
    digest = hashlib.sha256(f"{namespace}\0{normalized}".encode()).hexdigest()[:16]
    return f"tarea:{slugify(namespace)}:{digest}"


def _extract_project(
    plan: Worksheet, brief: Worksheet, formula_plan: Worksheet
) -> Project:
    name = _text(plan["B5"].value) or "ÓPTICA LA PIRAMIDE"
    return Project(
        key=PROJECT_KEY,
        name=name,
        client=name,
        start_date=_date(plan["E7"].value),
        launch_date=_date(plan["E8"].value),
        last_updated=_date(plan["B11"].value),
        objective=_text(brief["B8"].value),
        success_criteria=_text(brief["E8"].value),
        app_url=_url(formula_plan["B14"]),
        web_url=_url(formula_plan["B15"]),
        admin_url=_url(formula_plan["B16"]),
    )


def _extract_weeks(plan: Worksheet) -> list[Week]:
    weeks: list[Week] = []
    for order, row in enumerate(range(7, 13), start=1):
        name = _text(plan.cell(row, 11).value) or f"Semana {order}"
        weeks.append(
            Week(
                key=f"semana:{slugify(name)}",
                name=name,
                start_date=_date(plan.cell(row, 12).value),
                end_date=_date(plan.cell(row, 13).value),
                project_key=PROJECT_KEY,
                order=order,
            )
        )
    return weeks


def _extract_modules(
    workbook: openpyxl.Workbook,
    data_plan: Worksheet,
    formula_plan: Worksheet,
) -> list[Module]:
    modules: list[Module] = []
    area = ""
    for order, row in enumerate(range(33, 55), start=1):
        area = _text(data_plan.cell(row, 3).value) or area
        name = _text(data_plan.cell(row, 4).value)
        plan = _text(data_plan.cell(row, 7).value)
        source_sheet = name if name in workbook.sheetnames else ""
        visible = bool(source_sheet and workbook[source_sheet].sheet_state == "visible")
        progress = data_plan.cell(row, 6).value
        modules.append(
            Module(
                key=f"modulo:{slugify(name)}",
                name=name,
                area=area,
                plan=plan,
                original_status=_text(data_plan.cell(row, 5).value),
                original_progress=float(progress)
                if isinstance(progress, (int, float))
                else None,
                week_key=_week_key(plan),
                will_implement=plan != NO_IMPLEMENTATION,
                visible=visible,
                tutorial_label=_text(data_plan.cell(row, 8).value),
                tutorial_url=_url(formula_plan.cell(row, 8)),
                source_sheet=source_sheet,
                project_key=PROJECT_KEY,
                order=order,
            )
        )

    users_sheet = workbook[USERS_MODULE]
    modules.append(
        Module(
            key=f"modulo:{slugify(USERS_MODULE)}",
            name=USERS_MODULE,
            area="Configuración Comunidad",
            plan="Semana 1",
            original_status="En proceso",
            original_progress=None,
            week_key=_week_key("Semana 1"),
            will_implement=True,
            visible=users_sheet.sheet_state == "visible",
            tutorial_label="",
            tutorial_url="",
            source_sheet=USERS_MODULE,
            project_key=PROJECT_KEY,
            order=len(modules) + 1,
        )
    )
    return modules


def _extract_plan_tasks(data_plan: Worksheet, formula_plan: Worksheet) -> list[Task]:
    tasks: list[Task] = []
    order = 1
    for start, end in ((21, 31), (55, 58)):
        stage = ""
        for row in range(start, end + 1):
            stage = _text(data_plan.cell(row, 2).value) or stage
            detail = _text(data_plan.cell(row, 4).value)
            status = _text(data_plan.cell(row, 5).value) or "Pendiente"
            week_name = _text(data_plan.cell(row, 7).value)
            tutorial_url = _url(formula_plan.cell(row, 8))
            detail_url = _url(formula_plan.cell(row, 4))
            tasks.append(
                Task(
                    key=_task_key(PLAN_SHEET, detail, stage),
                    title=_task_title(detail),
                    detail=detail,
                    task_type=stage,
                    original_status=status,
                    completed=status == "Hecho",
                    section="",
                    section_url="",
                    detail_url=detail_url,
                    tutorial_label=_text(data_plan.cell(row, 8).value),
                    tutorial_url=tutorial_url,
                    module_key=None,
                    week_key=_week_key(week_name),
                    project_key=PROJECT_KEY,
                    source_sheet=PLAN_SHEET,
                    source_row=row,
                    order=order,
                )
            )
            order += 1
    return tasks


def _extract_module_tasks(
    formula_workbook: openpyxl.Workbook,
    data_workbook: openpyxl.Workbook,
    modules: list[Module],
    starting_order: int,
) -> list[Task]:
    tasks: list[Task] = []
    order = starting_order
    for module in modules:
        if not module.source_sheet or module.source_sheet == DUPLICATE_SHEET:
            continue
        data_sheet = data_workbook[module.source_sheet]
        formula_sheet = formula_workbook[module.source_sheet]
        empty_task_index = 0
        for row in range(1, data_sheet.max_row + 1):
            completed = data_sheet.cell(row, 2).value
            if not isinstance(completed, bool):
                continue
            raw_detail = _text(data_sheet.cell(row, 3).value)
            detail = raw_detail or "Sin descripción en la hoja de origen."
            section = _text(data_sheet.cell(row, 4).value)
            detail_url = _url(formula_sheet.cell(row, 3))
            section_url = _url(formula_sheet.cell(row, 4))
            tutorial_url = _url(formula_sheet.cell(row, 5))
            if raw_detail:
                identity_detail = raw_detail
                task_title = _task_title(detail)
            else:
                empty_task_index += 1
                identity_detail = f"checkbox-vacio:{empty_task_index}"
                task_title = (
                    f"Tarea pendiente por definir ({module.name} #{empty_task_index})"
                )
            tasks.append(
                Task(
                    key=_task_key(module.name, identity_detail, section),
                    title=task_title,
                    detail=detail,
                    task_type="Checklist de módulo",
                    original_status="Hecho" if completed else "Pendiente",
                    completed=completed,
                    section=section,
                    section_url=section_url,
                    detail_url=detail_url,
                    tutorial_label=_text(data_sheet.cell(row, 5).value),
                    tutorial_url=tutorial_url,
                    module_key=module.key,
                    week_key=module.week_key,
                    project_key=PROJECT_KEY,
                    source_sheet=module.source_sheet,
                    source_row=row,
                    order=order,
                )
            )
            order += 1
    return tasks


def extract_dataset(workbook_path: str | Path) -> Dataset:
    """Carga el XLSX y devuelve un modelo normalizado listo para CSV o Notion."""
    path = Path(workbook_path)
    if not path.is_file():
        raise FileNotFoundError(f"No existe el workbook: {path}")

    formula_workbook = openpyxl.load_workbook(path, data_only=False)
    data_workbook = openpyxl.load_workbook(path, data_only=True)
    data_plan = data_workbook[PLAN_SHEET]
    formula_plan = formula_workbook[PLAN_SHEET]

    project = _extract_project(data_plan, data_workbook[BRIEF_SHEET], formula_plan)
    weeks = _extract_weeks(data_plan)
    modules = _extract_modules(data_workbook, data_plan, formula_plan)
    plan_tasks = _extract_plan_tasks(data_plan, formula_plan)
    module_tasks = _extract_module_tasks(
        formula_workbook,
        data_workbook,
        modules,
        starting_order=len(plan_tasks) + 1,
    )

    issues = [
        "Chats figura en el plan, pero no tiene una hoja/checklist de origen.",
        "Eventos contiene tres checkboxes sin descripción; se migran como tareas pendientes por definir.",
        "Accesos Rapidos es una hoja duplicada antigua; se omitió en favor de Accesos Directos.",
        "Los tutoriales del bloque de módulos en Plan_Implementacion parecen desplazados; se preservan como valores originales.",
    ]
    if not project.objective or not project.success_criteria:
        issues.append("Objetivo y criterio de éxito están vacíos en la hoja Brief.")

    return Dataset(
        project=project,
        weeks=weeks,
        modules=modules,
        tasks=plan_tasks + module_tasks,
        issues=issues,
    )
