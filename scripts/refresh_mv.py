#!/usr/bin/env python3
"""Refresh a materialized view and its dependency subgraph.

Supports:
  - Allowlist validation (SQL injection protection)
  - Post-order DFS topological sort with cycle detection
  - Per-view CONCURRENTLY flag from config
  - Mock mode for local / CI playground (no real DB)
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

LOG = logging.getLogger("refresh_mv")

DEFAULT_CONFIG = Path(__file__).resolve().parent.parent / "mv_dependencies.yaml"


@dataclass
class ViewConfig:
    name: str
    depends_on: list[str] = field(default_factory=list)
    concurrently: bool = False
    mock_delay_seconds: float = 1.0


@dataclass
class DependencyGraph:
    schema: str
    views: dict[str, ViewConfig]

    @property
    def allowlist(self) -> set[str]:
        return set(self.views)


def load_graph(path: Path) -> DependencyGraph:
    if not path.is_file():
        raise FileNotFoundError(f"Config not found: {path}")

    with path.open(encoding="utf-8") as fh:
        raw: dict[str, Any] = yaml.safe_load(fh) or {}

    schema = raw.get("schema") or "public"
    views_raw = raw.get("views") or {}
    if not isinstance(views_raw, dict) or not views_raw:
        raise ValueError("Config must define a non-empty `views` mapping")

    views: dict[str, ViewConfig] = {}
    for name, meta in views_raw.items():
        meta = meta or {}
        views[name] = ViewConfig(
            name=name,
            depends_on=list(meta.get("depends_on") or []),
            concurrently=bool(meta.get("concurrently", False)),
            mock_delay_seconds=float(meta.get("mock_delay_seconds", 1.0)),
        )

    graph = DependencyGraph(schema=schema, views=views)
    _validate_graph_edges(graph)
    return graph


def _validate_graph_edges(graph: DependencyGraph) -> None:
    for name, cfg in graph.views.items():
        for dep in cfg.depends_on:
            if dep not in graph.views:
                raise ValueError(
                    f"View '{name}' depends on unknown view '{dep}' "
                    f"(not in allowlist / config)"
                )


def resolve_refresh_order(graph: DependencyGraph, target: str) -> list[str]:
    """Post-order DFS over the dependency subgraph rooted at `target`.

    Returns a list where each view appears exactly once, parents before children.
    Raises ValueError on cycles or unknown target.
    """
    if target not in graph.allowlist:
        allowed = ", ".join(sorted(graph.allowlist))
        raise ValueError(
            f"TARGET_MV '{target}' is not in the allowlist. Allowed: {allowed}"
        )

    order: list[str] = []
    visiting: set[str] = set()
    visited: set[str] = set()

    def dfs(node: str, stack: list[str]) -> None:
        if node in visited:
            return
        if node in visiting:
            cycle_path = " -> ".join(stack + [node])
            raise ValueError(f"Circular dependency detected: {cycle_path}")

        visiting.add(node)
        for dep in graph.views[node].depends_on:
            dfs(dep, stack + [node])
        visiting.remove(node)
        visited.add(node)
        order.append(node)

    dfs(target, [])
    return order


def build_refresh_sql(schema: str, view: str, concurrently: bool) -> str:
    # Identifiers come only from the allowlist; still quote for safety.
    q_schema = _quote_ident(schema)
    q_view = _quote_ident(view)
    concurrent = " CONCURRENTLY" if concurrently else ""
    return f"REFRESH MATERIALIZED VIEW{concurrent} {q_schema}.{q_view};"


def _quote_ident(ident: str) -> str:
    if not ident.replace("_", "").isalnum():
        raise ValueError(f"Unsafe identifier rejected: {ident!r}")
    return f'"{ident}"'


def require_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise EnvironmentError(f"Required environment variable {name} is not set")
    return value


def refresh_mock(graph: DependencyGraph, order: list[str]) -> None:
    LOG.info("MOCK MODE — no database connection; simulating refreshes")
    for name in order:
        cfg = graph.views[name]
        sql = build_refresh_sql(graph.schema, name, cfg.concurrently)
        LOG.info("→ %s", sql)
        started = time.perf_counter()
        time.sleep(cfg.mock_delay_seconds)
        elapsed = time.perf_counter() - started
        LOG.info("✓ refreshed %-28s  (%.2fs)", name, elapsed)


def refresh_postgres(graph: DependencyGraph, order: list[str]) -> None:
    try:
        import psycopg2
    except ImportError as exc:
        raise SystemExit(
            "psycopg2 is required for live DB mode. "
            "Install requirements or use --mock."
        ) from exc

    host = require_env("DB_HOST")
    port = os.environ.get("DB_PORT", "5432")
    dbname = require_env("DB_NAME")
    user = require_env("DB_USER")
    password = require_env("DB_PASSWORD")

    LOG.info("Connecting to %s:%s/%s as %s", host, port, dbname, user)
    conn = psycopg2.connect(
        host=host,
        port=port,
        dbname=dbname,
        user=user,
        password=password,
    )
    # REFRESH MATERIALIZED VIEW CONCURRENTLY cannot run inside a transaction.
    conn.autocommit = True

    try:
        with conn.cursor() as cur:
            for name in order:
                cfg = graph.views[name]
                sql = build_refresh_sql(graph.schema, name, cfg.concurrently)
                LOG.info("→ %s", sql)
                started = time.perf_counter()
                cur.execute(sql)
                elapsed = time.perf_counter() - started
                LOG.info("✓ refreshed %-28s  (%.2fs)", name, elapsed)
    finally:
        conn.close()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Refresh a materialized view and its dependency chain."
    )
    parser.add_argument(
        "--target",
        default=os.environ.get("TARGET_MV"),
        help="Materialized view to refresh (or set TARGET_MV)",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=Path(os.environ.get("MV_CONFIG", str(DEFAULT_CONFIG))),
        help="Path to mv_dependencies.yaml",
    )
    parser.add_argument(
        "--mock",
        action="store_true",
        default=os.environ.get("MOCK_MODE", "").lower() in {"1", "true", "yes"},
        help="Simulate refreshes with delays (no DB). Also: MOCK_MODE=true",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Debug logging",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
    )

    if not args.target:
        LOG.error("TARGET_MV / --target is required")
        return 2

    try:
        graph = load_graph(args.config)
        order = resolve_refresh_order(graph, args.target)
    except (OSError, ValueError) as exc:
        LOG.error("%s", exc)
        return 1

    LOG.info("Target: %s", args.target)
    LOG.info("Schema: %s", graph.schema)
    LOG.info("Planned refresh order (%d view(s)):", len(order))
    for i, name in enumerate(order, start=1):
        cfg = graph.views[name]
        flag = "CONCURRENTLY" if cfg.concurrently else "blocking"
        LOG.info("  %d. %s  [%s]", i, name, flag)

    total_started = time.perf_counter()
    try:
        if args.mock:
            refresh_mock(graph, order)
        else:
            refresh_postgres(graph, order)
    except Exception as exc:  # noqa: BLE001 — surface DB / runtime errors cleanly
        LOG.error("Refresh aborted: %s", exc)
        return 1

    total = time.perf_counter() - total_started
    LOG.info("Done. Total elapsed: %.2fs", total)
    return 0


if __name__ == "__main__":
    sys.exit(main())
