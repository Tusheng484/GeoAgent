"""Narrow client for the QGIS MCP desktop bridge."""

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta
from hashlib import file_digest
import json
import os
from pathlib import Path
import socket
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

if TYPE_CHECKING:
    from mcp import ClientSession


QGIS_MCP_VERSION = "0.15.3"
_TOOL_ARGUMENTS = {
    "diagnose": set(),
    "get_project_info": set(),
    "get_layers": {"limit", "offset"},
    "add_vector_layer": {"path", "provider", "name"},
}
_LAYER_RESOURCE = "qgis://layers/{layer_id}/info"
_PAGE_SIZE = 50


class DesktopMcpError(RuntimeError):
    """The desktop connection, tool contract, or publication check failed."""


@dataclass(frozen=True)
class DesktopProject:
    filename: str
    title: str
    crs: str
    layer_count: int


@dataclass(frozen=True)
class DesktopField:
    name: str
    type: str
    length: int


@dataclass(frozen=True)
class DesktopLayer:
    id: str
    name: str
    type: str
    visible: bool
    crs: str
    source: str
    provider: str
    is_valid: bool
    geometry_type: int | None
    fields: tuple[DesktopField, ...]


class DesktopMcp:
    def __init__(self, session: "ClientSession") -> None:
        self._session = session

    async def verify_contract(self) -> None:
        schemas = {}
        cursor = None
        while True:
            page = await self._session.list_tools(cursor=cursor)
            schemas.update((tool.name, tool.inputSchema) for tool in page.tools)
            cursor = page.nextCursor
            if cursor is None:
                break

        for name, arguments in _TOOL_ARGUMENTS.items():
            schema = schemas.get(name, {})
            if (name not in schemas or not arguments <= schema.get("properties", {}).keys()
                    or not set(schema.get("required", ())) <= arguments):
                raise DesktopMcpError(f"QGIS MCP tool contract is incompatible: {name}")

        cursor = None
        while True:
            page = await self._session.list_resource_templates(cursor=cursor)
            if any(template.uriTemplate == _LAYER_RESOURCE for template in page.resourceTemplates):
                break
            cursor = page.nextCursor
            if cursor is None:
                raise DesktopMcpError("QGIS MCP does not expose the layer information resource")

        diagnostics = await self._call("diagnose")
        for check in diagnostics.get("checks", []):
            if check["name"] == "version_match":
                detail = check["detail"]
                if detail.get("server") == detail.get("plugin") == QGIS_MCP_VERSION:
                    return
                raise DesktopMcpError(f"Expected QGIS MCP server and plugin {QGIS_MCP_VERSION}, got {detail}")
        raise DesktopMcpError("QGIS MCP diagnostics did not report the server and plugin versions")

    async def _call(self, tool: str, **arguments: Any) -> dict[str, Any]:
        result = await self._session.call_tool(tool, arguments)
        text = "\n".join(item.text for item in result.content if item.type == "text")
        if result.isError:
            raise DesktopMcpError(f"{tool}: {text or 'QGIS MCP tool failed'}")
        if isinstance(result.structuredContent, dict):
            return result.structuredContent
        return _json_object(text, tool)

    async def inspect_project(self) -> DesktopProject:
        result = await self._call("get_project_info")
        try:
            return DesktopProject(result["filename"], result["title"], result["crs"],
                                  result["layer_count"])
        except KeyError as error:
            raise DesktopMcpError(f"Project response is missing {error}") from error

    async def list_layers(self) -> tuple[DesktopLayer, ...]:
        from pydantic import AnyUrl

        summaries = {}
        total = None
        while True:
            offset = len(summaries)
            page = await self._call("get_layers", limit=_PAGE_SIZE, offset=offset)
            if total is None:
                total = page["total_count"]
            if page["total_count"] != total or page["offset"] != offset:
                raise DesktopMcpError("QGIS layer listing changed during pagination")
            for summary in page["layers"]:
                identifier = summary["id"]
                if identifier in summaries:
                    raise DesktopMcpError("QGIS layer listing returned a duplicate layer ID")
                summaries[identifier] = summary
            if len(summaries) == total:
                break
            if len(summaries) == offset or len(summaries) > total:
                raise DesktopMcpError("QGIS layer listing did not match its reported count")

        layers = []
        for identifier, summary in summaries.items():
            uri = _LAYER_RESOURCE.format(layer_id=quote(identifier, safe=""))
            result = await self._session.read_resource(AnyUrl(uri))
            if len(result.contents) != 1 or not hasattr(result.contents[0], "text"):
                raise DesktopMcpError(f"Unexpected QGIS layer resource format: {identifier}")
            detail = _json_object(result.contents[0].text, uri)
            try:
                if detail["id"] != identifier:
                    raise DesktopMcpError(f"QGIS layer resource returned a different ID: {identifier}")
                layers.append(DesktopLayer(
                    id=identifier, name=detail["name"], type=detail["type"],
                    visible=summary["visible"], crs=detail["crs"], source=detail["source"],
                    provider=detail["provider"], is_valid=detail["is_valid"],
                    geometry_type=detail.get("geometry_type"),
                    fields=tuple(DesktopField(**field) for field in detail.get("fields", [])),
                ))
            except (KeyError, TypeError) as error:
                raise DesktopMcpError(f"Incompatible QGIS layer metadata for {identifier}: {error}") from error
        return tuple(layers)

    async def publish_layer(
        self,
        artifact_path: Path,
        display_name: str,
        *,
        artifact_root: Path,
        verified_sha256: str,
        expected_project: Path,
        confirmed: bool = False,
    ) -> str:
        """Load the verified GeoPackage into the expected open project and return its layer ID."""
        if confirmed is not True:
            raise DesktopMcpError("Publishing a layer requires explicit confirmation")
        if not display_name.strip():
            raise DesktopMcpError("An output layer name is required")
        try:
            path = artifact_path.resolve(strict=True)
            path.relative_to(artifact_root.resolve(strict=True))
            if path.suffix.lower() != ".gpkg" or not path.is_file():
                raise DesktopMcpError("The output must be a GeoPackage file")
            with path.open("rb") as stream:
                digest = file_digest(stream, "sha256").hexdigest()
        except (OSError, ValueError) as error:
            raise DesktopMcpError("The output must be readable and inside the artifact directory") from error
        if digest != verified_sha256:
            raise DesktopMcpError("The output bytes differ from the verified artifact")

        project = await self.inspect_project()
        if not project.filename or Path(project.filename).resolve() != expected_project.resolve():
            raise DesktopMcpError("The active QGIS project does not match the confirmed project")
        result = await self._call("add_vector_layer", path=str(path), provider="ogr", name=display_name)
        identifier = result.get("id")
        if not isinstance(identifier, str) or not identifier:
            raise DesktopMcpError("QGIS did not return a published layer ID; check the project before retrying")
        return identifier


def _json_object(text: str, operation: str) -> dict[str, Any]:
    try:
        value = json.loads(text)
    except ValueError as error:
        raise DesktopMcpError(f"{operation} did not return a valid JSON object") from error
    if not isinstance(value, dict):
        raise DesktopMcpError(f"{operation} did not return a JSON object")
    return value


def _connection_settings() -> tuple[str, int]:
    token = os.environ.get("QGIS_MCP_TOKEN", "").strip()
    if not token:
        raise DesktopMcpError("Set QGIS_MCP_TOKEN in both the QGIS and GeoPilot environments")
    port = os.environ.get("QGIS_MCP_PORT", "9876")
    if not port.isdecimal() or not 1 <= int(port) <= 65535:
        raise DesktopMcpError("QGIS_MCP_PORT must be a TCP port number")
    return token, int(port)


def check_desktop_socket() -> None:
    """Report an unavailable local listener before starting the MCP client."""
    _, port = _connection_settings()
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=2):
            pass
    except OSError as error:
        raise DesktopMcpError(f"Could not reach the QGIS MCP plugin at 127.0.0.1:{port}: {error}") from error


@asynccontextmanager
async def open_desktop(
    server_command: Sequence[str] = ("qgis-mcp-server",),
    *,
    timeout: float = 20,
) -> AsyncIterator[DesktopMcp]:
    """Start a stdio MCP server targeting a single token-protected local QGIS window."""
    try:
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
    except ModuleNotFoundError as error:
        raise DesktopMcpError("Install GeoPilot with the desktop extra to use QGIS MCP") from error

    token, port = _connection_settings()
    if not server_command:
        raise DesktopMcpError("A QGIS MCP server command is required")
    parameters = StdioServerParameters(
        command=server_command[0], args=list(server_command[1:]),
        env={
            "QGIS_MCP_HOST": "127.0.0.1",
            "QGIS_MCP_PORT": str(port),
            "QGIS_MCP_TOKEN": token,
            "QGIS_MCP_INSTANCES": "",
            "QGIS_MCP_TRANSPORT": "stdio",
            "QGIS_MCP_TOOL_MODE": "granular",
            "QGIS_MCP_LOG_FILE": "",
        },
    )
    async with stdio_client(parameters) as (receive, send):
        async with ClientSession(receive, send, read_timeout_seconds=timedelta(seconds=timeout)) as session:
            await session.initialize()
            desktop = DesktopMcp(session)
            await desktop.verify_contract()
            yield desktop
