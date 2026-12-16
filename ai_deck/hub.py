"""A shared pool of upstream MCP connections for every local AI client.

One private configuration file lists the upstream servers: local commands over
stdio, or remote Streamable HTTP endpoints, optionally behind OAuth. Each
client registers `ai-deck hub serve NAME`, a small stdio proxy that forwards
tools, resources and prompts to that upstream. Every client therefore shares
the same definitions and one OAuth login per server, instead of keeping its
own copy of commands, headers and tokens.

Configuration values can reference environment variables as `${NAME}`, so
the file itself does not need to hold credentials. OAuth tokens are stored in
plaintext JSON files with mode 0600 inside a 0700 directory. Nothing here
starts a daemon, opens a network port other than the one-off loopback login
callback, or sends telemetry.

The proxy needs the optional MCP extra (`pip install 'ai-deck[mcp]'`).
Configuration, validation and token storage use the standard library only.
"""

import asyncio
import json
import os
import re
import tempfile
import webbrowser
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import parse_qs, urlparse

NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
VARIABLE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
LOOPBACK = {"127.0.0.1", "localhost", "::1"}
ENTRY_PREFIX = "hub-"
STDIO_KEYS = {"command", "args", "env", "cwd", "timeout", "description"}
REMOTE_KEYS = {"url", "headers", "oauth", "scope", "timeout", "description"}
DEFAULT_TIMEOUT = 60
CALLBACK_PORT = 33418


class HubError(ValueError):
    """A configuration or connection problem. Messages never include credential values."""


@dataclass(frozen=True)
class Upstream:
    name: str
    command: str | None = None
    args: tuple[str, ...] = ()
    env: dict = field(default_factory=dict)
    cwd: str | None = None
    url: str | None = None
    headers: dict = field(default_factory=dict)
    oauth: bool = False
    scope: str | None = None
    timeout: float = DEFAULT_TIMEOUT
    description: str = ""

    @property
    def kind(self) -> str:
        return "stdio" if self.command else "remote"

    def public(self) -> dict:
        """A description safe to print: variable references, never their values."""
        item = {"name": self.name, "kind": self.kind}
        if self.description:
            item["description"] = self.description
        if self.command:
            item.update(command=self.command, args=list(self.args), env=sorted(self.env))
        else:
            item.update(url=self.url, headers=sorted(self.headers), oauth=self.oauth)
        return item


def hub_dir(home: Path) -> Path:
    return home / "hub"


def default_config(home: Path) -> Path:
    return hub_dir(home) / "servers.json"


def _strings(value, label: str) -> None:
    if not isinstance(value, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in value.items()):
        raise HubError(f"{label} must map names to strings")


def parse(data: object) -> dict[str, Upstream]:
    """Validate a configuration object. Unknown keys are errors, not silently ignored."""
    if not isinstance(data, dict) or not isinstance(data.get("servers"), dict):
        raise HubError('The configuration needs a "servers" object')
    if set(data) - {"servers", "$schema", "description"}:
        raise HubError("Unknown top-level keys: " + ", ".join(sorted(set(data) - {"servers", "$schema", "description"})))
    result = {}
    for name, options in data["servers"].items():
        if not isinstance(name, str) or not NAME.fullmatch(name) or len(name) > 40:
            raise HubError(f"Invalid server name: {name!r}. Use lowercase letters, digits and hyphens")
        if not isinstance(options, dict):
            raise HubError(f"{name}: expected an object")
        has_command, has_url = "command" in options, "url" in options
        if has_command == has_url:
            raise HubError(f"{name}: give exactly one of command or url")
        allowed = STDIO_KEYS if has_command else REMOTE_KEYS
        if unknown := set(options) - allowed:
            raise HubError(f"{name}: unknown keys {', '.join(sorted(unknown))}")
        timeout = options.get("timeout", DEFAULT_TIMEOUT)
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 1 <= timeout <= 600:
            raise HubError(f"{name}: timeout must be 1–600 seconds")
        description = options.get("description", "")
        if not isinstance(description, str):
            raise HubError(f"{name}: description must be text")
        if has_command:
            command, args = options["command"], options.get("args", [])
            if not isinstance(command, str) or not command.strip():
                raise HubError(f"{name}: command must be non-empty text")
            if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
                raise HubError(f"{name}: args must be a list of strings")
            _strings(options.get("env", {}), f"{name}: env")
            cwd = options.get("cwd")
            if cwd is not None and not isinstance(cwd, str):
                raise HubError(f"{name}: cwd must be text")
            result[name] = Upstream(name, command=command, args=tuple(args),
                                    env=dict(options.get("env", {})), cwd=cwd,
                                    timeout=float(timeout), description=description)
        else:
            url = options["url"]
            parsed = urlparse(url) if isinstance(url, str) else None
            if not parsed or parsed.scheme not in {"http", "https"} or not parsed.hostname:
                raise HubError(f"{name}: url must be an http(s) address")
            if parsed.scheme == "http" and parsed.hostname not in LOOPBACK:
                raise HubError(f"{name}: plain http is only allowed for loopback addresses")
            if parsed.username or parsed.password:
                raise HubError(f"{name}: put credentials in headers or OAuth, not in the url")
            _strings(options.get("headers", {}), f"{name}: headers")
            oauth, scope = options.get("oauth", False), options.get("scope")
            if not isinstance(oauth, bool):
                raise HubError(f"{name}: oauth must be true or false")
            if scope is not None and not isinstance(scope, str):
                raise HubError(f"{name}: scope must be text")
            result[name] = Upstream(name, url=url, headers=dict(options.get("headers", {})),
                                    oauth=oauth, scope=scope, timeout=float(timeout),
                                    description=description)
    return result


def load(path: Path) -> dict[str, Upstream]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise HubError(f"No hub configuration at {path}. Start from examples/hub-servers.json") from None
    except (UnicodeError, json.JSONDecodeError):
        raise HubError(f"{path} is not valid JSON") from None
    return parse(data)


def expand(value: str, env: dict) -> str:
    """Replace `${NAME}` with the variable's value. A missing variable is an error."""
    def substitute(match: re.Match) -> str:
        if match.group(1) not in env:
            raise HubError(f"Environment variable {match.group(1)} is not set")
        return env[match.group(1)]
    return VARIABLE.sub(substitute, value)


def permission_warnings(path: Path) -> list[str]:
    warnings = []
    if os.name == "posix" and path.exists() and path.stat().st_mode & 0o077:
        warnings.append(f"{path} is readable by other users. Run chmod 600 on it.")
    return warnings


# --- OAuth token storage --------------------------------------------------------


def _write_private(path: Path, data: dict) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, prefix=f".{path.name}.",
                                     delete=False, encoding="utf-8") as handle:
        os.chmod(handle.name, 0o600)
        json.dump(data, handle, indent=2)
        handle.write("\n")
    os.replace(handle.name, path)


class FileTokenStorage:
    """OAuth tokens and client registration for one upstream, re-read on every access.

    Re-reading lets several client processes see a refresh made by another one.
    The file is plaintext JSON with mode 0600; anyone with this account can read it.
    """

    def __init__(self, path: Path):
        self.path = path

    def _load(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (FileNotFoundError, UnicodeError, json.JSONDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def _store(self, key: str, value: dict) -> None:
        _write_private(self.path, {**self._load(), key: value})

    async def get_tokens(self):
        from mcp.shared.auth import OAuthToken
        data = self._load().get("tokens")
        return OAuthToken.model_validate(data) if data else None

    async def set_tokens(self, tokens) -> None:
        self._store("tokens", tokens.model_dump(mode="json", exclude_none=True))

    async def get_client_info(self):
        from mcp.shared.auth import OAuthClientInformationFull
        data = self._load().get("client_info")
        return OAuthClientInformationFull.model_validate(data) if data else None

    async def set_client_info(self, client_info) -> None:
        self._store("client_info", client_info.model_dump(mode="json", exclude_none=True))


def token_path(home: Path, name: str) -> Path:
    if not NAME.fullmatch(name):
        raise HubError("Invalid server name")
    return hub_dir(home) / "oauth" / f"{name}.json"


class _Callback(BaseHTTPRequestHandler):
    result: dict = {}

    def do_GET(self):  # noqa: N802 - http.server API
        query = parse_qs(urlparse(self.path).query)
        if urlparse(self.path).path != "/callback":
            self.send_error(404)
            return
        type(self).result = {key: values[0] for key, values in query.items() if values}
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"ai-deck hub login finished. You can close this tab.\n")

    def log_message(self, *args):  # Keep codes and states out of the terminal.
        pass


def _oauth(upstream: Upstream, home: Path, *, interactive: bool, port: int = CALLBACK_PORT,
           open_browser: bool = True):
    from mcp.client.auth import OAuthClientProvider
    from mcp.shared.auth import AuthorizationCodeResult, OAuthClientMetadata

    redirect = f"http://127.0.0.1:{port}/callback"
    metadata = OAuthClientMetadata(
        client_name="ai-deck Hub", redirect_uris=[redirect], scope=upstream.scope,
        grant_types=["authorization_code", "refresh_token"], response_types=["code"],
        token_endpoint_auth_method="none")
    server: dict = {}

    async def redirect_handler(url: str) -> None:
        if not interactive:
            raise HubError(f"{upstream.name} needs a login. Run once: ai-deck hub login {upstream.name}")
        handler = type("Callback", (_Callback,), {"result": {}})
        httpd = HTTPServer(("127.0.0.1", port), handler)
        server.update(httpd=httpd, handler=handler)
        Thread(target=httpd.serve_forever, daemon=True).start()
        print(f"Open this address to sign in to {upstream.name}:\n{url}", flush=True)
        if open_browser:
            webbrowser.open(url)

    async def callback_handler() -> AuthorizationCodeResult:
        httpd, handler = server["httpd"], server["handler"]
        try:
            for _ in range(600 * 10):
                if handler.result:
                    break
                await asyncio.sleep(0.1)
            else:
                raise HubError("Login timed out")
        finally:
            httpd.shutdown()
            httpd.server_close()
        if "code" not in handler.result:
            raise HubError(f"Login was not completed: {handler.result.get('error', 'no code')}")
        return AuthorizationCodeResult(code=handler.result["code"], state=handler.result.get("state"),
                                       iss=handler.result.get("iss"))

    return OAuthClientProvider(server_url=upstream.url, client_metadata=metadata,
                               storage=FileTokenStorage(token_path(home, upstream.name)),
                               redirect_handler=redirect_handler, callback_handler=callback_handler)


# --- Connecting -------------------------------------------------------------------


def transport(upstream: Upstream, home: Path, env: dict | None = None, *,
              interactive: bool = False, open_browser: bool = True):
    """An MCP client transport for the upstream, with variables expanded at connect time."""
    env = dict(os.environ if env is None else env)
    if upstream.command:
        from mcp import StdioServerParameters
        child = {**env, **{k: expand(v, env) for k, v in upstream.env.items()}}
        return StdioServerParameters(
            command=expand(upstream.command, env), args=[expand(a, env) for a in upstream.args],
            env=child, cwd=expand(upstream.cwd, env) if upstream.cwd else None)
    from mcp.client.streamable_http import streamable_http_client
    from mcp.shared._httpx_utils import create_mcp_http_client
    headers = {k: expand(v, env) for k, v in upstream.headers.items()}
    auth = _oauth(upstream, home, interactive=interactive, open_browser=open_browser) \
        if upstream.oauth else None
    client = create_mcp_http_client(headers=headers or None, auth=auth)
    return streamable_http_client(expand(upstream.url, env), http_client=client)


def _safe(error: BaseException) -> str:
    """Report the innermost cause without echoing request or response bodies."""
    while isinstance(error, BaseExceptionGroup) and error.exceptions:
        error = error.exceptions[0]
    if isinstance(error, HubError):
        return str(error)
    return type(error).__name__


async def probe(upstream: Upstream, home: Path, env: dict | None = None) -> dict:
    from mcp import Client
    try:
        async with asyncio.timeout(upstream.timeout):
            async with Client(transport(upstream, home, env),
                              read_timeout_seconds=upstream.timeout) as client:
                tools = await client.list_tools()
        return {"name": upstream.name, "ready": True, "tools": [tool.name for tool in tools.tools]}
    except (Exception, asyncio.CancelledError) as error:  # noqa: BLE001 - reported, not raised
        return {"name": upstream.name, "ready": False, "error": _safe(error)}


async def login(upstream: Upstream, home: Path, *, port: int = CALLBACK_PORT,
                open_browser: bool = True) -> dict:
    from mcp import Client
    if not upstream.oauth:
        raise HubError(f"{upstream.name} does not use OAuth")
    from mcp.client.streamable_http import streamable_http_client
    from mcp.shared._httpx_utils import create_mcp_http_client
    env = dict(os.environ)
    auth = _oauth(upstream, home, interactive=True, port=port, open_browser=open_browser)
    client = create_mcp_http_client(headers={k: expand(v, env) for k, v in upstream.headers.items()}
                                    or None, auth=auth)
    async with Client(streamable_http_client(upstream.url, http_client=client),
                      read_timeout_seconds=upstream.timeout) as session:
        tools = await session.list_tools()
    return {"name": upstream.name, "authenticated": True, "tools": len(tools.tools)}


def logout(upstream: Upstream, home: Path) -> dict:
    path = token_path(home, upstream.name)
    existed = path.exists()
    path.unlink(missing_ok=True)
    return {"name": upstream.name, "removed": existed}


def build_proxy(upstream: Upstream, home: Path, env: dict | None = None):
    """A low-level MCP server that forwards every request to one upstream.

    The upstream connection opens with the proxy and closes with it. If it cannot
    open, the proxy still starts and reports the reason on each request, so the
    client shows a useful error instead of a dead server.
    """
    import mcp_types as types
    from mcp import Client
    from mcp.server.lowlevel import Server

    @asynccontextmanager
    async def lifespan(_server):
        state = {"client": None, "error": None}
        async with AsyncExitStack() as stack:
            try:
                async with asyncio.timeout(upstream.timeout):
                    state["client"] = await stack.enter_async_context(
                        Client(transport(upstream, home, env), read_timeout_seconds=upstream.timeout))
            except (Exception, asyncio.CancelledError) as error:  # noqa: BLE001
                state["error"] = f"Upstream {upstream.name} is unavailable: {_safe(error)}"
            yield state

    def upstream_of(ctx):
        state = ctx.lifespan_context
        if state["client"] is None:
            raise HubError(state["error"])
        return state["client"]

    def cursor(params):
        return getattr(params, "cursor", None) if params is not None else None

    async def list_tools(ctx, params):
        if ctx.lifespan_context["client"] is None:
            return types.ListToolsResult(tools=[])
        return await upstream_of(ctx).list_tools(cursor=cursor(params))

    async def call_tool(ctx, params):
        if ctx.lifespan_context["client"] is None:
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=ctx.lifespan_context["error"])],
                is_error=True)
        return await upstream_of(ctx).call_tool(params.name, params.arguments or {})

    async def list_resources(ctx, params):
        if ctx.lifespan_context["client"] is None:
            return types.ListResourcesResult(resources=[])
        return await upstream_of(ctx).list_resources(cursor=cursor(params))

    async def list_resource_templates(ctx, params):
        if ctx.lifespan_context["client"] is None:
            return types.ListResourceTemplatesResult(resource_templates=[])
        return await upstream_of(ctx).list_resource_templates(cursor=cursor(params))

    async def read_resource(ctx, params):
        return await upstream_of(ctx).read_resource(params.uri)

    async def list_prompts(ctx, params):
        if ctx.lifespan_context["client"] is None:
            return types.ListPromptsResult(prompts=[])
        return await upstream_of(ctx).list_prompts(cursor=cursor(params))

    async def get_prompt(ctx, params):
        return await upstream_of(ctx).get_prompt(params.name, params.arguments)

    return Server(
        f"ai-deck hub: {upstream.name}", lifespan=lifespan,
        instructions=upstream.description or None,
        on_list_tools=list_tools, on_call_tool=call_tool, on_list_resources=list_resources,
        on_list_resource_templates=list_resource_templates, on_read_resource=read_resource,
        on_list_prompts=list_prompts, on_get_prompt=get_prompt,
    )


def serve(upstream: Upstream, home: Path) -> None:
    import anyio
    from mcp.server.stdio import stdio_server

    server = build_proxy(upstream, home)

    async def main():
        async with stdio_server() as (read, write):
            await server.run(read, write, server.create_initialization_options())

    anyio.run(main)


def entries(names: list[str], executable: list[str], home: Path, config: Path | None) -> dict:
    """Client entries (`hub-NAME`) that launch the proxy for each configured server."""
    result = {}
    for name in names:
        command = [*executable, "--home", str(home), "hub"]
        if config is not None:
            command += ["--config", str(config)]
        result[ENTRY_PREFIX + name] = [*command, "serve", name]
    return result

