"""A small MCP client over stdio, for the auto events shim's own copy of a kit server.

The Bot's harness owns its own pipe to each server in the Bot's kit, and Crew
cannot share it, so the shim starts a second copy of the server from the same
entry (``command``, ``args``, ``env``). It starts it the way a probe does: in the
sandbox (``sandboxed_spawn_argv_async``, mode ``standard``), with the gateway's
reserved ``KIROCREW_`` keys dropped from the entry's ``env``. A loader key the
launcher must not see (``PYTHONPATH`` and the rest of
``env.sanitize_spec_env``'s deny list) is set inside the sandbox instead, through
the ``env`` program in front of the command, which is how the harness passes it to
the server (on a host without ``env``, on the child's own environment).

Both MCP handshakes are spoken. The :data:`MODERN_PROTOCOL` era (``server/discover``, each
request carrying the ``_meta`` envelope) is tried first, because the SEP-3415
Events extension is advertised there; a server that refuses it is started again
and spoken to with the 2025 ``initialize``.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import logging
import os
import shutil
import stat
import types
from pathlib import Path
from typing import Any

from kiro_crew.channel_host.mcp_http import ChannelServerError

logger = logging.getLogger(__name__)

EVENTS_EXTENSION = "io.modelcontextprotocol/events"
MODERN_PROTOCOL = "2026-07-28"
LEGACY_PROTOCOL = "2025-06-18"
_CLIENT_INFO = {"name": "kirocrew-auto-events", "version": "1"}
_CLIENT_CAPS: dict[str, Any] = {"extensions": {EVENTS_EXTENSION: {}}}
_ENVELOPE = {
    "io.modelcontextprotocol/protocolVersion": MODERN_PROTOCOL,
    "io.modelcontextprotocol/clientCapabilities": _CLIENT_CAPS,
    "io.modelcontextprotocol/clientInfo": _CLIENT_INFO,
}
#: One JSON-RPC line from the server; a longer one ends the connection.
_LINE_MAX = 4 * 1024 * 1024


def _entry_argv_env(
    entry: dict[str, Any],
) -> tuple[list[str], dict[str, str], dict[str, str], dict[str, str]]:
    """``(argv, launcher env, declared env, in-sandbox env)`` for a stdio kit *entry*.

    The declared env is the entry's own, as the harness launch passes it: home
    placeholders expanded (``expand_spec_args``), with
    the gateway's reserved ``KIROCREW_`` keys dropped. It goes on the child's
    environment after the wrap. An entry that declares a credential key the sandbox
    launcher scrubs (``is_credential_env_key``) is refused.
    The loader keys the launcher must not see (``_SPEC_ENV_DENIED_PREFIXES``) are the
    in-sandbox env, set inside the sandbox instead.
    """
    from kiro_crew.env import (
        _SPEC_ENV_DENIED_PREFIXES,
        expand_spec_args,
        mcp_search_path,
        sanitize_spec_env,
        spec_path_key,
    )

    command = entry.get("command")
    args = entry.get("args") or []
    if not isinstance(command, str) or not command or not isinstance(args, list):
        raise ChannelServerError("not a stdio entry")
    # Home placeholders expand in the command too, as MCP materialization does.
    command = str(expand_spec_args([command])[0])
    declared = {str(k): v for k, v in (entry.get("env") or {}).items() if isinstance(v, str)}
    from kiro_crew.mcp_gateway.secret_uri import secret_reference_keys

    if secret_reference_keys(declared):
        # Refused, never resolved: the entry comes from agent-writable input, and only
        # a launch the gateway routes and approves may receive a vault credential.
        # shortcut: such a server gets no shim; route it through MCP Management to
        # give it one once that path can feed the shim.
        raise ChannelServerError("the entry declares a secret:// reference")
    from kiro_crew.mcp_gateway.manager import is_credential_env_key

    if any(is_credential_env_key(k) for k in declared):
        # Refused, as the gateway's own sandboxed MCP backends never forward one
        # (``daemon.launch``, ``rewriter_env``): the sandbox launcher scrubs these
        # keys after any value set here, so the server could never authenticate.
        # shortcut: such a server gets no shim; revisit with a launcher-side carry.
        raise ChannelServerError("the entry declares a credential the sandbox scrubs")
    keys = list(declared)
    declared = dict(zip(keys, expand_spec_args([declared[k] for k in keys])))
    inner = {
        k: v
        for k, v in declared.items()
        if any(k.upper().startswith(p) for p in _SPEC_ENV_DENIED_PREFIXES)
    }
    own = sanitize_spec_env((k, v) for k, v in declared.items() if k not in inner)
    launcher = dict(os.environ)
    # The entry's search path under whatever spelling it declares (``Path`` on a
    # Windows-written spec), as the MCP resolver reads it; no other spelling survives.
    path_key = spec_path_key(declared)
    launcher["PATH"] = mcp_search_path(declared.get(path_key, "") if path_key else "")
    for key in [k for k in own if k.upper() == "PATH"]:
        own.pop(key)
    resolved = command if os.path.isabs(command) else shutil.which(command, path=launcher["PATH"])
    if not resolved:
        raise ChannelServerError("command not found")
    argv = [resolved, *[str(a) for a in expand_spec_args([str(a) for a in args])]]
    return argv, launcher, own, inner


def _open_log(path: Path) -> Any:
    """Open *path* for appending without following a link: the gateway runs outside
    the agents' sandbox and an agent can write in the data home, so a link planted at
    the log path must not hand the child a descriptor to another file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.parent.is_symlink():
        raise ChannelServerError("log folder is a link")
    if os.name == "nt":
        from kiro_crew.platform_compat import win_open_no_reparse

        # Windows has no O_NOFOLLOW: open the name itself, never a reparse point.
        fd = win_open_no_reparse(path, directory=False, append=True)
    else:
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW
        fd = os.open(path, flags | os.O_CLOEXEC, 0o600)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ChannelServerError("log is not a regular file")
    return os.fdopen(fd, "ab")


class McpStdioClient:
    """One stdio connection: ``async with`` starts the server and shakes hands."""

    def __init__(
        self, entry: dict[str, Any], *, stderr_path: Path | None = None, cwd: str | None = None
    ):
        self.entry = entry
        self.stderr_path = stderr_path
        #: The directory the server runs in: the session's work dir, as the harness
        #: starts its own copy there, so a relative script path resolves the same.
        self.cwd = cwd
        self.modern = True
        #: The server's capabilities as the handshake reported them.
        self.capabilities: dict[str, Any] = {}
        self._proc: asyncio.subprocess.Process | None = None
        self._cleanup: str | None = None
        self._id = 0
        self._lock = asyncio.Lock()

    async def _spawn(self) -> None:
        from kiro_crew.sandbox_spawn import sandboxed_spawn_argv, sandboxed_spawn_argv_async

        # Off the loop: a vault reference is resolved from disk.
        argv, env, own, inner = await asyncio.to_thread(_entry_argv_env, self.entry)
        env_tool = shutil.which("env") if inner else None
        if inner and env_tool:
            # Set inside the sandbox, after confinement, as the harness sets them.
            argv = [env_tool, *[f"{k}={v}" for k, v in inner.items()], *argv]
        from kiro_crew.sandbox_tiers import app_backend_secret_mask_targets

        # A third-party server: the gateway's own secrets stay masked, as the
        # discovery probe masks them, and it is never taken for kiro-cli by its
        # name (that would hand isolation to a sandbox it does not have).
        secret_mask = await asyncio.to_thread(app_backend_secret_mask_targets)
        wrapped, env, self._cleanup = await sandboxed_spawn_argv_async(
            argv,
            mode="standard",
            env=env,
            strip_python_env=True,
            extra_hidden_dirs=secret_mask,
            _prepare=functools.partial(sandboxed_spawn_argv, is_kiro_cli=False),
        )
        # The entry's own declarations, after the wrap: the harness passes them too.
        env = {**env, **own}
        if inner and not env_tool:
            # shortcut: no `env` program (Windows), so the keys go on the wrapped
            # child's own environment; revisit if a Windows sandbox wraps a launcher.
            env = {**env, **inner}
        err: Any = asyncio.subprocess.DEVNULL
        if self.stderr_path is not None:
            err = await asyncio.to_thread(_open_log, self.stderr_path)
        from kiro_crew.sandbox_rlimit import (
            RLIMIT_PROFILE_SESSION_HOST,
            create_subprocess_limited,
        )

        try:
            # A long-lived server, as the gateway's own MCP backends are.
            self._proc = await create_subprocess_limited(
                *wrapped,
                profile=RLIMIT_PROFILE_SESSION_HOST,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=err,
                env=env,
                cwd=self.cwd,
                limit=_LINE_MAX,
                start_new_session=True,
            )
        finally:
            if err is not asyncio.subprocess.DEVNULL:
                err.close()

    async def _stop(self) -> None:
        proc, self._proc = self._proc, None
        if proc is not None and proc.returncode is None:
            from kiro_crew.platform_compat import terminate_and_reap

            with contextlib.suppress(Exception):
                await terminate_and_reap(proc, grace=3.0)
        if self._cleanup:
            with contextlib.suppress(OSError):
                Path(self._cleanup).unlink(missing_ok=True)
            self._cleanup = None

    async def __aenter__(self) -> "McpStdioClient":
        try:
            await self._spawn()
            try:
                result = await self._request("server/discover", {}, 30)
                self.modern = True
            except ChannelServerError:
                # The era is the connection's: a refused discover may have fixed it,
                # so the 2025 handshake gets a fresh process.
                await self._stop()
                await self._spawn()
                self.modern = False
                result = await self._request(
                    "initialize",
                    {
                        "protocolVersion": LEGACY_PROTOCOL,
                        "capabilities": _CLIENT_CAPS,
                        "clientInfo": _CLIENT_INFO,
                    },
                    30,
                )
                await self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            caps = result.get("capabilities")
            self.capabilities = caps if isinstance(caps, dict) else {}
        except BaseException:
            await self._stop()
            raise
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: types.TracebackType | None,
    ) -> None:
        await self._stop()

    async def _send(self, message: dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.returncode is not None:
            raise ChannelServerError("server exited")
        try:
            proc.stdin.write((json.dumps(message) + "\n").encode("utf-8"))
            await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError) as exc:
            raise ChannelServerError("server exited") from exc

    async def _read_answer(self, want: int) -> dict[str, Any]:
        proc = self._proc
        assert proc is not None and proc.stdout is not None
        while True:
            try:
                line = await proc.stdout.readline()
            except (ValueError, asyncio.LimitOverrunError) as exc:
                raise ChannelServerError("line too long") from exc
            if not line:
                raise ChannelServerError("server exited")
            try:
                message = json.loads(line)
            except ValueError:
                continue  # A stray print on stdout is not ours to read.
            if not isinstance(message, dict):
                continue
            if message.get("id") == want and ("result" in message or "error" in message):
                return message
            if "method" in message and "id" in message:
                # A request from the server (sampling, roots, elicitation): this
                # client offers none of them.
                await self._send(
                    {
                        "jsonrpc": "2.0",
                        "id": message["id"],
                        "error": {"code": -32601, "message": "not offered"},
                    }
                )

    async def _request(self, method: str, params: dict[str, Any], timeout: float) -> dict[str, Any]:
        async with self._lock:
            self._id += 1
            want = self._id
            if self.modern:
                params = {**params, "_meta": {**(params.get("_meta") or {}), **_ENVELOPE}}
            await self._send({"jsonrpc": "2.0", "id": want, "method": method, "params": params})
            try:
                answer = await asyncio.wait_for(self._read_answer(want), timeout)
            except asyncio.TimeoutError as exc:
                raise ChannelServerError("timed out") from exc
        if "error" in answer or not isinstance(answer.get("result"), dict):
            err = answer.get("error") or {}
            raise ChannelServerError(str(err.get("message", "no result"))[:200])
        return dict(answer["result"])

    async def request(
        self, method: str, params: dict[str, Any], timeout: float = 30
    ) -> dict[str, Any]:
        """One JSON-RPC request; an error answer raises :class:`ChannelServerError`."""
        return await self._request(method, params, timeout)
