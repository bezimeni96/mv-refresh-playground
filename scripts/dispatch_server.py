#!/usr/bin/env python3
"""Local page that dispatches the existing refresh-mv workflow.

Reads mv_dependencies.yaml for the allowlist and dependency chain.
Sends workflow_dispatch through the GitHub API (GITHUB_TOKEN or GH_TOKEN)
or the gh CLI. Database secrets stay on the Actions job.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from refresh_mv import build_refresh_sql, load_graph, resolve_refresh_order

LOG = logging.getLogger("dispatch_server")

CONFIG_PATH = ROOT / "mv_dependencies.yaml"
INDEX_PATH = ROOT / "web" / "index.html"
WORKFLOW_FILE = "refresh-mv.yml"
DEFAULT_REF = "main"
MAX_BODY = 8192
REF_RE = re.compile(r"^[A-Za-z0-9._/-]{1,255}$")
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

Sender = Callable[[dict[str, Any]], str]


def detect_repository(root: Path = ROOT) -> str:
    env = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if env:
        if not REPO_RE.fullmatch(env):
            raise ValueError(f"GITHUB_REPOSITORY nije owner/name: {env!r}")
        return env

    try:
        proc = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        proc = None

    url = proc.stdout.strip() if proc and proc.returncode == 0 else ""
    match = re.search(r"github\.com[:/]([^/\s]+)/([^/\s]+?)(?:\.git)?$", url)
    if not match:
        raise ValueError(
            "Ne mogu da nađem GitHub repo. Podesi GITHUB_REPOSITORY=owner/name."
        )
    return f"{match.group(1)}/{match.group(2)}"


def dispatch_backend() -> str | None:
    if os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN"):
        return "token"
    if shutil.which("gh"):
        return "gh"
    return None


def actions_url(repository: str) -> str:
    return f"https://github.com/{repository}/actions/workflows/{WORKFLOW_FILE}"


def normalize_ref(ref: str) -> str:
    ref = ref.strip()
    if not REF_RE.fullmatch(ref) or ref.startswith(("-", "/")) or ".." in ref:
        raise ValueError(f"Neispravna grana: {ref!r}")
    return ref


def resolve_dispatch(target: str, mock: bool, ref: str) -> dict[str, Any]:
    if not isinstance(target, str) or not target:
        raise ValueError("target_mv je obavezan")
    if not isinstance(mock, bool):
        raise ValueError("mock_mode mora biti boolean")

    graph = load_graph(CONFIG_PATH)
    if target not in graph.allowlist:
        allowed = ", ".join(sorted(graph.allowlist))
        raise ValueError(
            f"target_mv '{target}' nije u allowlist-i. Dozvoljeno: {allowed}"
        )

    return {
        "target_mv": target,
        "mock_mode": "true" if mock else "false",
        "ref": normalize_ref(ref),
        "order": resolve_refresh_order(graph, target),
    }


def catalog_payload(repository: str, ref: str) -> dict[str, Any]:
    graph = load_graph(CONFIG_PATH)
    views: list[dict[str, Any]] = []
    for name, cfg in graph.views.items():
        order = resolve_refresh_order(graph, name)
        views.append(
            {
                "name": name,
                "depends_on": list(cfg.depends_on),
                "concurrently": cfg.concurrently,
                "mock_delay_seconds": cfg.mock_delay_seconds,
                "refresh_order": [
                    {
                        "name": step,
                        "concurrently": graph.views[step].concurrently,
                        "mock_delay_seconds": graph.views[step].mock_delay_seconds,
                        "sql": build_refresh_sql(
                            graph.schema,
                            step,
                            graph.views[step].concurrently,
                        ),
                    }
                    for step in order
                ],
            }
        )

    backend = dispatch_backend()
    return {
        "ok": True,
        "repository": repository,
        "ref": ref,
        "workflow": WORKFLOW_FILE,
        "schema": graph.schema,
        "dispatch_via": backend,
        "actions_url": actions_url(repository),
        "views": views,
    }


def _token() -> str | None:
    return os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")


def _redact(message: str) -> str:
    token = _token()
    if token and token in message:
        return message.replace(token, "***")
    return message


def send_with_token(repository: str, spec: dict[str, Any]) -> None:
    token = _token()
    if not token:
        raise RuntimeError("GITHUB_TOKEN nije podešen")

    url = (
        f"https://api.github.com/repos/{repository}"
        f"/actions/workflows/{WORKFLOW_FILE}/dispatches"
    )
    body = json.dumps(
        {
            "ref": spec["ref"],
            "inputs": {
                "target_mv": spec["target_mv"],
                "mock_mode": spec["mock_mode"],
            },
        }
    ).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "mv-refresh-playground",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            if response.status != 204:
                raise RuntimeError(f"GitHub je vratio status {response.status}")
    except urllib.error.HTTPError as exc:
        detail = _redact(exc.read().decode("utf-8", errors="replace")[:500])
        raise RuntimeError(
            f"GitHub je odbio dispatch ({exc.code}): {detail}"
        ) from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Mreža do GitHuba nije uspela: {exc.reason}") from exc


def send_with_gh(repository: str, spec: dict[str, Any]) -> None:
    command = [
        "gh",
        "workflow",
        "run",
        WORKFLOW_FILE,
        "--repo",
        repository,
        "--ref",
        spec["ref"],
        "-f",
        f"target_mv={spec['target_mv']}",
        "-f",
        f"mock_mode={spec['mock_mode']}",
    ]
    try:
        proc = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"gh workflow run nije uspeo: {exc}") from exc

    if proc.returncode != 0:
        message = _redact((proc.stderr or proc.stdout).strip())
        raise RuntimeError(message or "gh workflow run nije uspeo")


def perform_dispatch(
    target: str,
    mock: bool,
    ref: str,
    repository: str,
    sender: Sender | None = None,
) -> dict[str, Any]:
    spec = resolve_dispatch(target, mock, ref)
    backend = dispatch_backend()
    if sender is None:
        if backend == "token":
            send_with_token(repository, spec)
        elif backend == "gh":
            send_with_gh(repository, spec)
        else:
            raise RuntimeError(
                "Pokretanje nije podešeno. Uloguj se sa `gh auth login` "
                "ili postavi GITHUB_TOKEN sa pravom actions:write."
            )
        via = backend
    else:
        via = sender(spec)

    return {
        "ok": True,
        "repository": repository,
        "ref": spec["ref"],
        "target_mv": spec["target_mv"],
        "mock_mode": spec["mock_mode"] == "true",
        "via": via,
        "actions_url": actions_url(repository),
        "order": spec["order"],
    }


def make_handler(
    repository: str,
    ref: str,
    sender: Sender | None = None,
) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            LOG.info("%s - " + fmt, self.address_string(), *args)

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path == "/":
                self._file(INDEX_PATH, "text/html; charset=utf-8")
                return
            if path == "/api/catalog":
                try:
                    payload = catalog_payload(repository, ref)
                except (OSError, ValueError) as exc:
                    self._json(500, {"ok": False, "error": str(exc)})
                    return
                self._json(200, payload)
                return
            self._json(404, {"ok": False, "error": "Nepoznata putanja"})

        def do_POST(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path != "/api/dispatch":
                self._json(404, {"ok": False, "error": "Nepoznata putanja"})
                return

            origin = self.headers.get("Origin")
            host = self.headers.get("Host")
            if origin and host and origin != f"http://{host}":
                self._json(403, {"ok": False, "error": "Origin nije dozvoljen"})
                return

            try:
                payload = self._read_json()
            except ValueError as exc:
                self._json(400, {"ok": False, "error": str(exc)})
                return

            target = payload.get("target_mv")
            mock = payload.get("mock_mode", True)
            requested_ref = payload.get("ref") or ref
            if not isinstance(requested_ref, str):
                self._json(400, {"ok": False, "error": "ref mora biti string"})
                return

            try:
                result = perform_dispatch(
                    target if isinstance(target, str) else "",
                    mock if isinstance(mock, bool) else mock,
                    requested_ref,
                    repository,
                    sender,
                )
            except ValueError as exc:
                self._json(400, {"ok": False, "error": str(exc)})
                return
            except RuntimeError as exc:
                status = 503 if dispatch_backend() is None and sender is None else 502
                self._json(status, {"ok": False, "error": str(exc)})
                return

            LOG.info(
                "dispatched target=%s mock_mode=%s ref=%s via=%s",
                result["target_mv"],
                result["mock_mode"],
                result["ref"],
                result["via"],
            )
            self._json(200, result)

        def _read_json(self) -> dict[str, Any]:
            length_header = self.headers.get("Content-Length", "0")
            try:
                length = int(length_header)
            except ValueError as exc:
                raise ValueError("Content-Length nije broj") from exc
            if length < 0 or length > MAX_BODY:
                raise ValueError("Telo zahteva je predugačko")
            raw = self.rfile.read(length)
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError("Telo zahteva nije JSON") from exc
            if not isinstance(payload, dict):
                raise ValueError("JSON mora biti objekat")
            return payload

        def _file(self, path: Path, content_type: str) -> None:
            if not path.is_file():
                self._json(500, {"ok": False, "error": f"Nedostaje {path.name}"})
                return
            data = path.read_bytes()
            self._bytes(200, data, content_type)

        def _json(self, status: int, payload: dict[str, Any]) -> None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._bytes(status, data, "application/json; charset=utf-8")

        def _bytes(self, status: int, data: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

    return Handler


def serve(port: int, repository: str, ref: str, sender: Sender | None = None) -> None:
    handler = make_handler(repository, ref, sender)
    httpd = ThreadingHTTPServer(("127.0.0.1", port), handler)
    LOG.info("MV Refresh page: http://127.0.0.1:%s", httpd.server_address[1])
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        LOG.info("stopping")
    finally:
        httpd.server_close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Serve the MV refresh page and dispatch refresh-mv.yml."
    )
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument(
        "--ref",
        default=os.environ.get("GITHUB_REF_NAME", DEFAULT_REF),
        help="Git ref passed to workflow_dispatch (default: main)",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
    )

    try:
        repository = detect_repository()
        normalize_ref(args.ref)
    except ValueError as exc:
        LOG.error("%s", exc)
        return 1

    backend = dispatch_backend()
    if backend is None:
        LOG.info(
            "dispatch nije podešen — stranica radi, Pokreni workflow traži gh ili GITHUB_TOKEN"
        )
    else:
        LOG.info("dispatch preko %s, repo %s, ref %s", backend, repository, args.ref)

    serve(args.port, repository, args.ref)
    return 0


if __name__ == "__main__":
    sys.exit(main())
