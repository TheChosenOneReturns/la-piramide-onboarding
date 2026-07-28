"""Exportación de datos normalizados a CSV y reporte JSON."""

from __future__ import annotations

import csv
import json
from collections.abc import Iterable
from datetime import date
from pathlib import Path
from typing import Any

from .models import Dataset


def _iso(value: date | None) -> str:
    return value.isoformat() if value else ""


def _bool(value: bool) -> str:
    return "Sí" if value else "No"


def _write_csv(path: Path, headers: list[str], rows: Iterable[dict[str, Any]]) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=headers,
            extrasaction="ignore",
            lineterminator="\n",
        )
        writer.writeheader()
        writer.writerows(rows)


def export_dataset(dataset: Dataset, output_dir: str | Path) -> dict[str, Path]:
    """Genera cuatro CSV importables y un reporte de migración."""
    destination = Path(output_dir)
    destination.mkdir(parents=True, exist_ok=True)

    project_path = destination / "proyectos.csv"
    week_path = destination / "semanas.csv"
    module_path = destination / "modulos.csv"
    task_path = destination / "tareas.csv"
    report_path = destination / "reporte-migracion.json"

    project = dataset.project
    _write_csv(
        project_path,
        [
            "Clave",
            "Proyecto",
            "Cliente",
            "Fecha de inicio",
            "Fecha de lanzamiento",
            "Última actualización",
            "Objetivo",
            "Criterio de éxito",
            "App",
            "Web",
            "Administrador",
        ],
        [
            {
                "Clave": project.key,
                "Proyecto": project.name,
                "Cliente": project.client,
                "Fecha de inicio": _iso(project.start_date),
                "Fecha de lanzamiento": _iso(project.launch_date),
                "Última actualización": _iso(project.last_updated),
                "Objetivo": project.objective,
                "Criterio de éxito": project.success_criteria,
                "App": project.app_url,
                "Web": project.web_url,
                "Administrador": project.admin_url,
            }
        ],
    )

    _write_csv(
        week_path,
        ["Clave", "Semana", "Inicio", "Fin", "Proyecto clave", "Orden"],
        (
            {
                "Clave": week.key,
                "Semana": week.name,
                "Inicio": _iso(week.start_date),
                "Fin": _iso(week.end_date),
                "Proyecto clave": week.project_key,
                "Orden": week.order,
            }
            for week in dataset.weeks
        ),
    )

    _write_csv(
        module_path,
        [
            "Clave",
            "Módulo",
            "Área",
            "Plan",
            "Estado original",
            "Avance original",
            "Semana clave",
            "Se implementará",
            "Visible en origen",
            "Tutorial original",
            "Tutorial URL original",
            "Hoja origen",
            "Proyecto clave",
            "Orden",
        ],
        (
            {
                "Clave": module.key,
                "Módulo": module.name,
                "Área": module.area,
                "Plan": module.plan,
                "Estado original": module.original_status,
                "Avance original": (
                    f"{module.original_progress:.6f}"
                    if module.original_progress is not None
                    else ""
                ),
                "Semana clave": module.week_key or "",
                "Se implementará": _bool(module.will_implement),
                "Visible en origen": _bool(module.visible),
                "Tutorial original": module.tutorial_label,
                "Tutorial URL original": module.tutorial_url,
                "Hoja origen": module.source_sheet,
                "Proyecto clave": module.project_key,
                "Orden": module.order,
            }
            for module in dataset.modules
        ),
    )

    _write_csv(
        task_path,
        [
            "Clave",
            "Tarea",
            "Detalle",
            "Detalle URL",
            "Tipo",
            "Estado original",
            "Completada",
            "Sección",
            "Sección URL",
            "Tutorial",
            "Tutorial URL",
            "Módulo clave",
            "Semana clave",
            "Proyecto clave",
            "Hoja origen",
            "Fila origen",
            "Orden",
        ],
        (
            {
                "Clave": task.key,
                "Tarea": task.title,
                "Detalle": task.detail,
                "Detalle URL": task.detail_url,
                "Tipo": task.task_type,
                "Estado original": task.original_status,
                "Completada": _bool(task.completed),
                "Sección": task.section,
                "Sección URL": task.section_url,
                "Tutorial": task.tutorial_label,
                "Tutorial URL": task.tutorial_url,
                "Módulo clave": task.module_key or "",
                "Semana clave": task.week_key or "",
                "Proyecto clave": task.project_key,
                "Hoja origen": task.source_sheet,
                "Fila origen": task.source_row,
                "Orden": task.order,
            }
            for task in dataset.tasks
        ),
    )

    report = {
        "project": project.name,
        "counts": {
            "projects": 1,
            "weeks": len(dataset.weeks),
            "modules": len(dataset.modules),
            "tasks": len(dataset.tasks),
            "completed_tasks": dataset.completed_tasks,
        },
        "issues": dataset.issues,
    }
    report_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    return {
        "projects": project_path,
        "weeks": week_path,
        "modules": module_path,
        "tasks": task_path,
        "report": report_path,
    }
