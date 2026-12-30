from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from copy import deepcopy
from datetime import UTC, datetime
from typing import Any
from uuid import UUID


def _now() -> datetime:
    return datetime.now(UTC)


def _as_json(value: object) -> Any:
    if value is None:
        return None
    if isinstance(value, str):
        return json.loads(value)
    return value


class FakePostgresPool:
    """In-memory stand-in for asyncpg pool methods used by the ingest store."""

    def __init__(self) -> None:
        self.statements: list[str] = []
        self.repositories: dict[UUID, dict[str, Any]] = {}
        self.ingest_jobs: dict[UUID, dict[str, Any]] = {}
        self.ingest_job_repos: dict[tuple[UUID, UUID], dict[str, Any]] = {}
        self.repo_files: dict[tuple[UUID, str], dict[str, Any]] = {}
        self.repo_sources: dict[tuple[UUID, str], dict[str, Any]] = {}
        self.llm_usage: dict[tuple[str, str, str], int] = {}
        self.today = "today"

    def acquire(self) -> FakePostgresPool:
        return self

    async def __aenter__(self) -> FakePostgresPool:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None

    def transaction(self) -> FakePostgresPool:
        return self

    async def execute(self, sql: str, *args: object) -> str:
        self.statements.append(sql)
        normalized = " ".join(sql.split())
        if normalized.startswith("CREATE TABLE"):
            return "CREATE TABLE"
        if "INSERT INTO ingest_jobs" in normalized:
            job_id, status, payload = args
            now = _now()
            self.ingest_jobs[job_id] = {
                "job_id": job_id,
                "status": status,
                "requested_payload": _as_json(payload),
                "error": None,
                "created_at": now,
                "updated_at": now,
            }
            return "INSERT"
        if "INSERT INTO repositories" in normalized:
            repo_id, name, git_url, branch, status = args
            now = _now()
            self.repositories[repo_id] = {
                "repo_id": repo_id,
                "name": name,
                "git_url": git_url,
                "branch": branch,
                "commit_sha": None,
                "status": status,
                "last_ingested_at": None,
                "error": None,
                "created_at": now,
                "updated_at": now,
            }
            return "INSERT"
        if "INSERT INTO ingest_job_repos" in normalized:
            job_id, repo_id, stage, counts = args
            now = _now()
            self.ingest_job_repos[(job_id, repo_id)] = {
                "job_id": job_id,
                "repo_id": repo_id,
                "stage": stage,
                "counts": _as_json(counts) or {},
                "error": None,
                "created_at": now,
                "updated_at": now,
            }
            return "INSERT"
        if "INSERT INTO repo_files" in normalized:
            repo_id, path, language, content_hash, skipped, skip_reason = args
            self.repo_files[(repo_id, path)] = {
                "repo_id": repo_id,
                "path": path,
                "language": language,
                "content_hash": content_hash,
                "skipped": skipped,
                "skip_reason": skip_reason,
            }
            return "INSERT"
        if "UPDATE repositories" in normalized and "SET name = $2, status = $3" in normalized:
            repo_id, name, status = args
            row = self.repositories[repo_id]
            row["name"] = name
            row["status"] = status
            row["error"] = None
            row["updated_at"] = _now()
            return "UPDATE"
        if "UPDATE repositories" in normalized and "SET status = $2" in normalized:
            repo_id, status, commit_sha, error = args
            row = self.repositories[repo_id]
            row["status"] = status
            if commit_sha is not None:
                row["commit_sha"] = commit_sha
            row["error"] = error
            if status == "ready":
                row["last_ingested_at"] = _now()
            row["updated_at"] = _now()
            return "UPDATE"
        if "UPDATE ingest_job_repos" in normalized:
            job_id, repo_id, stage, counts, error = args
            row = self.ingest_job_repos[(job_id, repo_id)]
            row["stage"] = stage
            if counts is not None:
                row["counts"] = _as_json(counts)
            row["error"] = error
            row["updated_at"] = _now()
            return "UPDATE"
        if "DELETE FROM repo_files" in normalized and "WHERE repo_id = $1" in normalized:
            repo_id = args[0]
            self.repo_files = {
                key: value for key, value in self.repo_files.items() if key[0] != repo_id
            }
            return "DELETE"
        if "DELETE FROM repo_sources" in normalized and "WHERE repo_id = $1" in normalized:
            repo_id = args[0]
            self.repo_sources = {
                key: value for key, value in self.repo_sources.items() if key[0] != repo_id
            }
            return "DELETE"
        if "UPDATE ingest_jobs" in normalized:
            job_id, status, error = args
            row = self.ingest_jobs[job_id]
            row["status"] = status
            row["error"] = error
            row["updated_at"] = _now()
            return "UPDATE"
        raise AssertionError(f"Unhandled SQL in fake pool: {normalized}")

    async def copy_records_to_table(
        self,
        table_name: str,
        *,
        records: Iterable[tuple[Any, ...]],
        columns: Sequence[str],
    ) -> str:
        if table_name != "repo_sources":
            raise AssertionError(f"Unhandled copy in fake pool: {table_name}")
        for record in records:
            row = dict(zip(columns, record, strict=True))
            if any(isinstance(value, str) and "\0" in value for value in row.values()):
                raise ValueError("invalid byte sequence for encoding UTF8: 0x00")
            key = (row["repo_id"], row["path"])
            if row["repo_id"] not in self.repositories or key in self.repo_sources:
                raise ValueError("repo_sources constraint violated")
            self.repo_sources[key] = row
        return "COPY"

    async def fetchval(self, sql: str, *args: Any) -> Any:
        self.statements.append(sql)
        if "INSERT INTO llm_usage" not in sql:
            raise AssertionError(f"Unhandled SQL in fake pool: {' '.join(sql.split())}")
        provider, model, limit = args
        key = (provider, model, self.today)
        used = self.llm_usage.get(key, 0)
        if "GREATEST" in sql:
            self.llm_usage[key] = max(used, limit)
        elif used >= limit:
            return None
        else:
            self.llm_usage[key] = used + 1
        return self.llm_usage[key]

    async def fetchrow(self, sql: str, *args: object) -> dict[str, Any] | None:
        rows = await self.fetch(sql, *args)
        return rows[0] if rows else None

    async def fetch(self, sql: str, *args: object) -> list[dict[str, Any]]:
        self.statements.append(sql)
        normalized = " ".join(sql.split())
        if "FROM repositories" in normalized and "WHERE git_url = $1 AND branch = $2" in normalized:
            git_url, branch = args
            return [
                {"repo_id": row["repo_id"], "status": row["status"]}
                for row in self.repositories.values()
                if row["git_url"] == git_url and row["branch"] == branch
            ]
        if "FROM ingest_jobs" in normalized and "WHERE job_id = $1" in normalized:
            job_id = args[0]
            row = self.ingest_jobs.get(job_id)
            return [deepcopy(row)] if row else []
        if "FROM ingest_jobs" in normalized and "WHERE status = $1" in normalized:
            status = args[0]
            jobs = [row for row in self.ingest_jobs.values() if row["status"] == status]
            jobs.sort(key=lambda row: row["created_at"])
            return [{"job_id": row["job_id"]} for row in jobs]
        if "FROM ingest_job_repos jr" in normalized:
            job_id = args[0]
            rows: list[dict[str, Any]] = []
            for (stored_job_id, repo_id), job_repo in self.ingest_job_repos.items():
                if stored_job_id != job_id:
                    continue
                repo = self.repositories[repo_id]
                rows.append(
                    {
                        "repo_id": repo["repo_id"],
                        "name": repo["name"],
                        "git_url": repo["git_url"],
                        "branch": repo["branch"],
                        "commit_sha": repo["commit_sha"],
                        "status": repo["status"],
                        "last_ingested_at": repo["last_ingested_at"],
                        "error": repo["error"],
                        "stage": job_repo["stage"],
                        "counts": deepcopy(job_repo["counts"]),
                        "job_repo_error": job_repo["error"],
                    }
                )
            rows.sort(key=lambda item: item["git_url"])
            return rows
        if "DELETE FROM repositories" in normalized and "WHERE repo_id = $1" in normalized:
            repo_id = args[0]
            row = self.repositories.pop(repo_id, None)
            if row is None:
                return []
            self.ingest_job_repos = {
                key: value
                for key, value in self.ingest_job_repos.items()
                if key[1] != repo_id
            }
            self.repo_files = {
                key: value for key, value in self.repo_files.items() if key[0] != repo_id
            }
            self.repo_sources = {
                key: value for key, value in self.repo_sources.items() if key[0] != repo_id
            }
            return [{"repo_id": repo_id}]
        if "FROM repo_sources" in normalized and "AND path = $2" in normalized:
            row = self.repo_sources.get((args[0], args[1]))
            return [deepcopy(row)] if row else []
        if "FROM repo_sources" in normalized and "path = ANY($2::text[])" in normalized:
            keys = [(args[0], path) for path in sorted(args[1])]
            return [deepcopy(self.repo_sources[key]) for key in keys if key in self.repo_sources]
        if "FROM repo_sources" in normalized:
            rows = [
                {key: value for key, value in row.items() if key != "content"}
                for (stored_repo_id, _path), row in self.repo_sources.items()
                if stored_repo_id == args[0]
            ]
            rows.sort(key=lambda item: item["path"])
            return rows
        if "FROM repositories" in normalized and "WHERE repo_id = $1" in normalized:
            repo_id = args[0]
            row = self.repositories.get(repo_id)
            return [deepcopy(row)] if row else []
        if "FROM repositories" in normalized and "ORDER BY created_at, git_url" in normalized:
            rows = [deepcopy(row) for row in self.repositories.values()]
            rows.sort(key=lambda item: (item["created_at"], item["git_url"]))
            return rows
        if "FROM repo_files" in normalized:
            repo_id = args[0]
            rows = [
                deepcopy(row)
                for (stored_repo_id, _path), row in self.repo_files.items()
                if stored_repo_id == repo_id
            ]
            rows.sort(key=lambda item: item["path"])
            return rows
        raise AssertionError(f"Unhandled SQL in fake pool: {normalized}")
