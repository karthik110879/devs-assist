"""Delete every ingested repo and start fresh: `python -m scripts.reset_repos`.

Stop the server first. Tables, indexes, evaluation results, and the LLM request count are kept.
"""

import asyncio
import sys

from app.connectors.neo4j import Neo4jConnector
from app.connectors.postgres import PostgresConnector
from app.core.config import get_settings
from app.engine.graph.errors import GraphDeleteError
from app.engine.store.errors import RepoBusy
from app.engine.store.postgres import list_repos
from app.modules.ingest.service import remove_repo_everywhere

DELETE_EMPTY_JOBS = """
    DELETE FROM ingest_jobs AS job
    WHERE NOT EXISTS (SELECT 1 FROM ingest_job_repos WHERE job_id = job.job_id)
"""


async def main() -> int:
    settings = get_settings()
    postgres, neo4j = PostgresConnector(settings), Neo4jConnector(settings)
    try:
        await postgres.connect()
        await neo4j.connect()
        # Without Neo4j the graph would stay behind, so nothing is deleted.
        if postgres.pool is None or neo4j.driver is None:
            print("Postgres and Neo4j must both be configured and reachable.")
            return 1

        repos = await list_repos(postgres.pool)
        if not repos:
            print("There are no repos to delete.")
            return 0
        print("These repos and all their conversations will be deleted:")
        for repo in repos:
            print(f"  {repo['name']} {repo['branch']} ({repo['status']})")
        if input('Type "delete" to go on: ').strip() != "delete":
            print("Nothing was deleted.")
            return 1

        failed = 0
        for repo in repos:
            try:
                await remove_repo_everywhere(
                    postgres.pool,
                    repo["repo_id"],
                    driver=neo4j.driver,
                    database=neo4j.database,
                    workspace_dir=settings.ingest_workspace_dir,
                )
                print(f"Deleted {repo['name']}")
            except (RepoBusy, GraphDeleteError) as error:
                failed += 1
                print(f"Kept {repo['name']}: {error}")
        await postgres.pool.execute(DELETE_EMPTY_JOBS)
        return 1 if failed else 0
    finally:
        await neo4j.close()
        await postgres.close()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
