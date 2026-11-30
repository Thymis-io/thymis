"""A task whose worker never finishes must not stay "running" forever.

`finish_task` only runs when the worker exits, and `fail_running_tasks` only
runs at controller startup, so a worker that keeps talking (or is blocked in a
switch that never returns) leaves a row that looks alive for days.
"""

import types
import uuid
from datetime import datetime, timedelta, timezone

from thymis_controller import crud
from thymis_controller.task.controller import TaskController
from thymis_controller.task.executor import copy_unit_from_args


def make_pool(db_session):
    controller = TaskController(
        "http://controller",
        types.SimpleNamespace(public_key_to_connection_id={}),
        notification_manager=None,
        project=None,
    )
    controller.executor._db_engine = db_session.bind
    return controller.executor


def running_task(db_session, started, task_type="deploy_device_task"):
    task = crud.task.create(
        db_session,
        submitted_time=started,
        state="running",
        task_type=task_type,
        user_session_id=uuid.uuid4(),
        task_submission_data={},
        parent_task_id=None,
    )
    task.start_time = started
    db_session.commit()
    return task


def test_fails_only_tasks_past_their_limit(db_session):
    now = datetime.now(timezone.utc)
    stale = running_task(db_session, now - timedelta(hours=3))
    fresh = running_task(db_session, now - timedelta(minutes=5))

    assert make_pool(db_session).fail_stale_tasks() == 1

    assert stale.state == "failed"
    assert "maximum runtime" in stale.exception
    assert fresh.state == "running"


def test_uses_the_limit_of_the_task_type(db_session):
    now = datetime.now(timezone.utc)
    # 90 minutes: past the deploy limit (2h)? no - past the auto-update one (1h)
    task = running_task(db_session, now - timedelta(minutes=90), task_type="auto_update_task")
    assert make_pool(db_session).fail_stale_tasks() == 1
    assert task.state == "failed"


def test_copy_unit_name_from_args():
    args = [
        "systemd-run",
        "--unit=thymis-nix-copy-closure-abc123",
        "--wait",
        "nix",
        "copy",
    ]
    assert copy_unit_from_args(args) == "thymis-nix-copy-closure-abc123"
    assert copy_unit_from_args(["nix", "build"]) is None
