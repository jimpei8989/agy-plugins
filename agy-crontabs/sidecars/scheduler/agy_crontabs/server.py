"""Loopback-only asyncio HTTP/1.1 server compatible with Antigravity's sidecar_sdk UI contract."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from http import HTTPStatus
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from .models import app_data_dir
from .scheduler import NotFoundError, Scheduler, ValidationError

log = logging.getLogger("agy_crontabs.http")

BIND_HOST = "127.0.0.1"
MAX_BODY_BYTES = 2 * 1024 * 1024  # 2 MiB

# Minimal fallback preload shim when running standalone outside Antigravity's lib/node_modules/sidecar_sdk.
_FALLBACK_PRELOAD_JS = """\
(function() {
  const params = new URLSearchParams(window.location.search);
  const token = params.get('token');
  const conversationId = params.get('conversationId');
  let workspaceUris = [];
  const listeners = new Set();

  window.addEventListener('message', (event) => {
    if (event.data && event.data.type === 'theme-change' && event.data.payload && event.data.payload.cssVariables) {
      for (const [k, v] of Object.entries(event.data.payload.cssVariables)) {
        document.documentElement.style.setProperty(k, v);
      }
    } else if (event.data && event.data.type === 'workspace-change') {
      workspaceUris = Array.isArray(event.data.payload && event.data.payload.workspaceUris)
        ? [...event.data.payload.workspaceUris]
        : [];
      for (const fn of listeners) {
        try { fn([...workspaceUris]); } catch (_) {}
      }
    }
  });

  function secureFetch(url, options = {}) {
    const headers = new Headers(options.headers || {});
    headers.set('Content-Type', 'application/json');
    if (token) headers.set('X-Sidecar-Token', token);
    return fetch(url, { ...options, headers });
  }

  window.sidecar = {
    conversationId,
    fetch: secureFetch,
    async getWorkspaceUris() { return [...workspaceUris]; },
    onWorkspaceChange(fn) {
      if (typeof fn !== 'function') return () => {};
      listeners.add(fn);
      return () => listeners.delete(fn);
    },
    ui: {
      toggleConversation(id, options) {
        if (window.parent && window.parent !== window) {
          const payload = options && typeof options === 'object' ? { conversationId: id, ...options } : { conversationId: id };
          window.parent.postMessage({ type: 'toggle-conversation', payload }, '*');
        }
      },
      toggleAuxPane(request) {
        if (window.parent && window.parent !== window) {
          window.parent.postMessage({ type: 'toggle-aux-pane', payload: request }, '*');
        }
      }
    }
  };
})();
"""


def _load_preload_js() -> str:
    sdk_preload = app_data_dir() / "lib" / "node_modules" / "sidecar_sdk" / "preload.js"
    if sdk_preload.is_file():
        try:
            return sdk_preload.read_text(encoding="utf-8")
        except OSError:
            pass
    return _FALLBACK_PRELOAD_JS


class SidecarHttpServer:
    """Serves the Crontabs SPA and JSON API on ``127.0.0.1:$ANTIGRAVITY_SIDECAR_WEB_PORT``."""

    def __init__(
        self,
        scheduler: Scheduler,
        port: int | None = None,
        ui_token: str | None = None,
        static_dir: Path | None = None,
    ):
        self.scheduler = scheduler
        env_port = os.environ.get("ANTIGRAVITY_SIDECAR_WEB_PORT", "").strip()
        self.port = port if port is not None else (int(env_port) if env_port else 8787)
        self.ui_token = ui_token if ui_token is not None else os.environ.get("ANTIGRAVITY_SIDECAR_UI_TOKEN", "")
        self.static_dir = static_dir or (Path(__file__).resolve().parent.parent / "static")
        self._preload_js = _load_preload_js()
        self._server: asyncio.AbstractServer | None = None

    @property
    def bound_port(self) -> int:
        if self._server and self._server.sockets:
            return int(self._server.sockets[0].getsockname()[1])
        return self.port

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle_client, host=BIND_HOST, port=self.port)
        log.info("[sidecar] listening on %s:%s", BIND_HOST, self.bound_port)

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    def _authorized(self, headers: dict[str, str], query: dict[str, list[str]]) -> bool:
        if not self.ui_token:
            return True
        provided = headers.get("x-sidecar-token") or (query.get("token", [""])[0])
        return provided == self.ui_token

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request_line = await asyncio.wait_for(reader.readline(), timeout=15.0)
            if not request_line:
                return
            parts = request_line.decode("latin-1").rstrip("\r\n").split(" ")
            if len(parts) < 2:
                await self._write_response(writer, 400, {"error": "malformed request line"})
                return
            method, target = parts[0].upper(), parts[1]

            headers: dict[str, str] = {}
            while True:
                line = await asyncio.wait_for(reader.readline(), timeout=15.0)
                if not line or line in (b"\r\n", b"\n"):
                    break
                decoded = line.decode("latin-1").rstrip("\r\n")
                if ":" in decoded:
                    k, v = decoded.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            content_length = int(headers.get("content-length", "0") or "0")
            if content_length > MAX_BODY_BYTES:
                await self._write_response(writer, 413, {"error": "payload too large"})
                return
            body_bytes = await asyncio.wait_for(reader.readexactly(content_length), timeout=30.0) if content_length > 0 else b""

            status, content_type, resp_body = await self.dispatch(method, target, headers, body_bytes)
            await self._write_raw(writer, status, content_type, resp_body)
        except Exception as exc:
            log.debug("HTTP connection error: %s", exc)
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def dispatch(
        self,
        method: str,
        target: str,
        headers: dict[str, str],
        body_bytes: bytes,
    ) -> tuple[int, str, bytes]:
        split = urlsplit(target)
        path = split.path or "/"
        query = parse_qs(split.query, keep_blank_values=True)

        # Unauthenticated static shell routes (iframe loads / with ?token=... and fetches /preload.js).
        if method == "GET" and path in ("/", "/index.html"):
            html = (self.static_dir / "index.html").read_bytes()
            return 200, "text/html; charset=utf-8", html
        if method == "GET" and path == "/preload.js":
            return 200, "application/javascript; charset=utf-8", self._preload_js.encode("utf-8")
        if method == "GET" and path == "/api/health":
            return self._json(200, {"ok": True, "plugin": "agy-crontabs"})

        # Enforce sidecar UI token on all API and _sidecar endpoints.
        if not self._authorized(headers, query):
            return self._json(401, {"error": "unauthorized"})

        data: dict[str, Any] = {}
        for k, vals in query.items():
            if k.lower() != "token" and vals:
                data[k] = vals[0]
        if body_bytes:
            try:
                parsed = json.loads(body_bytes.decode("utf-8"))
                if isinstance(parsed, dict):
                    data.update(parsed)
                else:
                    return self._json(400, {"error": "JSON body must be an object"})
            except ValueError as exc:
                return self._json(400, {"error": f"invalid JSON body: {exc}"})

        try:
            return await self._route_api(method, path, data)
        except ValidationError as exc:
            return self._json(400, {"error": str(exc)})
        except NotFoundError as exc:
            return self._json(404, {"error": str(exc)})
        except Exception as exc:
            log.exception("API error on %s %s", method, path)
            return self._json(500, {"error": str(exc)})

    async def _route_api(self, method: str, path: str, data: dict[str, Any]) -> tuple[int, str, bytes]:
        # Official sidecar_sdk preload.js compatibility endpoints
        if path == "/_sidecar/get-conversation-metadata" and method == "POST":
            cid = str(data.get("conversationId") or "").strip()
            if not cid:
                return self._json(200, {})
            rc, out, err = await self.scheduler.runner.exec_agentapi(["get-conversation-metadata", cid])
            if rc != 0:
                return self._json(200, {"error": (err or out).strip()})
            return self._json(200, json.loads(out) if out.strip() else {})

        if path == "/api/state" and method == "GET":
            return self._json(200, self.scheduler.snapshot())

        if path == "/api/reload" and method == "POST":
            reloaded = self.scheduler.reload(force=True)
            return self._json(200, {"reloaded": reloaded, "state": self.scheduler.snapshot()})

        if path == "/api/defaults" and method in ("PUT", "POST"):
            defaults = self.scheduler.update_defaults(data)
            return self._json(200, {"defaults": defaults, "state": self.scheduler.snapshot()})

        if path == "/api/workspaces" and method == "POST":
            ws = self.scheduler.upsert_workspace(data)
            return self._json(200, {"workspace": ws, "state": self.scheduler.snapshot()})

        if path == "/api/workspaces" and method == "DELETE":
            name = str(data.get("name") or "").strip()
            if not name:
                raise ValidationError("workspace 'name' is required")
            self.scheduler.delete_workspace(name)
            return self._json(200, {"deleted": name, "state": self.scheduler.snapshot()})

        if path == "/api/jobs" and method == "POST":
            ws_name = str(data.get("workspace") or "").strip()
            if not ws_name:
                raise ValidationError("'workspace' is required")
            job_payload = data.get("job") if isinstance(data.get("job"), dict) else data
            inst_content = data.get("instruction_content") if isinstance(data.get("instruction_content"), str) else None
            prev_name = str(data.get("previous_name") or "").strip() or None
            saved = self.scheduler.upsert_job(
                ws_name,
                job_payload,
                instruction_content=inst_content,
                previous_name=prev_name,
            )
            return self._json(200, {"job": saved, "state": self.scheduler.snapshot()})

        if path == "/api/jobs" and method == "DELETE":
            ws_name = str(data.get("workspace") or "").strip()
            job_name = str(data.get("name") or data.get("job_name") or "").strip()
            if not ws_name or not job_name:
                raise ValidationError("'workspace' and 'name' are required")
            self.scheduler.delete_job(ws_name, job_name)
            return self._json(200, {"deleted": job_name, "state": self.scheduler.snapshot()})

        if path == "/api/instruction" and method == "GET":
            ws_name = str(data.get("workspace") or "").strip()
            job_name = str(data.get("name") or data.get("job_name") or "").strip()
            if not ws_name or not job_name:
                raise ValidationError("'workspace' and 'name' are required")
            return self._json(200, self.scheduler.read_instruction(ws_name, job_name))

        if path == "/api/trigger" and method == "POST":
            ws_name = str(data.get("workspace") or "").strip()
            job_name = str(data.get("name") or data.get("job_name") or "").strip()
            if not ws_name or not job_name:
                raise ValidationError("'workspace' and 'name' are required")
            rec = self.scheduler.trigger(ws_name, job_name, trigger="manual")
            return self._json(200, {"run": rec, "state": self.scheduler.snapshot()})

        if path == "/api/reset-conversation" and method == "POST":
            ws_name = str(data.get("workspace") or "").strip()
            job_name = str(data.get("name") or data.get("job_name") or "").strip()
            if not ws_name or not job_name:
                raise ValidationError("'workspace' and 'name' are required")
            cleared = self.scheduler.reset_conversation(ws_name, job_name)
            return self._json(200, {"cleared": cleared, "state": self.scheduler.snapshot()})

        if path == "/api/runs" and method == "GET":
            ws_name = str(data.get("workspace") or "").strip() or None
            job_name = str(data.get("name") or data.get("job_name") or "").strip() or None
            limit = int(data.get("limit") or 50)
            return self._json(200, {"runs": self.scheduler.history.list(workspace=ws_name, job_name=job_name, limit=limit)})

        return self._json(404, {"error": f"not found: {method} {path}"})

    @staticmethod
    def _json(status: int, payload: dict[str, Any]) -> tuple[int, str, bytes]:
        return status, "application/json; charset=utf-8", json.dumps(payload, ensure_ascii=False).encode("utf-8")

    async def _write_response(self, writer: asyncio.StreamWriter, status: int, payload: dict[str, Any]) -> None:
        st, ct, raw = self._json(status, payload)
        await self._write_raw(writer, st, ct, raw)

    @staticmethod
    async def _write_raw(writer: asyncio.StreamWriter, status: int, content_type: str, body: bytes) -> None:
        try:
            phrase = HTTPStatus(status).phrase
        except ValueError:
            phrase = "OK"
        head = (
            f"HTTP/1.1 {status} {phrase}\r\n"
            f"Content-Type: {content_type}\r\n"
            f"Content-Length: {len(body)}\r\n"
            "Cache-Control: no-store\r\n"
            "Connection: close\r\n\r\n"
        ).encode("latin-1")
        writer.write(head + body)
        await writer.drain()
