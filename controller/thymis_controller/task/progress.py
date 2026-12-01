import dataclasses
import re
import statistics
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Mapping, Optional, Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session, load_only, selectinload
from thymis_controller import db_models
from thymis_controller.models.task import TaskProgress, TaskProgressStep

# Progress is built from a fixed sequence of weighted steps per task type.
# Weights are expected shares of the task's wall-clock time. Counters reported
# by nix refine the fraction *within* a step; they never change the step's
# weight, so a task cannot jump backwards when nix discovers more work.


@dataclasses.dataclass(frozen=True)
class StepPlan:
    key: str
    weight: float
    kind: str
    process_indices: tuple[int, ...] = ()
    estimate_seconds: float = 30.0
    child_id: Optional[uuid.UUID] = None


_PROCESS_FIELDS = (
    db_models.TaskProcess.process_index,
    db_models.TaskProcess.process_program,
    db_models.TaskProcess.started_at,
    db_models.TaskProcess.ended_at,
    db_models.TaskProcess.nix_status,
)

# Task type -> ordered weighted steps. Kinds:
#   nix_build   a `nix build`/`nix realise` process
#   nix_copy    a `nix copy` process (byte transfer to the target)
#   flake_update a `nix flake update` process
#   command     an ordinary command (time-estimated)
#   agent_switch waiting for the device agent to activate a configuration
#   children    one step per child task, using the child's own progress
# Calibrated from completed task history across deployed controllers
# (2026-11-30):
#   deploy_device median 67-121s
#   switch runtime median 11-28s
#   switch can be ~11-50% of a deploy depending on the target, so the switch
#   share is learned per device at runtime (see _switch_share_hint).
#   auto-update local work pooled ~6% of the task; flake update ~2s.
#   ssh_command median 2-4s; build_project 35-116s; image build 193-765s.
TASK_STEP_PLANS: dict[str, tuple[StepPlan, ...]] = {
    "deploy_device_task": (
        # Switch time is learned per device at runtime; these are the fallback
        # weights for a controller without history.
        StepPlan("build", 0.68, "nix_build", (0, 2), 120),
        StepPlan("copy", 0.15, "nix_copy", (1,), 30),
        StepPlan("verify", 0.02, "command", (4,), 10),
        StepPlan("switch", 0.15, "agent_switch", (), 15),
    ),
    "deploy_devices_task": (StepPlan("deploy", 1.0, "children"),),
    "reboot_devices_task": (StepPlan("reboot", 1.0, "children"),),
    "auto_update_task": (
        StepPlan("stash", 0.01, "command", (0,), 2),
        StepPlan("update", 0.02, "flake_update", (1,), 2),
        StepPlan("git-add", 0.01, "command", (2,), 1),
        StepPlan("git-commit", 0.01, "command", (3,), 1),
        StepPlan("stash-pop", 0.01, "command", (4,), 1),
        StepPlan("deploy", 0.94, "children"),
    ),
    "build_project_task": (StepPlan("build", 1.0, "nix_build", (0,), 90),),
    "build_device_image_task": (
        StepPlan("image-build", 0.62, "nix_build", (0,), 240),
        StepPlan("image-secrets", 0.04, "command", (), 15),
        StepPlan("image-assemble", 0.34, "command", (1,), 120),
    ),
    "project_flake_update_task": (StepPlan("update", 1.0, "flake_update", (0,), 2),),
    "ssh_command_task": (StepPlan("command", 1.0, "command", (0,), 4),),
}

_DEFAULT_PLAN = (StepPlan("command", 1.0, "command", (0,), 30),)

# Per-device learned switch timing. The switch is the only step whose share of
# a deploy varies by more than an order of magnitude across targets, so it is
# cached from that target's completed tasks instead of being a global weight.
_SWITCH_HINT_CACHE: dict[uuid.UUID, tuple[float, Optional[float], Optional[float]]] = {}
_SWITCH_HINT_TTL_SECONDS = 300.0
_SWITCH_HINT_MISS_TTL_SECONDS = 60.0
_SERVICE_RUNTIME_RE = re.compile(r"Service runtime:\s*([0-9.]+)s")


def _get(obj: Any, key: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _as_utc(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


def _ratio(done: Any, expected: Any) -> Optional[float]:
    done = int(done or 0)
    expected = int(expected or 0)
    if expected > 0:
        return _clamp(done / expected)
    if done > 0:
        return 1.0
    return None


def _time_fraction(
    started_at: Optional[datetime], estimate_seconds: float, now: datetime
) -> float:
    if started_at is None:
        return 0.0
    elapsed = (now - started_at).total_seconds()
    if elapsed <= 0:
        return 0.0
    # A time-estimated step may never claim completion by itself: only a real
    # completion signal (next process starting, task finishing) can do that.
    return _clamp(elapsed / max(estimate_seconds, 1.0), 0.0, 0.97)


def _transfer_fraction(status: Any, directions: Sequence[str]) -> Optional[float]:
    transfer = _get(status, "transfer")
    if transfer is None:
        return None
    for direction in directions:
        part = _get(transfer, direction)
        if part is None:
            continue
        fraction = _ratio(_get(part, "done", 0), _get(part, "expected", 0))
        if fraction is not None:
            return fraction
    return None


def _activity_fraction(status: Any) -> Optional[float]:
    """Fraction of nix's item work, preferring derivations over realised paths.

    ``builds`` counts derivations, ``realise`` counts store paths and
    ``copy_paths`` counts paths copied. Mixing them is only a fallback for
    older stored statuses that predate the per-activity breakdown.
    """
    activities = _get(status, "activities")
    if activities:
        for key in ("builds", "realise", "copy_paths"):
            activity = _get(activities, key)
            if activity is None:
                continue
            fraction = _ratio(_get(activity, "done", 0), _get(activity, "expected", 0))
            if fraction is not None:
                return fraction
    return _ratio(_get(status, "done", 0), _get(status, "expected", 0))


def _build_fraction(
    process: db_models.TaskProcess,
    now: datetime,
    started_at: Optional[datetime],
    estimate_seconds: float,
) -> tuple[float, str]:
    status = process.nix_status
    item = _activity_fraction(status)
    download = _transfer_fraction(status, ("download",))

    parts: list[tuple[float, float]] = []
    if item is not None:
        parts.append((0.65, item))
    if download is not None:
        parts.append((0.35, download))

    if parts:
        total_weight = sum(weight for weight, _ in parts)
        fraction = sum(weight * value for weight, value in parts) / total_weight
        measure = "counters" if item is not None else "transfers"
        return _clamp(fraction), measure

    if process.ended_at is not None:
        return 1.0, "none"
    # While nix evaluates and downloads without reporting item counters, do not
    # let a wall-clock guess race far ahead of the first real measurement.
    return min(0.15, _time_fraction(started_at, estimate_seconds, now)), "estimated"


def _copy_fraction(
    process: db_models.TaskProcess,
    now: datetime,
    started_at: Optional[datetime],
    estimate_seconds: float,
) -> tuple[float, str]:
    status = process.nix_status
    transfer = _transfer_fraction(status, ("upload", "other", "download"))
    if transfer is not None:
        return transfer, "transfers"

    items = _ratio(_get(status, "done", 0), _get(status, "expected", 0))
    if items is not None:
        return items, "counters"

    if process.ended_at is not None:
        return 1.0, "none"
    return min(0.5, _time_fraction(started_at, estimate_seconds, now)), "estimated"


def _flake_update_fraction(
    process: db_models.TaskProcess,
    now: datetime,
    started_at: Optional[datetime],
    estimate_seconds: float,
) -> tuple[float, str]:
    status = process.nix_status
    download = _transfer_fraction(status, ("download", "other"))
    if download is not None:
        return download, "transfers"

    items = _ratio(_get(status, "done", 0), _get(status, "expected", 0))
    if items is not None:
        return items, "counters"

    if process.ended_at is not None:
        return 1.0, "none"
    return min(0.6, _time_fraction(started_at, estimate_seconds, now)), "estimated"


def _process_started_at(
    process: Optional[db_models.TaskProcess], fallback: Optional[datetime]
) -> Optional[datetime]:
    if process is None:
        return fallback
    return _as_utc(process.started_at) or fallback


def _pick_process(
    processes_by_index: dict[int, db_models.TaskProcess],
    indices: tuple[int, ...],
) -> Optional[db_models.TaskProcess]:
    candidates = [
        process
        for index, process in processes_by_index.items()
        if index in indices
        and (
            process.nix_status is not None
            or process.process_program is not None
            or process.started_at is not None
        )
    ]
    if not candidates:
        return None
    # The local-QEMU fallback reuses process index 2 for a second build; the
    # last build is the one whose counters describe the current build.
    return max(
        candidates,
        key=lambda process: (
            _as_utc(process.started_at) or datetime.min.replace(tzinfo=timezone.utc),
            process.process_index,
        ),
    )


def _child_ids(task: db_models.Task) -> list[uuid.UUID]:
    ids: list[uuid.UUID] = []
    for raw in task.children or []:
        try:
            ids.append(uuid.UUID(str(raw)))
        except (ValueError, AttributeError, TypeError):
            continue
    return ids


def _deployment_info_id(task: db_models.Task) -> Optional[uuid.UUID]:
    data = _get(task, "task_submission_data")
    if not isinstance(data, dict):
        return None
    device = data.get("device")
    if not isinstance(device, dict):
        return None
    raw = device.get("deployment_info_id")
    if not raw:
        return None
    try:
        return uuid.UUID(str(raw))
    except (ValueError, TypeError):
        return None


def _switch_share_hint(
    db_session: Session, task: db_models.Task
) -> tuple[Optional[float], Optional[float]]:
    """Learn the switch duration and its share of a deploy for this device.

    The controller already stores the agent switch logs and (after this
    change) process timestamps, so the estimate can use the target's own
    behaviour instead of a global guess. Cached per device; a miss is cached
    briefly so a just-finished task can populate it soon.
    """
    if task.task_type != "deploy_device_task":
        return None, None
    device_id = _deployment_info_id(task)
    if device_id is None:
        return None, None

    now = time.monotonic()
    cached = _SWITCH_HINT_CACHE.get(device_id)
    if cached is not None and cached[0] > now:
        return cached[1], cached[2]

    recent = db_session.scalars(
        select(db_models.Task)
        .where(
            db_models.Task.task_type == "deploy_device_task",
            db_models.Task.state == "completed",
            db_models.Task.id != task.id,
            db_models.Task.task_submission_data["device"][
                "deployment_info_id"
            ].as_string()
            == str(device_id),
        )
        .order_by(db_models.Task.end_time.desc())
        .limit(20)
        .options(
            load_only(
                db_models.Task.id,
                db_models.Task.start_time,
                db_models.Task.end_time,
            ),
            selectinload(db_models.Task.processes).load_only(*_PROCESS_FIELDS),
        )
    ).all()

    shares: list[float] = []
    durations: list[float] = []
    missing_log_ids: list[uuid.UUID] = []
    for previous in recent:
        started = _as_utc(previous.start_time)
        ended = _as_utc(previous.end_time)
        if started is None or ended is None:
            continue
        total = (ended - started).total_seconds()
        if total <= 0:
            continue

        ends = [
            value
            for process in previous.processes
            if process.process_index in (0, 1, 4) and process.ended_at is not None
            for value in [_as_utc(process.ended_at)]
            if value is not None
        ]
        switch_seconds = (ended - max(ends)).total_seconds() if ends else None
        if switch_seconds is None:
            missing_log_ids.append(previous.id)
            continue
        if 0 < switch_seconds < total:
            shares.append(switch_seconds / total)
            durations.append(switch_seconds)

    if missing_log_ids:
        # Older tasks predate process timestamps; their switch runtime is still
        # in the agent output (`Service runtime: 13.4s`).
        log_rows = db_session.execute(
            select(
                db_models.TaskProcess.task_id,
                db_models.TaskProcess.process_stderr,
            ).where(
                db_models.TaskProcess.task_id.in_(missing_log_ids),
                db_models.TaskProcess.process_index == 2,
            )
        ).all()
        logs = {task_id: stderr for task_id, stderr in log_rows if stderr}
        for previous in recent:
            if previous.id not in missing_log_ids:
                continue
            raw = logs.get(previous.id)
            if not raw:
                continue
            text = raw.decode("utf-8", errors="replace")
            matches = [
                float(match.group(1)) for match in _SERVICE_RUNTIME_RE.finditer(text)
            ]
            if not matches:
                continue
            started = _as_utc(previous.start_time)
            ended = _as_utc(previous.end_time)
            if started is None or ended is None:
                continue
            total = (ended - started).total_seconds()
            switch_seconds = max(matches)
            if 0 < switch_seconds < total:
                shares.append(switch_seconds / total)
                durations.append(switch_seconds)

    if shares:
        share = statistics.median(shares)
        seconds = statistics.median(durations)
        # Keep the learned value inside the range where the step list still
        # leaves room for build/copy/verify.
        share = _clamp(share, 0.02, 0.90)
        _SWITCH_HINT_CACHE[device_id] = (
            now + _SWITCH_HINT_TTL_SECONDS,
            share,
            seconds,
        )
        return share, seconds

    _SWITCH_HINT_CACHE[device_id] = (
        now + _SWITCH_HINT_MISS_TTL_SECONDS,
        None,
        None,
    )
    return None, None


def _expand_plan(
    task: db_models.Task,
    child_progress: Mapping[uuid.UUID, Optional[TaskProgress]],
    switch_share: Optional[float] = None,
    switch_seconds: Optional[float] = None,
) -> list[StepPlan]:
    base = TASK_STEP_PLANS.get(task.task_type, _DEFAULT_PLAN)

    if task.task_type == "deploy_device_task":
        if switch_share is not None:
            share = _clamp(switch_share, 0.02, 0.90)
            rest = 1.0 - share
            base = (
                StepPlan("build", rest * 0.80, "nix_build", (0, 2), 120),
                StepPlan("copy", rest * 0.17, "nix_copy", (1,), 30),
                StepPlan("verify", rest * 0.03, "command", (4,), 10),
                StepPlan("switch", share, "agent_switch", (), switch_seconds or 15),
            )
        elif switch_seconds is not None:
            base = tuple(
                dataclasses.replace(spec, estimate_seconds=switch_seconds)
                if spec.key == "switch"
                else spec
                for spec in base
            )

    children = _child_ids(task)
    expanded: list[StepPlan] = []
    for spec in base:
        if spec.kind != "children" or not children:
            expanded.append(spec)
            continue
        weight = spec.weight / len(children)
        for child_id in children:
            expanded.append(
                StepPlan(
                    key=spec.key,
                    weight=weight,
                    kind="child",
                    estimate_seconds=spec.estimate_seconds,
                    child_id=child_id,
                )
            )
    return expanded


def _waiting_for_child(task: db_models.Task) -> bool:
    """True while a completed auto-update has not spawned its deploy child yet."""
    if task.state != "completed" or task.children:
        return False
    if task.task_type != "auto_update_task":
        return False
    data = task.task_submission_data or {}
    return bool(data.get("devices"))


def _compute_steps(
    task: db_models.Task,
    plans: list[StepPlan],
    now: datetime,
    child_progress: Mapping[uuid.UUID, Optional[TaskProgress]],
) -> list[TaskProgressStep]:
    by_index = {process.process_index: process for process in task.processes}
    picked = [
        _pick_process(by_index, spec.process_indices) if spec.process_indices else None
        for spec in plans
    ]
    child_states = [
        child_progress.get(spec.child_id) if spec.child_id else None for spec in plans
    ]

    raw_started: list[bool] = []
    for spec, process, child in zip(plans, picked, child_states, strict=True):
        if spec.kind == "child":
            raw_started.append(child is not None and child.state != "pending")
        elif spec.process_indices:
            raw_started.append(process is not None)
        else:
            raw_started.append(False)

    effective_state = "running" if _waiting_for_child(task) else task.state
    terminal = effective_state in ("completed", "failed")
    steps: list[TaskProgressStep] = []
    previous_done = True
    last_end = _as_utc(task.start_time)
    failed_index: Optional[int] = None

    for index, spec in enumerate(plans):
        process = picked[index]
        child = child_states[index]
        later_started = any(raw_started[index + 1 :])
        process_ended = _as_utc(process.ended_at) if process is not None else None

        if effective_state == "completed":
            completed = True
        elif spec.kind == "child":
            completed = child is not None and child.state in ("completed", "failed")
        elif spec.kind == "agent_switch":
            completed = terminal
        elif not spec.process_indices:
            completed = later_started or terminal
        elif len(spec.process_indices) > 1:
            # A build may retry under another process index (local QEMU
            # fallback); only the next step or the final state completes it.
            completed = later_started or terminal
        else:
            completed = later_started or terminal or process_ended is not None

        started = raw_started[index] or completed or later_started
        if spec.kind in ("agent_switch",) or not spec.process_indices:
            # Virtual steps have no process of their own: they start once every
            # earlier step is done while the task is still running.
            if not spec.process_indices and not started:
                started = previous_done and effective_state == "running"

        if completed:
            state = "completed"
            fraction = 1.0
            measure = "none"
        else:
            if started:
                state = "running"
                if spec.kind == "child":
                    fraction = _clamp((child.percent if child else 0.0) / 100.0)
                    measure = "children"
                elif process is not None:
                    step_start = _process_started_at(process, last_end)
                    if process_ended is not None:
                        # The process is done; the next step just has not been
                        # reported yet. Do not let the bar fall backwards.
                        fraction = 1.0
                        measure = "none"
                    elif spec.kind == "nix_build":
                        fraction, measure = _build_fraction(
                            process, now, step_start, spec.estimate_seconds
                        )
                    elif spec.kind == "nix_copy":
                        fraction, measure = _copy_fraction(
                            process, now, step_start, spec.estimate_seconds
                        )
                    elif spec.kind == "flake_update":
                        fraction, measure = _flake_update_fraction(
                            process, now, step_start, spec.estimate_seconds
                        )
                    else:
                        fraction = _time_fraction(
                            step_start, spec.estimate_seconds, now
                        )
                        measure = "estimated"
                else:
                    fraction = _time_fraction(last_end, spec.estimate_seconds, now)
                    measure = "estimated"
            else:
                state = "pending"
                fraction = 0.0
                measure = "estimated"

        if task.state == "failed" and not completed and failed_index is None:
            failed_index = index

        if spec.kind == "child":
            step_start = child.started_at if child is not None else None
        elif process is not None:
            step_start = _process_started_at(process, last_end)
        else:
            step_start = last_end

        extrapolated = None
        if measure == "estimated":
            extrapolated = {
                "nix_build": 0.15,
                "nix_copy": 0.5,
                "flake_update": 0.6,
            }.get(spec.kind, 0.97)

        steps.append(
            TaskProgressStep(
                key=spec.key,
                weight=spec.weight,
                fraction=round(fraction, 4),
                state=state,
                measure=measure,
                started_at=step_start,
                estimate_seconds=spec.estimate_seconds
                if measure == "estimated"
                else None,
                extrapolate_to=extrapolated,
            )
        )

        previous_done = previous_done and completed
        if process_ended is not None:
            last_end = max(last_end, process_ended) if last_end else process_ended

    if failed_index is not None:
        steps[failed_index] = steps[failed_index].model_copy(update={"state": "failed"})

    total_weight = sum(step.weight for step in steps)
    if total_weight <= 0:
        return steps
    for step in steps:
        step.weight = round(step.weight / total_weight, 6)
    return steps


def estimate_task_progress(
    task: db_models.Task,
    child_progress: Optional[Mapping[uuid.UUID, Optional[TaskProgress]]] = None,
    now: Optional[datetime] = None,
    switch_share: Optional[float] = None,
    switch_seconds: Optional[float] = None,
) -> Optional[TaskProgress]:
    """Return a composite, piecewise-linear progress estimate for ``task``.

    ``child_progress`` maps child task ids to their own estimates. The caller
    is responsible for loading the descendants; a missing child contributes
    zero progress.
    """
    if task.task_type == "run_nixos_vm_task":
        # A VM runs until the user stops it; there is no sensible completion.
        return None

    now = _as_utc(now) or datetime.now(timezone.utc)
    child_progress = child_progress or {}
    effective_state = "running" if _waiting_for_child(task) else task.state
    plans = _expand_plan(
        task, child_progress, switch_share=switch_share, switch_seconds=switch_seconds
    )
    steps = _compute_steps(task, plans, now, child_progress)

    if task.state == "pending" or not steps:
        return TaskProgress(
            percent=0.0,
            step_key=steps[0].key if steps else None,
            step_index=0,
            step_count=len(steps),
            steps=steps,
            state=task.state,
            started_at=_as_utc(task.start_time),
        )

    if effective_state == "completed":
        percent = 100.0
    else:
        percent = 100.0 * sum(step.weight * step.fraction for step in steps)
    percent = _clamp(percent, 0.0, 100.0)

    current_index = next(
        (i for i, step in enumerate(steps) if step.state in ("running", "failed")),
        len(steps),
    )
    current_key = steps[current_index].key if current_index < len(steps) else None

    eta = None
    started = _as_utc(task.start_time)
    if effective_state == "running" and started is not None and percent > 2:
        elapsed = max(0.0, (now - started).total_seconds())
        eta = elapsed * (100.0 - percent) / percent

    return TaskProgress(
        percent=round(percent, 2),
        step_key=current_key,
        step_index=current_index,
        step_count=len(steps),
        steps=steps,
        eta_seconds=round(eta, 1) if eta is not None else None,
        state=effective_state,
        started_at=started,
    )


def _load_descendants(
    db_session: Session, roots: Sequence[db_models.Task]
) -> dict[uuid.UUID, db_models.Task]:
    """Load ``roots`` and all their descendants, keyed by task id.

    Child processes are loaded with only the columns progress needs, so
    streaming stdout/stderr is never read for a progress calculation.
    """
    tasks: dict[uuid.UUID, db_models.Task] = {task.id: task for task in roots}
    # A completed task is 100% regardless of its children, so avoid walking
    # their tree when the task list contains old composite parents.
    frontier: list[db_models.Task] = [
        task for task in roots if task.state != "completed" or _waiting_for_child(task)
    ]

    while frontier:
        wanted: list[uuid.UUID] = []
        for parent in frontier:
            wanted.extend(
                child_id for child_id in _child_ids(parent) if child_id not in tasks
            )
        if not wanted:
            break

        loaded = db_session.scalars(
            select(db_models.Task)
            .where(db_models.Task.id.in_(wanted))
            .options(selectinload(db_models.Task.processes).load_only(*_PROCESS_FIELDS))
        ).all()

        frontier = []
        for child in loaded:
            if child.id in tasks:
                continue
            tasks[child.id] = child
            frontier.append(child)

    return tasks


def progress_for_tasks(
    db_session: Session, roots: Sequence[db_models.Task]
) -> dict[uuid.UUID, Optional[TaskProgress]]:
    tasks = _load_descendants(db_session, roots)
    children_by_parent: dict[uuid.UUID, list[db_models.Task]] = {}
    for parent in tasks.values():
        children = [
            tasks[child_id] for child_id in _child_ids(parent) if child_id in tasks
        ]
        if children:
            children_by_parent[parent.id] = children

    cache: dict[uuid.UUID, Optional[TaskProgress]] = {}

    def compute(task: db_models.Task) -> Optional[TaskProgress]:
        if task.id in cache:
            return cache[task.id]
        child_estimates = {
            child.id: compute(child) for child in children_by_parent.get(task.id, [])
        }
        switch_share = switch_seconds = None
        if task.task_type == "deploy_device_task" and task.state != "completed":
            switch_share, switch_seconds = _switch_share_hint(db_session, task)
        cache[task.id] = estimate_task_progress(
            task,
            child_estimates,
            switch_share=switch_share,
            switch_seconds=switch_seconds,
        )
        return cache[task.id]

    for root in roots:
        compute(root)
    return cache


def progress_for_task(
    db_session: Session, task: db_models.Task
) -> Optional[TaskProgress]:
    return progress_for_tasks(db_session, [task]).get(task.id)
