import uuid
from datetime import datetime, timedelta, timezone

from thymis_controller import db_models
from thymis_controller.models.task import TaskProgress
from thymis_controller.task.progress import _switch_share_hint, estimate_task_progress

START = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)


def make_task(task_type: str, state: str = "running", children=None, submission=None):
    task = db_models.Task(
        id=uuid.uuid4(),
        task_type=task_type,
        state=state,
        submitted_time=START - timedelta(seconds=5),
        start_time=START,
        end_time=START + timedelta(minutes=10)
        if state in ("completed", "failed")
        else None,
        children=children,
        task_submission_data=submission or {},
    )
    task.processes = []
    return task


def add_process(
    task,
    index: int,
    started_at,
    ended_at=None,
    nix_status=None,
    program="nix",
):
    process = db_models.TaskProcess(
        task_id=task.id,
        process_index=index,
        process_program=program,
        process_args=[],
        started_at=started_at,
        ended_at=ended_at,
        nix_status=nix_status,
    )
    task.processes.append(process)
    return process


def build_status(*, builds=(0, 0), realise=(0, 0), copy_paths=(0, 0), download=None):
    activities = {}
    for key, (done, expected) in (
        ("builds", builds),
        ("realise", realise),
        ("copy_paths", copy_paths),
    ):
        if expected or done:
            activities[key] = {
                "type": 104,
                "done": done,
                "expected": expected,
                "running": 1 if done < expected else 0,
                "failed": 0,
            }
    transfer = {}
    if download is not None:
        done, expected = download
        transfer["download"] = {
            "done": done,
            "expected": expected,
            "running": 1 if done < expected else 0,
            "failed": 0,
        }
    return {
        "done": sum(d for d, _ in (builds, realise, copy_paths)),
        "expected": sum(e for _, e in (builds, realise, copy_paths)),
        "running": 1,
        "failed": 0,
        "activities": activities,
        "transfer": transfer,
    }


def copy_status(*, upload=(0, 0)):
    done, expected = upload
    return {
        "done": 0,
        "expected": 0,
        "running": 0,
        "failed": 0,
        "activities": {},
        "transfer": {
            "upload": {
                "done": done,
                "expected": expected,
                "running": 1 if done < expected else 0,
                "failed": 0,
            }
        },
    }


def test_deploy_build_blends_derivations_and_download_bytes():
    task = make_task("deploy_device_task")
    add_process(
        task,
        0,
        START,
        nix_status=build_status(builds=(5, 10), download=(50, 50)),
    )

    progress = estimate_task_progress(task, now=START + timedelta(seconds=30))

    # Build step: 68% weight * [65% derivations (5/10) + 35% download bytes (50/50)].
    assert progress is not None
    assert abs(progress.percent - 45.9) < 0.1
    assert progress.steps[0].key == "build"
    assert progress.steps[0].measure == "counters"
    assert progress.steps[1].fraction == 0


def test_copy_step_uses_uploaded_bytes_and_keeps_build_complete():
    task = make_task("deploy_device_task")
    add_process(task, 0, START, ended_at=START + timedelta(seconds=50))
    add_process(
        task,
        1,
        START + timedelta(seconds=50),
        nix_status=copy_status(upload=(50, 100)),
    )

    progress = estimate_task_progress(task, now=START + timedelta(seconds=60))

    # Build 68% complete + half of the 15% copy step.
    assert progress is not None
    assert abs(progress.percent - 75.5) < 0.1
    assert progress.steps[0].fraction == 1
    assert progress.steps[1].measure == "transfers"


def test_agent_switch_is_time_estimated_from_previous_process_end():
    task = make_task("deploy_device_task")
    add_process(task, 0, START, ended_at=START + timedelta(seconds=30))
    add_process(
        task, 1, START + timedelta(seconds=30), ended_at=START + timedelta(seconds=40)
    )
    add_process(
        task, 4, START + timedelta(seconds=40), ended_at=START + timedelta(seconds=50)
    )

    progress = estimate_task_progress(task, now=START + timedelta(seconds=60))

    assert progress is not None
    switch = progress.steps[-1]
    assert switch.key == "switch"
    assert switch.state == "running"
    assert switch.measure == "estimated"
    assert abs(switch.fraction - 0.6667) < 0.01
    assert abs(progress.percent - 95.0) < 0.1


def test_composite_deploy_weights_each_device_equally():
    first = uuid.uuid4()
    second = uuid.uuid4()
    task = make_task("deploy_devices_task", children=[str(first), str(second)])
    children = {
        first: TaskProgress(percent=100, state="completed", steps=[]),
        second: TaskProgress(percent=50, state="running", steps=[]),
    }

    progress = estimate_task_progress(task, children, now=START + timedelta(minutes=1))

    assert progress is not None
    assert abs(progress.percent - 75.0) < 0.1
    assert len(progress.steps) == 2
    assert all(step.weight == 0.5 for step in progress.steps)


def test_auto_update_uses_local_commands_then_the_deploy_child():
    child = uuid.uuid4()
    task = make_task("auto_update_task", children=[str(child)])
    for index in range(4):
        add_process(
            task,
            index,
            START + timedelta(seconds=index),
            ended_at=START + timedelta(seconds=index + 1),
        )
    children = {child: TaskProgress(percent=50, state="running", steps=[])}

    progress = estimate_task_progress(
        task, children, now=START + timedelta(seconds=120)
    )

    assert progress is not None
    # All local steps (6%) are done; half of the 94% deploy step remains.
    assert abs(progress.percent - 53.0) < 0.1
    assert progress.steps[-1].measure == "children"


def test_completed_auto_update_waits_for_its_deploy_child():
    task = make_task(
        "auto_update_task",
        state="completed",
        submission={"devices": [{"identifier": "pi"}]},
    )
    for index in range(4):
        add_process(
            task,
            index,
            START + timedelta(seconds=index),
            ended_at=START + timedelta(seconds=index + 1),
        )

    progress = estimate_task_progress(task, {}, now=START + timedelta(seconds=10))

    assert progress is not None
    # It must not flash 100% before the deploy task has been spawned.
    assert 4.0 <= progress.percent <= 6.0
    assert progress.state == "running"


def test_learned_switch_share_reweights_the_final_step():
    task = make_task("deploy_device_task")
    add_process(task, 0, START, ended_at=START + timedelta(seconds=10))
    add_process(
        task, 1, START + timedelta(seconds=10), ended_at=START + timedelta(seconds=20)
    )
    add_process(
        task, 4, START + timedelta(seconds=20), ended_at=START + timedelta(seconds=30)
    )

    progress = estimate_task_progress(
        task,
        now=START + timedelta(seconds=45),
        switch_share=0.5,
        switch_seconds=30,
    )

    assert progress is not None
    weights = {step.key: step.weight for step in progress.steps}
    assert abs(weights["switch"] - 0.5) < 0.001
    assert abs(weights["build"] - 0.4) < 0.001
    assert abs(weights["copy"] - 0.085) < 0.001
    assert abs(weights["verify"] - 0.015) < 0.001
    assert progress.steps[-1].estimate_seconds == 30
    # Build/copy/verify complete (50%), half of the 30s switch (25%).
    assert abs(progress.percent - 75.0) < 0.1


def test_switch_hint_learns_from_old_switch_log(db_session):
    deployment_id = uuid.uuid4()
    for switch_seconds in (20, 30):
        previous = db_models.Task(
            id=uuid.uuid4(),
            task_type="deploy_device_task",
            state="completed",
            submitted_time=START,
            start_time=START,
            end_time=START + timedelta(seconds=100),
            task_submission_data={"device": {"deployment_info_id": str(deployment_id)}},
        )
        previous.processes = [
            db_models.TaskProcess(
                task_id=previous.id,
                process_index=2,
                process_stderr=(
                    f"Running as unit: x\nService runtime: {switch_seconds}.000s\n"
                ).encode(),
            )
        ]
        db_session.add(previous)
    db_session.commit()

    current = make_task(
        "deploy_device_task",
        submission={"device": {"deployment_info_id": str(deployment_id)}},
    )
    share, seconds = _switch_share_hint(db_session, current)

    assert share is not None
    assert abs(share - 0.25) < 0.01
    assert seconds == 25.0


def test_completed_task_is_exactly_full():
    task = make_task("build_project_task", state="completed")
    add_process(task, 0, START, ended_at=START + timedelta(seconds=10))

    progress = estimate_task_progress(task, now=START + timedelta(seconds=11))

    assert progress is not None
    assert progress.percent == 100
    assert all(step.fraction == 1 for step in progress.steps)
