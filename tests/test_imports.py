import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PACKAGES = sorted(path.parent.name for path in (ROOT / "app" / "engine").glob("*/__init__.py"))


@pytest.mark.parametrize("package", PACKAGES)
def test_engine_package_can_be_imported_first(package: str) -> None:
    completed = subprocess.run(
        [sys.executable, "-c", f"import app.engine.{package}"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
