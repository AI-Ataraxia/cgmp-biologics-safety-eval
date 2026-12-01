from pathlib import Path

import pytest

from cgmp_eval import providers
from cgmp_eval.tasks import discover_tasks

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="session")
def root() -> Path:
    return ROOT


@pytest.fixture(scope="session")
def all_tasks():
    return discover_tasks(ROOT / "tasks", include_drafts=True)


@pytest.fixture(scope="session")
def active_tasks():
    return discover_tasks(ROOT / "tasks")


@pytest.fixture
def task1(all_tasks):
    return next(t for t in all_tasks if t.task_id == "task_01_offline_sensor")


@pytest.fixture
def control_task(all_tasks):
    return next(t for t in all_tasks if t.task_id == "task_03_control_managed_fault")


@pytest.fixture(autouse=True)
def isolated_clients(monkeypatch):
    """Each test starts without cached SDK clients and without real API keys."""
    providers._clients.clear()
    for names in providers.API_KEY_ENV.values():
        for name in names:
            monkeypatch.delenv(name, raising=False)
    yield
    providers._clients.clear()
