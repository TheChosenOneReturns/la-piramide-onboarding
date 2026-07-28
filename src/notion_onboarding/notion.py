"""Cliente REST e importador idempotente para Notion."""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, ClassVar, TypeVar
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .models import Dataset, Module, Project, Task, Week

API_BASE_URL = "https://api.notion.com/v1"
API_VERSION = "2026-03-11"
MAX_RICH_TEXT_LENGTH = 2_000
T = TypeVar("T")


class NotionAPIError(RuntimeError):
    """Error contextualizado devuelto por la API de Notion."""

    def __init__(self, status: int, message: str, code: str = "") -> None:
        self.status = status
        self.code = code
        super().__init__(f"Notion API {status} {code}: {message}".strip())


class NotionClient:
    """Cliente mínimo con reintentos, rate limiting y API version fijada."""

    def __init__(
        self,
        token: str,
        *,
        api_version: str = API_VERSION,
        min_interval: float = 0.34,
        max_retries: int = 5,
    ) -> None:
        if not token.strip():
            raise ValueError("NOTION_TOKEN está vacío")
        self._token = token.strip()
        self.api_version = api_version
        self.min_interval = min_interval
        self.max_retries = max_retries
        self._last_request = 0.0

    def _throttle(self) -> None:
        elapsed = time.monotonic() - self._last_request
        if elapsed < self.min_interval:
            time.sleep(self.min_interval - elapsed)

    def request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        request = Request(
            f"{API_BASE_URL}{path}",
            data=body,
            method=method,
            headers={
                "Authorization": f"Bearer {self._token}",
                "Notion-Version": self.api_version,
                "Content-Type": "application/json",
                "User-Agent": "la-piramide-notion-importer/0.1.0",
            },
        )

        for attempt in range(self.max_retries + 1):
            self._throttle()
            try:
                with urlopen(request, timeout=60) as response:
                    self._last_request = time.monotonic()
                    raw = response.read()
                    return json.loads(raw) if raw else {}
            except HTTPError as error:
                self._last_request = time.monotonic()
                raw = error.read().decode("utf-8", errors="replace")
                try:
                    details = json.loads(raw)
                except json.JSONDecodeError:
                    details = {"message": raw or error.reason}
                safe_to_retry = method in {"GET", "PATCH"} or path.endswith("/query")
                retryable = error.code == 429 or (
                    safe_to_retry and 500 <= error.code < 600
                )
                if retryable and attempt < self.max_retries:
                    retry_after = error.headers.get("Retry-After")
                    delay = float(retry_after) if retry_after else min(2**attempt, 10)
                    time.sleep(max(delay, self.min_interval))
                    continue
                raise NotionAPIError(
                    error.code,
                    str(details.get("message", error.reason)),
                    str(details.get("code", "")),
                ) from error
            except URLError as error:
                safe_to_retry = method in {"GET", "PATCH"} or path.endswith("/query")
                if safe_to_retry and attempt < self.max_retries:
                    time.sleep(min(2**attempt, 10))
                    continue
                if not safe_to_retry:
                    raise RuntimeError(
                        "La conexión falló durante una creación y su resultado es "
                        "ambiguo. No se reintentó para evitar duplicados; revisa "
                        "Notion antes de continuar."
                    ) from error
                raise RuntimeError(
                    f"No se pudo conectar con Notion: {error.reason}"
                ) from error
        raise RuntimeError("Se agotaron los reintentos contra Notion")

    def query_all(self, data_source_id: str) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        cursor: str | None = None
        while True:
            payload: dict[str, Any] = {"page_size": 100}
            if cursor:
                payload["start_cursor"] = cursor
            response = self.request(
                "POST", f"/data_sources/{data_source_id}/query", payload
            )
            results.extend(response.get("results", []))
            if not response.get("has_more"):
                return results
            cursor = response.get("next_cursor")

    def block_children_all(self, block_id: str) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        cursor = ""
        while True:
            query = "?page_size=100"
            if cursor:
                query += f"&start_cursor={cursor}"
            response = self.request("GET", f"/blocks/{block_id}/children{query}")
            results.extend(response.get("results", []))
            if not response.get("has_more"):
                return results
            cursor = str(response.get("next_cursor", ""))


@dataclass(slots=True)
class ImportStats:
    created: dict[str, int] = field(default_factory=dict)
    updated: dict[str, int] = field(default_factory=dict)
    dashboard_page_id: str = ""
    database_ids: dict[str, str] = field(default_factory=dict)


class StateStore:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.data: dict[str, Any] = {}
        if self.path.exists():
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(loaded, dict):
                raise ValueError("El state-file debe contener un objeto JSON.")
            self.data = loaded

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(f"{self.path.suffix}.tmp")
        temporary.write_text(
            json.dumps(self.data, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        temporary.replace(self.path)


def _rich_text(value: str) -> list[dict[str, Any]]:
    if not value:
        return []
    return [
        {
            "type": "text",
            "text": {"content": value[index : index + MAX_RICH_TEXT_LENGTH]},
        }
        for index in range(
            0, min(len(value), MAX_RICH_TEXT_LENGTH * 100), MAX_RICH_TEXT_LENGTH
        )
    ]


def _title(value: str) -> dict[str, Any]:
    return {"title": _rich_text(value[:MAX_RICH_TEXT_LENGTH])}


def _text_property(value: str) -> dict[str, Any]:
    return {"rich_text": _rich_text(value)}


def _date_property(start: date | None, end: date | None = None) -> dict[str, Any]:
    if not start:
        return {"date": None}
    value: dict[str, str] = {"start": start.isoformat()}
    if end:
        value["end"] = end.isoformat()
    return {"date": value}


def _url_property(value: str) -> dict[str, Any]:
    return {"url": value if value.startswith(("https://", "http://")) else None}


def _select_property(value: str) -> dict[str, Any]:
    return {"select": {"name": value} if value else None}


def _relation_property(page_id: str | None) -> dict[str, Any]:
    return {"relation": [{"id": page_id}]} if page_id else {"relation": []}


def _plain_property(page: dict[str, Any], name: str) -> str:
    value = page.get("properties", {}).get(name, {})
    items = value.get("rich_text", []) or value.get("title", [])
    return "".join(item.get("plain_text", "") for item in items)


def _options(values: Iterable[str]) -> list[dict[str, str]]:
    colors = ["blue", "green", "orange", "purple", "pink", "yellow", "red", "gray"]
    unique = sorted({value for value in values if value})
    return [
        {"name": value[:100], "color": colors[index % len(colors)]}
        for index, value in enumerate(unique)
    ]


def _database_schema(title_name: str, properties: dict[str, Any]) -> dict[str, Any]:
    return {title_name: {"title": {}}, **properties}


def _notion_url(record_id: str) -> str:
    return f"https://app.notion.com/p/{record_id.replace('-', '')}"


def _rich_text_link(label: str, url: str, *, bold: bool = False) -> dict[str, Any]:
    return {
        "type": "text",
        "text": {"content": label, "link": {"url": url}},
        "annotations": {"bold": bold},
    }


def _text_block(
    block_type: str,
    text: str,
    *,
    color: str = "default",
) -> dict[str, Any]:
    return {
        "object": "block",
        "type": block_type,
        block_type: {"rich_text": _rich_text(text), "color": color},
    }


def _callout(
    emoji: str,
    title: str,
    detail: str,
    *,
    color: str = "blue_background",
    url: str = "",
) -> dict[str, Any]:
    rich_text = [
        {
            "type": "text",
            "text": {"content": f"{title}\n"},
            "annotations": {"bold": True},
        }
    ]
    if url:
        rich_text.append(_rich_text_link(detail, url))
    else:
        rich_text.extend(_rich_text(detail))
    return {
        "object": "block",
        "type": "callout",
        "callout": {
            "rich_text": rich_text,
            "icon": {"type": "emoji", "emoji": emoji},
            "color": color,
        },
    }


def _columns(*children: dict[str, Any]) -> dict[str, Any]:
    return {
        "object": "block",
        "type": "column_list",
        "column_list": {
            "children": [
                {
                    "object": "block",
                    "type": "column",
                    "column": {"children": [child]},
                }
                for child in children
            ]
        },
    }


def _date_label(value: date | None) -> str:
    if not value:
        return "Por definir"
    months = (
        "ene",
        "feb",
        "mar",
        "abr",
        "may",
        "jun",
        "jul",
        "ago",
        "sep",
        "oct",
        "nov",
        "dic",
    )
    return f"{value.day} {months[value.month - 1]} {value.year}"


class NotionImporter:
    """Crea el dashboard y hace upsert por la propiedad estable ``Clave``."""

    DATABASE_TITLES: ClassVar[dict[str, tuple[str, str]]] = {
        "projects": ("Proyectos", "🏢"),
        "weeks": ("Semanas e hitos", "🗓️"),
        "modules": ("Módulos", "🧩"),
        "tasks": ("Tareas", "✅"),
    }

    def __init__(
        self,
        client: NotionClient,
        parent_page_id: str,
        state_path: str | Path,
        *,
        overwrite_content: bool = False,
        sync_source_status: bool = False,
        progress: Callable[[str], None] | None = None,
    ) -> None:
        self.client = client
        self.parent_page_id = parent_page_id
        self.state = StateStore(state_path)
        self.overwrite_content = overwrite_content
        self.sync_source_status = sync_source_status
        self.progress = progress or (lambda _message: None)

    def run(self, dataset: Dataset) -> ImportStats:
        self.progress("Preparando dashboard y esquema...")
        dashboard_id = self._ensure_dashboard(dataset)
        databases = self._ensure_databases(dashboard_id, dataset)
        self._ensure_relations_and_rollups(databases)

        stats = ImportStats(
            dashboard_page_id=dashboard_id,
            database_ids={
                name: value["database_id"] for name, value in databases.items()
            },
        )

        self.progress("Importando proyecto (1 registro)...")
        project_pages = self._upsert(
            "projects",
            databases["projects"]["data_source_id"],
            [dataset.project],
            lambda item: item.key,
            self._project_properties,
            self._project_markdown,
            stats,
        )
        project_id = project_pages[dataset.project.key]

        self.progress(f"Importando semanas ({len(dataset.weeks)} registros)...")
        week_pages = self._upsert(
            "weeks",
            databases["weeks"]["data_source_id"],
            dataset.weeks,
            lambda item: item.key,
            lambda item: self._week_properties(item, project_id),
            self._week_markdown,
            stats,
        )
        self.progress(f"Importando módulos ({len(dataset.modules)} registros)...")
        module_pages = self._upsert(
            "modules",
            databases["modules"]["data_source_id"],
            dataset.modules,
            lambda item: item.key,
            lambda item: self._module_properties(
                item, project_id, week_pages.get(item.week_key or "")
            ),
            self._module_markdown,
            stats,
        )
        self.progress(f"Importando tareas ({len(dataset.tasks)} registros)...")
        self._upsert(
            "tasks",
            databases["tasks"]["data_source_id"],
            dataset.tasks,
            lambda item: item.key,
            lambda item: self._task_properties(
                item,
                project_id,
                week_pages.get(item.week_key or ""),
                module_pages.get(item.module_key or ""),
            ),
            self._task_markdown,
            stats,
            preserve_on_update=(
                {"Completada"} if not self.sync_source_status else set()
            ),
        )
        self.progress("Diseñando dashboard visual...")
        self._ensure_visual_dashboard(dataset, databases)
        return stats

    def _ensure_dashboard(self, dataset: Dataset) -> str:
        page_id = str(self.state.data.get("dashboard_page_id", ""))
        state_parent = str(self.state.data.get("parent_page_id", ""))
        state_project = str(self.state.data.get("project_key", ""))
        state_api_version = str(self.state.data.get("api_version", ""))
        if page_id:
            required = {
                "api_version",
                "project_key",
                "parent_page_id",
                "dashboard_page_id",
                "databases",
            }
            missing = sorted(required - self.state.data.keys())
            if missing:
                raise ValueError(
                    "El state-file está incompleto y no es seguro reutilizarlo; "
                    f"faltan: {', '.join(missing)}."
                )
            if state_parent != self.parent_page_id:
                raise ValueError(
                    "El state-file pertenece a otra página padre de Notion; "
                    "usa un archivo de estado distinto."
                )
            if state_project != dataset.project.key:
                raise ValueError(
                    "El state-file pertenece a otro proyecto; usa un archivo de "
                    "estado distinto."
                )
            if state_api_version != self.client.api_version:
                raise ValueError(
                    "El state-file usa otra versión de la API de Notion; revisa "
                    "la migración antes de continuar."
                )
            return page_id
        title = f"Implementación — {dataset.project.name}"
        response = self.client.request(
            "POST",
            "/pages",
            {
                "parent": {"type": "page_id", "page_id": self.parent_page_id},
                "properties": {"title": _rich_text(title)},
                "icon": {"type": "emoji", "emoji": "🚀"},
                "markdown": self._dashboard_markdown(dataset),
            },
        )
        page_id = response["id"]
        self.state.data.update(
            {
                "api_version": self.client.api_version,
                "project_key": dataset.project.key,
                "parent_page_id": self.parent_page_id,
                "dashboard_page_id": page_id,
                "databases": {},
            }
        )
        self.state.save()
        return page_id

    def _ensure_databases(
        self, dashboard_id: str, dataset: Dataset
    ) -> dict[str, dict[str, str]]:
        schemas = self._schemas(dataset)
        databases = self.state.data.setdefault("databases", {})
        if not isinstance(databases, dict):
            raise TypeError("La sección databases del state-file debe ser un objeto.")
        for name in ("projects", "weeks", "modules", "tasks"):
            if name in databases:
                value = databases[name]
                if not isinstance(value, dict) or not all(
                    isinstance(value.get(field), str) and value[field]
                    for field in ("database_id", "data_source_id")
                ):
                    raise ValueError(
                        f"El state-file contiene una entrada inválida para {name}."
                    )
                continue
            title, emoji = self.DATABASE_TITLES[name]
            response = self.client.request(
                "POST",
                "/databases",
                {
                    "parent": {"type": "page_id", "page_id": dashboard_id},
                    "title": _rich_text(title),
                    "is_inline": True,
                    "icon": {"type": "emoji", "emoji": emoji},
                    "initial_data_source": {"properties": schemas[name]},
                },
            )
            data_sources = response.get("data_sources", [])
            if not data_sources:
                response = self.client.request("GET", f"/databases/{response['id']}")
                data_sources = response.get("data_sources", [])
            if not data_sources:
                raise RuntimeError(f"Notion no devolvió el data source de {title}")
            databases[name] = {
                "database_id": response["id"],
                "data_source_id": data_sources[0]["id"],
            }
            self.state.save()
        return databases

    def _ensure_visual_dashboard(
        self,
        dataset: Dataset,
        databases: dict[str, dict[str, str]],
    ) -> None:
        dashboard_id = str(self.state.data["dashboard_page_id"])
        visual = self.state.data.setdefault("visual", {})
        if not isinstance(visual, dict):
            raise TypeError("La sección visual del state-file debe ser un objeto.")

        data_page_id = self._ensure_data_page(dashboard_id, visual)
        self._move_source_databases(data_page_id, databases)
        panel = self._ensure_panel_view(dashboard_id, databases, visual)
        self._ensure_panel_widgets(panel, databases, visual)
        self._refresh_dashboard_content(dataset, dashboard_id, data_page_id, panel)
        self.state.save()

    def _ensure_data_page(
        self,
        dashboard_id: str,
        visual: dict[str, Any],
    ) -> str:
        page_id = str(visual.get("data_page_id", ""))
        if page_id:
            self.client.request("GET", f"/pages/{page_id}")
            return page_id

        response = self.client.request(
            "POST",
            "/pages",
            {
                "parent": {"type": "page_id", "page_id": dashboard_id},
                "properties": {"title": _rich_text("Datos y configuración")},
                "icon": {"type": "emoji", "emoji": "⚙️"},
                "markdown": (
                    "# Datos y configuración\n\n"
                    "> Esta sección contiene la capa de datos del dashboard. "
                    "Normalmente no hace falta editarla directamente.\n"
                ),
            },
        )
        page_id = response["id"]
        visual["data_page_id"] = page_id
        self.state.save()
        return page_id

    def _move_source_databases(
        self,
        data_page_id: str,
        databases: dict[str, dict[str, str]],
    ) -> None:
        for name, value in databases.items():
            title, emoji = self.DATABASE_TITLES[name]
            self.client.request(
                "PATCH",
                f"/databases/{value['database_id']}",
                {
                    "parent": {"type": "page_id", "page_id": data_page_id},
                    "title": _rich_text(title),
                    "is_inline": False,
                    "icon": {"type": "emoji", "emoji": emoji},
                },
            )

    def _ensure_panel_view(
        self,
        dashboard_id: str,
        databases: dict[str, dict[str, str]],
        visual: dict[str, Any],
    ) -> dict[str, str]:
        database_id = str(visual.get("panel_database_id", ""))
        view_id = str(visual.get("panel_view_id", ""))
        if database_id and view_id:
            view = self.client.request("GET", f"/views/{view_id}")
            return {
                "database_id": database_id,
                "view_id": view_id,
                "url": str(view.get("url", "")),
            }

        for block in self.client.block_children_all(dashboard_id):
            if block.get("type") != "child_database":
                continue
            child = block.get("child_database", {})
            if child.get("title") != "Panel de implementación":
                continue
            database_id = str(block["id"])
            views = self.client.request(
                "GET", f"/views?database_id={database_id}&page_size=100"
            ).get("results", [])
            for reference in views:
                candidate = self.client.request("GET", f"/views/{reference['id']}")
                if candidate.get("type") == "dashboard":
                    view_id = str(candidate["id"])
                    visual.update(
                        {
                            "panel_database_id": database_id,
                            "panel_view_id": view_id,
                        }
                    )
                    self.state.save()
                    return {
                        "database_id": database_id,
                        "view_id": view_id,
                        "url": str(candidate.get("url", "")),
                    }

        created = self.client.request(
            "POST",
            "/views",
            {
                "data_source_id": databases["tasks"]["data_source_id"],
                "name": "Panel de implementación",
                "type": "dashboard",
                "create_database": {
                    "parent": {"type": "page_id", "page_id": dashboard_id}
                },
            },
        )
        database_id = str(created["parent"]["database_id"])
        view_id = str(created["id"])
        visual.update({"panel_database_id": database_id, "panel_view_id": view_id})
        self.state.save()
        return {
            "database_id": database_id,
            "view_id": view_id,
            "url": str(created.get("url", "")),
        }

    def _ensure_panel_widgets(
        self,
        panel: dict[str, str],
        databases: dict[str, dict[str, str]],
        visual: dict[str, Any],
    ) -> None:
        dashboard_view_id = panel["view_id"]
        existing: dict[str, list[dict[str, Any]]] = {}
        dashboard = self.client.request("GET", f"/views/{dashboard_view_id}")
        rows = dashboard.get("configuration", {}).get("rows", [])
        widget_view_ids = [
            str(widget["view_id"])
            for row in rows
            for widget in row.get("widgets", [])
            if isinstance(widget.get("view_id"), str)
        ]
        for widget_view_id in widget_view_ids:
            candidate = self.client.request("GET", f"/views/{widget_view_id}")
            if candidate.get("dashboard_view_id") != dashboard_view_id:
                continue
            existing.setdefault(str(candidate.get("name", "")), []).append(candidate)

        task_schema = self.client.request(
            "GET", f"/data_sources/{databases['tasks']['data_source_id']}"
        )["properties"]
        week_schema = self.client.request(
            "GET", f"/data_sources/{databases['weeks']['data_source_id']}"
        )["properties"]
        module_schema = self.client.request(
            "GET", f"/data_sources/{databases['modules']['data_source_id']}"
        )["properties"]

        specs: list[tuple[str, dict[str, Any]]] = [
            (
                "Avance general",
                {
                    "data_source_id": databases["tasks"]["data_source_id"],
                    "name": "Avance general",
                    "type": "chart",
                    "view_id": dashboard_view_id,
                    "configuration": {
                        "type": "chart",
                        "chart_type": "number",
                        "value": {
                            "aggregator": "percent_checked",
                            "property_id": task_schema["Completada"]["id"],
                        },
                        "color_theme": "blue",
                        "height": "small",
                        "hide_title": False,
                    },
                    "placement": {"type": "new_row", "row_index": 0},
                },
            ),
            (
                "Completadas",
                {
                    "data_source_id": databases["tasks"]["data_source_id"],
                    "name": "Completadas",
                    "type": "chart",
                    "view_id": dashboard_view_id,
                    "configuration": {
                        "type": "chart",
                        "chart_type": "number",
                        "value": {
                            "aggregator": "checked",
                            "property_id": task_schema["Completada"]["id"],
                        },
                        "color_theme": "green",
                        "height": "small",
                        "hide_title": False,
                    },
                    "placement": {"type": "existing_row", "row_index": 0},
                },
            ),
            (
                "Pendientes",
                {
                    "data_source_id": databases["tasks"]["data_source_id"],
                    "name": "Pendientes",
                    "type": "chart",
                    "view_id": dashboard_view_id,
                    "configuration": {
                        "type": "chart",
                        "chart_type": "number",
                        "value": {
                            "aggregator": "unchecked",
                            "property_id": task_schema["Completada"]["id"],
                        },
                        "color_theme": "orange",
                        "height": "small",
                        "hide_title": False,
                    },
                    "placement": {"type": "existing_row", "row_index": 0},
                },
            ),
            (
                "Plan de trabajo",
                {
                    "data_source_id": databases["weeks"]["data_source_id"],
                    "name": "Plan de trabajo",
                    "type": "timeline",
                    "view_id": dashboard_view_id,
                    "sorts": [{"property": "Orden", "direction": "ascending"}],
                    "configuration": {
                        "type": "timeline",
                        "date_property_id": week_schema["Fechas"]["id"],
                        "properties": [
                            {
                                "property_id": week_schema["Avance"]["id"],
                                "visible": True,
                            }
                        ],
                        "show_table": False,
                        "preference": {"zoom_level": "week"},
                        "color_by": True,
                    },
                    "placement": {"type": "new_row", "row_index": 1},
                },
            ),
            (
                "Módulos por estado",
                {
                    "data_source_id": databases["modules"]["data_source_id"],
                    "name": "Módulos por estado",
                    "type": "board",
                    "view_id": dashboard_view_id,
                    "sorts": [{"property": "Orden", "direction": "ascending"}],
                    "configuration": {
                        "type": "board",
                        "group_by": {
                            "type": "formula",
                            "property_id": module_schema["Estado"]["id"],
                            "group_by": {
                                "type": "text",
                                "group_by": "exact",
                                "sort": {"type": "manual"},
                            },
                            "hide_empty_groups": True,
                        },
                        "properties": [
                            {
                                "property_id": module_schema["Área"]["id"],
                                "visible": True,
                            },
                            {
                                "property_id": module_schema["Plan"]["id"],
                                "visible": True,
                            },
                            {
                                "property_id": module_schema["Avance"]["id"],
                                "visible": True,
                            },
                        ],
                        "card_layout": "compact",
                    },
                    "placement": {"type": "new_row", "row_index": 2},
                },
            ),
            (
                "Próximas tareas",
                {
                    "data_source_id": databases["tasks"]["data_source_id"],
                    "name": "Próximas tareas",
                    "type": "table",
                    "view_id": dashboard_view_id,
                    "filter": {
                        "property": "Completada",
                        "checkbox": {"equals": False},
                    },
                    "sorts": [{"property": "Orden", "direction": "ascending"}],
                    "configuration": {
                        "type": "table",
                        "properties": [
                            {
                                "property_id": task_schema["Módulo"]["id"],
                                "visible": True,
                                "width": 160,
                            },
                            {
                                "property_id": task_schema["Semana"]["id"],
                                "visible": True,
                                "width": 120,
                            },
                            {
                                "property_id": task_schema["Completada"]["id"],
                                "visible": True,
                                "width": 90,
                            },
                            {
                                "property_id": task_schema["Tutorial"]["id"],
                                "visible": True,
                                "width": 180,
                            },
                        ],
                        "wrap_cells": True,
                        "frozen_column_index": 1,
                        "show_vertical_lines": False,
                    },
                    "placement": {"type": "new_row", "row_index": 3},
                },
            ),
        ]

        widgets = visual.setdefault("widgets", {})
        if not isinstance(widgets, dict):
            raise TypeError("La sección visual.widgets debe ser un objeto.")
        for name, payload in specs:
            candidates = existing.get(name, [])
            if candidates:
                preferred_id = str(widgets.get(name, ""))
                selected = next(
                    (
                        candidate
                        for candidate in candidates
                        if candidate.get("id") == preferred_id
                    ),
                    candidates[0],
                )
                widgets[name] = str(selected["id"])
                for duplicate in candidates:
                    if duplicate["id"] != selected["id"]:
                        self.client.request("DELETE", f"/views/{duplicate['id']}")
                self.state.save()
                continue
            created = self.client.request("POST", "/views", payload)
            widgets[name] = str(created["id"])
            self.state.save()

    def _refresh_dashboard_content(
        self,
        dataset: Dataset,
        dashboard_id: str,
        data_page_id: str,
        panel: dict[str, str],
    ) -> None:
        tasks = self.client.query_all(
            str(self.state.data["databases"]["tasks"]["data_source_id"])
        )
        completed = sum(
            bool(page.get("properties", {}).get("Completada", {}).get("checkbox"))
            for page in tasks
        )
        total = len(tasks)
        pending = total - completed
        progress = completed / total if total else 0

        blocks = self._dashboard_blocks(
            dataset,
            completed=completed,
            pending=pending,
            progress=progress,
            panel_url=panel["url"],
            data_url=_notion_url(data_page_id),
        )
        current_children = self.client.block_children_all(dashboard_id)
        current_by_id = {
            str(block["id"]): block
            for block in current_children
            if isinstance(block.get("id"), str)
        }
        existing_ids = set(current_by_id)

        managed = self.state.data.setdefault("visual", {}).get("intro_block_ids", [])
        if isinstance(managed, list):
            for block_id in managed:
                block = current_by_id.get(str(block_id))
                if block is None or block.get("type") in {
                    "child_database",
                    "child_page",
                }:
                    continue
                self.client.request("PATCH", f"/blocks/{block_id}", {"in_trash": True})

        self.client.request(
            "PATCH",
            f"/pages/{dashboard_id}",
            {
                "properties": {
                    "title": _rich_text(
                        f"Implementación Humand — {dataset.project.name}"
                    )
                },
                "icon": {"type": "emoji", "emoji": "🚀"},
                "cover": {
                    "type": "external",
                    "external": {
                        "url": "https://www.notion.so/images/page-cover/gradients_8.png"
                    },
                },
            },
        )
        response = self.client.request(
            "PATCH",
            f"/blocks/{dashboard_id}/children",
            {"children": blocks, "position": {"type": "start"}},
        )
        created_ids = [
            str(block["id"])
            for block in response.get("results", [])
            if str(block.get("id", "")) not in existing_ids
            and block.get("type") not in {"child_database", "child_page"}
        ]
        if len(created_ids) != len(blocks):
            refreshed_children = self.client.block_children_all(dashboard_id)
            created_ids = [
                str(block["id"])
                for block in refreshed_children
                if str(block.get("id", "")) not in existing_ids
                and block.get("type") not in {"child_database", "child_page"}
            ]
        if len(created_ids) != len(blocks):
            raise RuntimeError(
                "Notion no devolvió exactamente los bloques visuales recién creados; "
                "se conserva el estado anterior para evitar eliminar contenido ajeno."
            )
        self.state.data["visual"]["intro_block_ids"] = created_ids

    @staticmethod
    def _dashboard_blocks(
        dataset: Dataset,
        *,
        completed: int,
        pending: int,
        progress: float,
        panel_url: str,
        data_url: str,
    ) -> list[dict[str, Any]]:
        project = dataset.project
        progress_label = (
            f"{progress * 100:.1f}% · {completed}/{completed + pending} tareas"
        )
        return [
            _callout(
                "🚀",
                "IMPLEMENTACIÓN HUMAND",
                project.name,
                color="blue_background",
            ),
            _columns(
                _callout(
                    "🙌",
                    "Inicio de implementación",
                    _date_label(project.start_date),
                    color="gray_background",
                ),
                _callout(
                    "🎯",
                    "Lanzamiento",
                    _date_label(project.launch_date),
                    color="purple_background",
                ),
                _callout(
                    "📈",
                    "Avance general",
                    progress_label,
                    color="green_background",
                ),
            ),
            _columns(
                _callout(
                    "✅",
                    "Completadas",
                    str(completed),
                    color="green_background",
                ),
                _callout(
                    "⏳",
                    "Pendientes",
                    str(pending),
                    color="orange_background",
                ),
                _callout(
                    "🗓️",
                    "Plan de trabajo",
                    f"{len(dataset.weeks)} semanas",
                    color="blue_background",
                ),
            ),
            _text_block("heading_2", "Accesos rápidos", color="blue"),
            _columns(
                _callout(
                    "📱",
                    "Aplicación móvil",
                    "Abrir Play Store",
                    color="gray_background",
                    url=project.app_url,
                ),
                _callout(
                    "💻",
                    "Comunidad web",
                    "Abrir comunidad",
                    color="gray_background",
                    url=project.web_url,
                ),
                _callout(
                    "🛠️",
                    "Panel administrador",
                    "Abrir administración",
                    color="gray_background",
                    url=project.admin_url,
                ),
            ),
            _text_block("heading_2", "Panel de implementación", color="blue"),
            _callout(
                "📊",
                "Vista ejecutiva",
                "Abrir panel en pantalla completa",
                color="blue_background",
                url=panel_url,
            ),
            _text_block("heading_2", "Navegación", color="blue"),
            _columns(
                _callout(
                    "📊",
                    "Panel visual",
                    "Timeline, módulos y próximas tareas",
                    color="purple_background",
                    url=panel_url,
                ),
                _callout(
                    "⚙️",
                    "Datos y configuración",
                    "Bases relacionadas y campos técnicos",
                    color="gray_background",
                    url=data_url,
                ),
            ),
            _text_block("heading_2", "Atención requerida", color="orange"),
            _callout(
                "💡",
                "Antes de continuar",
                (
                    "Completar objetivo y criterio de éxito; definir el checklist "
                    "de Chats; revisar las tres tareas sin descripción de Eventos."
                ),
                color="yellow_background",
            ),
            {"object": "block", "type": "divider", "divider": {}},
        ]

    def _schemas(self, dataset: Dataset) -> dict[str, dict[str, Any]]:
        return {
            "projects": _database_schema(
                "Proyecto",
                {
                    "Clave": {"rich_text": {}},
                    "Cliente": {"rich_text": {}},
                    "Fecha de inicio": {"date": {}},
                    "Fecha de lanzamiento": {"date": {}},
                    "Última actualización": {"date": {}},
                    "Objetivo": {"rich_text": {}},
                    "Criterio de éxito": {"rich_text": {}},
                    "App": {"url": {}},
                    "Web": {"url": {}},
                    "Administrador": {"url": {}},
                },
            ),
            "weeks": _database_schema(
                "Semana",
                {
                    "Clave": {"rich_text": {}},
                    "Fechas": {"date": {}},
                    "Orden": {"number": {"format": "number"}},
                },
            ),
            "modules": _database_schema(
                "Módulo",
                {
                    "Clave": {"rich_text": {}},
                    "Área": {
                        "select": {"options": _options(m.area for m in dataset.modules)}
                    },
                    "Plan": {
                        "select": {"options": _options(m.plan for m in dataset.modules)}
                    },
                    "Estado original": {
                        "select": {
                            "options": _options(
                                m.original_status for m in dataset.modules
                            )
                        }
                    },
                    "Avance original": {"number": {"format": "percent"}},
                    "Se implementará": {"checkbox": {}},
                    "Visible en origen": {"checkbox": {}},
                    "Tutorial original": {"rich_text": {}},
                    "Tutorial URL original": {"url": {}},
                    "Hoja origen": {"rich_text": {}},
                    "Orden": {"number": {"format": "number"}},
                },
            ),
            "tasks": _database_schema(
                "Tarea",
                {
                    "Clave": {"rich_text": {}},
                    "Resumen": {"rich_text": {}},
                    "Tipo": {
                        "select": {
                            "options": _options(t.task_type for t in dataset.tasks)
                        }
                    },
                    "Estado original": {
                        "select": {
                            "options": _options(
                                t.original_status for t in dataset.tasks
                            )
                        }
                    },
                    "Completada": {"checkbox": {}},
                    "Estado": {
                        "formula": {
                            "expression": 'if(prop("Completada"), "Hecho", "Pendiente")'
                        }
                    },
                    "Sección": {"rich_text": {}},
                    "Sección URL": {"url": {}},
                    "Detalle URL": {"url": {}},
                    "Tutorial": {"rich_text": {}},
                    "Tutorial URL": {"url": {}},
                    "Responsable": {"people": {}},
                    "Vencimiento": {"date": {}},
                    "Evidencia": {"files": {}},
                    "Hoja origen": {"rich_text": {}},
                    "Fila origen": {"number": {"format": "number"}},
                    "Orden": {"number": {"format": "number"}},
                },
            ),
        }

    def _ensure_relations_and_rollups(
        self, databases: dict[str, dict[str, str]]
    ) -> None:
        project = databases["projects"]["data_source_id"]
        week = databases["weeks"]["data_source_id"]
        module = databases["modules"]["data_source_id"]
        task = databases["tasks"]["data_source_id"]

        self._ensure_properties(
            week,
            {
                "Proyecto": self._dual_relation(project, "Semanas"),
            },
        )
        self._ensure_properties(
            module,
            {
                "Proyecto": self._dual_relation(project, "Módulos"),
                "Semana": self._dual_relation(week, "Módulos"),
            },
        )
        self._ensure_properties(
            task,
            {
                "Proyecto": self._dual_relation(project, "Tareas"),
                "Semana": self._dual_relation(week, "Tareas"),
                "Módulo": self._dual_relation(module, "Tareas"),
                "Dependencias": self._dual_relation(task, "Bloquea a"),
            },
        )
        self._ensure_properties(
            project,
            {
                "Avance": self._rollup("Tareas", "Completada", "percent_checked"),
            },
        )
        self._ensure_properties(
            week,
            {
                "Avance": self._rollup("Tareas", "Completada", "percent_checked"),
            },
        )
        self._ensure_properties(
            module,
            {
                "Avance": self._rollup("Tareas", "Completada", "percent_checked"),
            },
        )
        self._ensure_properties(
            module,
            {
                "Estado": {
                    "formula": {
                        "expression": (
                            'if(not prop("Se implementará"), "No se implementará aún", '
                            'if(prop("Avance") >= 1, "Hecho", '
                            'if(prop("Avance") > 0, "En proceso", "Pendiente")))'
                        )
                    }
                },
            },
        )

    @staticmethod
    def _dual_relation(data_source_id: str, reverse_name: str) -> dict[str, Any]:
        return {
            "relation": {
                "data_source_id": data_source_id,
                "dual_property": {"synced_property_name": reverse_name},
            }
        }

    @staticmethod
    def _rollup(relation: str, prop: str, function: str) -> dict[str, Any]:
        return {
            "rollup": {
                "relation_property_name": relation,
                "rollup_property_name": prop,
                "function": function,
            }
        }

    def _ensure_properties(
        self, data_source_id: str, requested: dict[str, Any]
    ) -> None:
        current = self.client.request("GET", f"/data_sources/{data_source_id}")
        existing = current.get("properties", {})
        missing = {
            name: value for name, value in requested.items() if name not in existing
        }
        if missing:
            self.client.request(
                "PATCH",
                f"/data_sources/{data_source_id}",
                {"properties": missing},
            )

    def _upsert(
        self,
        collection: str,
        data_source_id: str,
        records: Iterable[T],
        key_getter: Callable[[T], str],
        properties_getter: Callable[[T], dict[str, Any]],
        markdown_getter: Callable[[T], str],
        stats: ImportStats,
        preserve_on_update: set[str] | None = None,
    ) -> dict[str, str]:
        preserve_on_update = preserve_on_update or set()
        existing: dict[str, dict[str, Any]] = {}
        for page in self.client.query_all(data_source_id):
            key = _plain_property(page, "Clave")
            if not key:
                continue
            if key in existing:
                raise RuntimeError(
                    f"La base {collection} contiene más de una página con Clave={key}. "
                    "Resuelve el duplicado antes de continuar."
                )
            existing[key] = page
        page_ids: dict[str, str] = {}
        created = updated = 0
        for record in records:
            key = key_getter(record)
            properties = properties_getter(record)
            markdown = markdown_getter(record)
            if key in existing:
                page_id = existing[key]["id"]
                update_properties = {
                    name: value
                    for name, value in properties.items()
                    if name not in preserve_on_update
                }
                self.client.request(
                    "PATCH",
                    f"/pages/{page_id}",
                    {"properties": update_properties},
                )
                if self.overwrite_content:
                    self.client.request(
                        "PATCH",
                        f"/pages/{page_id}/markdown",
                        {
                            "type": "replace_content",
                            "replace_content": {
                                "new_str": markdown,
                                "allow_deleting_content": False,
                            },
                        },
                    )
                updated += 1
            else:
                response = self.client.request(
                    "POST",
                    "/pages",
                    {
                        "parent": {
                            "type": "data_source_id",
                            "data_source_id": data_source_id,
                        },
                        "properties": properties,
                        "markdown": markdown,
                    },
                )
                page_id = response["id"]
                created += 1
            page_ids[key] = page_id
        stats.created[collection] = created
        stats.updated[collection] = updated
        return page_ids

    @staticmethod
    def _project_properties(project: Project) -> dict[str, Any]:
        return {
            "Proyecto": _title(project.name),
            "Clave": _text_property(project.key),
            "Cliente": _text_property(project.client),
            "Fecha de inicio": _date_property(project.start_date),
            "Fecha de lanzamiento": _date_property(project.launch_date),
            "Última actualización": _date_property(project.last_updated),
            "Objetivo": _text_property(project.objective),
            "Criterio de éxito": _text_property(project.success_criteria),
            "App": _url_property(project.app_url),
            "Web": _url_property(project.web_url),
            "Administrador": _url_property(project.admin_url),
        }

    @staticmethod
    def _week_properties(week: Week, project_id: str) -> dict[str, Any]:
        return {
            "Semana": _title(week.name),
            "Clave": _text_property(week.key),
            "Fechas": _date_property(week.start_date, week.end_date),
            "Orden": {"number": week.order},
            "Proyecto": _relation_property(project_id),
        }

    @staticmethod
    def _module_properties(
        module: Module, project_id: str, week_id: str | None
    ) -> dict[str, Any]:
        return {
            "Módulo": _title(module.name),
            "Clave": _text_property(module.key),
            "Área": _select_property(module.area),
            "Plan": _select_property(module.plan),
            "Estado original": _select_property(module.original_status),
            "Avance original": {"number": module.original_progress},
            "Se implementará": {"checkbox": module.will_implement},
            "Visible en origen": {"checkbox": module.visible},
            "Tutorial original": _text_property(module.tutorial_label),
            "Tutorial URL original": _url_property(module.tutorial_url),
            "Hoja origen": _text_property(module.source_sheet),
            "Orden": {"number": module.order},
            "Proyecto": _relation_property(project_id),
            "Semana": _relation_property(week_id),
        }

    @staticmethod
    def _task_properties(
        task: Task,
        project_id: str,
        week_id: str | None,
        module_id: str | None,
    ) -> dict[str, Any]:
        return {
            "Tarea": _title(task.title),
            "Clave": _text_property(task.key),
            "Resumen": _text_property(task.detail[:MAX_RICH_TEXT_LENGTH]),
            "Tipo": _select_property(task.task_type),
            "Estado original": _select_property(task.original_status),
            "Completada": {"checkbox": task.completed},
            "Sección": _text_property(task.section),
            "Sección URL": _url_property(task.section_url),
            "Detalle URL": _url_property(task.detail_url),
            "Tutorial": _text_property(task.tutorial_label),
            "Tutorial URL": _url_property(task.tutorial_url),
            "Hoja origen": _text_property(task.source_sheet),
            "Fila origen": {"number": task.source_row},
            "Orden": {"number": task.order},
            "Proyecto": _relation_property(project_id),
            "Semana": _relation_property(week_id),
            "Módulo": _relation_property(module_id),
        }

    @staticmethod
    def _dashboard_markdown(dataset: Dataset) -> str:
        issue_lines = "\n".join(f"- {issue}" for issue in dataset.issues)
        return f"""# Implementación de Humand

Migración normalizada de la plantilla de Google Sheets para **{dataset.project.name}**.

## Resumen

- Inicio: {dataset.project.start_date or "Sin definir"}
- Lanzamiento: {dataset.project.launch_date or "Sin definir"}
- Semanas: {len(dataset.weeks)}
- Módulos: {len(dataset.modules)}
- Tareas: {len(dataset.tasks)}

## Vistas recomendadas

En la base **Tareas**, crear un tablero agrupado por `Estado`, una vista filtrada por la semana actual y otra de pendientes. En **Módulos**, mostrar `Avance` y agrupar por `Área`. En **Semanas e hitos**, crear una vista Timeline usando `Fechas`.

## Observaciones de migración

{issue_lines}
"""

    @staticmethod
    def _project_markdown(project: Project) -> str:
        return f"""# Brief de implementación

## Objetivo

{project.objective or "Pendiente de definir."}

## Criterio de éxito

{project.success_criteria or "Pendiente de definir."}

> Las credenciales no se migran ni se almacenan en esta plantilla.
"""

    @staticmethod
    def _week_markdown(week: Week) -> str:
        return f"Semana {week.order} del plan de implementación."

    @staticmethod
    def _module_markdown(module: Module) -> str:
        source = module.source_sheet or "Sin checklist de origen"
        return f"""# {module.name}

- **Área:** {module.area}
- **Plan:** {module.plan}
- **Estado original:** {module.original_status}
- **Hoja de origen:** {source}

El avance y el estado se calculan automáticamente desde las tareas relacionadas.
"""

    @staticmethod
    def _task_markdown(task: Task) -> str:
        tutorial = task.tutorial_url or task.tutorial_label or "Sin tutorial"
        section_access = task.section_url or "Sin enlace directo"
        detail_access = task.detail_url or "Sin enlace adicional"
        return f"""# {task.title}

- **Tipo:** {task.task_type}
- **Estado original:** {task.original_status}
- **Sección:** {task.section or "Sin especificar"}
- **Acceso a sección:** {section_access}
- **Enlace en detalle:** {detail_access}
- **Tutorial:** {tutorial}

## Detalle

{task.detail}

---
Origen: `{task.source_sheet}`, fila {task.source_row}.
"""
