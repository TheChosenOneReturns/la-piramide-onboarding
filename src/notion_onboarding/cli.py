"""Interfaz de línea de comandos para exportar, planificar e importar."""

from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path
from uuid import UUID

from .exporter import export_dataset
from .extractor import extract_dataset
from .models import Dataset
from .notion import API_VERSION, NotionClient, NotionImporter

DEFAULT_WORKBOOK = "La Piramide Onboarding _ Implementation Template + Checklist.xlsx"
PAGE_ID_PATTERN = re.compile(r"(?<![0-9a-fA-F])([0-9a-fA-F]{32})(?![0-9a-fA-F])")


def _load_dotenv(path: Path = Path(".env")) -> None:
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        name = name.strip()
        value = value.strip().strip('"').strip("'")
        if name and name not in os.environ:
            os.environ[name] = value


def _normalize_page_id(value: str) -> str:
    raw = value.strip()
    try:
        return str(UUID(raw))
    except ValueError:
        matches = PAGE_ID_PATTERN.findall(raw.replace("-", ""))
        if not matches:
            raise ValueError(
                "NOTION_PARENT_PAGE_ID debe ser un UUID o una URL de página de Notion"
            )
        return str(UUID(hex=matches[-1]))


def _add_workbook_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--workbook",
        default=DEFAULT_WORKBOOK,
        help=f"Workbook de origen (por defecto: {DEFAULT_WORKBOOK})",
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="piramide-notion",
        description="Migra la plantilla XLSX de La Pirámide a bases relacionadas de Notion.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    export = subparsers.add_parser(
        "export", help="Genera CSV UTF-8 y el reporte de migración"
    )
    _add_workbook_argument(export)
    export.add_argument(
        "--output-dir", default="notion-export", help="Directorio de salida"
    )

    plan = subparsers.add_parser(
        "plan", help="Valida el workbook y muestra el plan sin llamar a Notion"
    )
    _add_workbook_argument(plan)

    import_command = subparsers.add_parser(
        "import", help="Crea o actualiza el dashboard y sus bases en Notion"
    )
    _add_workbook_argument(import_command)
    import_command.add_argument(
        "--parent-page-id",
        help="ID o URL de página padre; también admite NOTION_PARENT_PAGE_ID",
    )
    import_command.add_argument(
        "--state-file",
        default=".notion-import-state.json",
        help="Estado local para reanudar sin duplicar bases",
    )
    import_command.add_argument(
        "--overwrite-content",
        action="store_true",
        help=(
            "Reemplaza el cuerpo de páginas existentes sin borrar páginas o bases "
            "hijas; conserva el cuerpo por defecto"
        ),
    )
    import_command.add_argument(
        "--sync-source-status",
        action="store_true",
        help=(
            "Vuelve a aplicar los checks del XLSX sobre tareas existentes; por "
            "defecto preserva el progreso realizado en Notion"
        ),
    )
    import_command.add_argument(
        "--yes",
        action="store_true",
        help="Confirma la creación/actualización de contenido remoto",
    )
    return parser


def _print_plan(dataset: Dataset) -> None:
    project = dataset.project
    print(f"Proyecto: {project.name}")
    print(f"API de Notion: {API_VERSION}")
    print(f"Semanas: {len(dataset.weeks)}")
    print(f"Módulos: {len(dataset.modules)}")
    print(
        f"Tareas: {len(dataset.tasks)} "
        f"({dataset.completed_tasks} completadas, "
        f"{len(dataset.tasks) - dataset.completed_tasks} pendientes/en proceso)"
    )
    print("Bases: Proyectos, Semanas e hitos, Módulos, Tareas")
    print("Observaciones:")
    for issue in dataset.issues:
        print(f"  - {issue}")


def _brand_image_path(workbook: str | Path) -> Path | None:
    resources = Path(workbook).with_suffix("") / "resources"
    preferred = resources / "image_374330095_0.jpg"
    if preferred.is_file():
        return preferred
    return next(
        (path for path in sorted(resources.glob("image_*")) if path.is_file()),
        None,
    )


def _run_import(args: argparse.Namespace, dataset: Dataset) -> int:
    if not args.yes:
        _print_plan(dataset)
        print(
            "\nNo se realizaron cambios. Repite el comando con --yes para confirmar.",
            file=sys.stderr,
        )
        return 2

    token = os.getenv("NOTION_TOKEN", "").strip()
    parent_value = (
        args.parent_page_id or os.getenv("NOTION_PARENT_PAGE_ID", "")
    ).strip()
    if not token:
        print("Falta NOTION_TOKEN en el entorno o archivo .env.", file=sys.stderr)
        return 2
    if not parent_value:
        print(
            "Falta --parent-page-id o NOTION_PARENT_PAGE_ID en el entorno.",
            file=sys.stderr,
        )
        return 2

    try:
        parent_page_id = _normalize_page_id(parent_value)
    except ValueError as error:
        print(str(error), file=sys.stderr)
        return 2

    importer = NotionImporter(
        NotionClient(token),
        parent_page_id,
        args.state_file,
        overwrite_content=args.overwrite_content,
        sync_source_status=args.sync_source_status,
        progress=lambda message: print(message, flush=True),
        brand_image_path=_brand_image_path(args.workbook),
    )
    stats = importer.run(dataset)
    print("Importación completada.")
    for collection in ("projects", "weeks", "modules", "tasks"):
        print(
            f"  {collection}: {stats.created.get(collection, 0)} creados, "
            f"{stats.updated.get(collection, 0)} actualizados"
        )
    page_hex = stats.dashboard_page_id.replace("-", "")
    print(f"Dashboard: https://app.notion.com/p/{page_hex}")
    return 0


def main(argv: list[str] | None = None) -> int:
    _load_dotenv()
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        dataset = extract_dataset(args.workbook)
        if args.command == "plan":
            _print_plan(dataset)
            return 0
        if args.command == "export":
            paths = export_dataset(dataset, args.output_dir)
            print("Exportación completada:")
            for name, path in paths.items():
                print(f"  {name}: {path}")
            return 0
        if args.command == "import":
            return _run_import(args, dataset)
    except (OSError, TypeError, ValueError, RuntimeError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1

    parser.error(f"Comando no soportado: {args.command}")
    return 2
