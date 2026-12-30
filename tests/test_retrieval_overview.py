import asyncio
import json

from retrieval_world import World, fixture_files

from app.engine.retrieval.overview import RepoOverview, repo_overview
from app.engine.store.postgres import upsert_repo_file

GEMFILE = """source "https://rubygems.org"
gem 'rails', '~> 7.1'
gem "puma"
# gem "ignored"
group :test do
  gem "rspec-rails", "6.0", require: false
end
"""
PYPROJECT = """[project]
dependencies = ["fastapi>=0.1", "uvicorn[standard]"]
[project.optional-dependencies]
dev = ["pytest==8.0 ; python_version > '3.8'"]
"""


def _overview(files: dict[str, str], directory: str | None = None) -> RepoOverview:
    async def _run() -> RepoOverview:
        world = World()
        repo = await world.add("repo", files)
        await world.add("other", {"zzz/other.go.py": "def other(): other()\n"})
        for path, reason in (
            ("logo.png", "unsupported_language"),
            ("web/icon.png", "unsupported_language"),
            ("Gemfile.lock", "lockfile"),
            ("node_modules", "ignored_dir"),
            ("README.md", "unsupported_language"),
        ):
            await upsert_repo_file(
                world.pool, repo.repo_id, path, skipped=True, skip_reason=reason
            )
        return await repo_overview(
            world.reader, world.pool, world.driver, "neo4j", repo, directory
        )

    return asyncio.run(_run())


def test_rails_overview() -> None:
    overview = _overview({**fixture_files("rails_app"), "Gemfile": GEMFILE, "README.md": "# Hi\n"})

    assert overview.languages[0].language == "ruby"
    assert overview.file_count == sum(item.files for item in overview.languages)
    assert overview.entry_points == ("config/routes.rb",)
    assert dict(overview.directories)["app/models"] == 4
    (gemfile,) = overview.manifests
    assert gemfile.dependencies == {"rails": "~> 7.1", "puma": "", "rspec-rails": "6.0"}
    assert gemfile.frameworks == ("Rails",)
    assert overview.key_symbols[0].links >= overview.key_symbols[-1].links > 0
    assert not any("other" in item.name for item in overview.key_symbols)
    # The README is stored, so it is not listed as skipped.
    assert overview.skipped == {".png": 2, ".lock": 1, "node_modules/": 1}


def test_monorepo_lists_each_manifest_by_path() -> None:
    package = json.dumps({"dependencies": {"react": "^18"}, "devDependencies": {"vite": "5"}})
    files = {
        "api/pyproject.toml": PYPROJECT,
        "api/main.py": "x = 1\n",
        "api/requirements.txt": "# pinned\n-r base.txt\nhttpx==0.27\n",
        "web/package.json": package,
        "web/src/main.tsx": "x();\n",
        "web/broken/package.json": "{",
        "tests/fixture/package.json": package,
    }
    overview = _overview(files)

    manifests = {item.path: item for item in overview.manifests}
    assert list(manifests) == [
        "api/pyproject.toml",
        "api/requirements.txt",
        "web/package.json",
        "web/broken/package.json",
    ]
    assert manifests["api/pyproject.toml"].dependencies == {
        "fastapi": ">=0.1",
        "uvicorn": "",
        "pytest": "==8.0",
    }
    assert manifests["api/requirements.txt"].dependencies == {"httpx": "==0.27"}
    assert manifests["web/package.json"].frameworks == ("React",)
    assert manifests["web/broken/package.json"].dependencies == {}
    assert overview.entry_points == ("api/main.py", "web/src/main.tsx")

    web = _overview(files, "web/")
    assert [item.path for item in web.manifests] == ["web/package.json", "web/broken/package.json"]
    assert dict(web.directories) == {"web/broken": 1, "web/src": 1}
    assert web.skipped == {".png": 1}


def test_empty_repo_has_an_overview() -> None:
    overview = _overview({"a.py": ""})
    assert (overview.file_count, overview.manifests, overview.key_symbols) == (1, (), ())
