import datetime
import uuid
from typing import TYPE_CHECKING, Literal, Optional, Union

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    ValidationError,
    field_serializer,
)
from thymis_agent import messages
from thymis_controller.nix.log_parse import (
    NixActivityStatus,
    NixTransferStatus,
    NixTransferSummary,
    ParsedNixProcess,
)

type TaskState = Literal["pending", "running", "completed", "failed"]

if TYPE_CHECKING:
    import thymis_controller.db_models as db_models


class NixProcessStatus(BaseModel):
    done: int
    expected: int
    running: int
    failed: int
    transfer: Optional[NixTransferSummary] = None
    activities: Optional[dict[str, NixActivityStatus]] = None


class TaskProgressStep(BaseModel):
    """One weighted step of a task, with the fraction of that step that is done."""

    key: str
    weight: float = Field(ge=0, le=1)
    fraction: float = Field(ge=0, le=1)
    state: TaskState = "pending"
    # How ``fraction`` was obtained. The UI uses this to keep time-estimated
    # steps moving between task updates without inventing movement for steps
    # backed by real counters.
    measure: Literal[
        "counters", "transfers", "estimated", "children", "none"
    ] = "estimated"
    started_at: Optional[datetime.datetime] = None
    estimate_seconds: Optional[float] = None
    extrapolate_to: Optional[float] = Field(default=None, ge=0, le=1)

    @field_serializer("started_at")
    def _ser_dt(self, dt: datetime.datetime | None) -> str | None:
        return _serialize_datetime(dt)


class TaskProgress(BaseModel):
    """A piecewise-linear progress estimate for a whole task.

    ``percent`` is the weighted sum of the steps below. The step list is kept
    so the UI can extrapolate time-estimated steps and show a breakdown.
    """

    percent: float = Field(ge=0, le=100)
    step_key: Optional[str] = None
    step_index: int = 0
    step_count: int = 0
    steps: list[TaskProgressStep] = []
    eta_seconds: Optional[float] = None
    state: TaskState = "pending"
    started_at: Optional[datetime.datetime] = None

    @field_serializer("started_at")
    def _ser_started_at(self, dt: datetime.datetime | None) -> str | None:
        return _serialize_datetime(dt)


def _serialize_datetime(dt: datetime.datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        # treat stored naive values as UTC
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    else:
        dt = dt.astimezone(datetime.timezone.utc)
    return dt.isoformat().replace("+00:00", "Z")


class TaskProcess(BaseModel):
    process_index: int

    started_at: Optional[datetime.datetime] = None
    ended_at: Optional[datetime.datetime] = None

    process_program: Optional[str]
    process_args: Optional[list[str]]
    process_env: Optional[dict[str, str]]
    process_stdout: Optional[str]
    process_stderr: Optional[str]

    nix_status: Optional[NixProcessStatus]
    nix_errors: Optional[JsonValue]
    nix_files_linked: Optional[int]
    nix_bytes_linked: Optional[int]
    nix_corrupted_paths: Optional[int]
    nix_untrusted_paths: Optional[int]
    nix_error_logs: Optional[JsonValue]
    nix_warning_logs: Optional[JsonValue]
    nix_notice_logs: Optional[JsonValue]
    nix_info_logs: Optional[JsonValue]

    @field_serializer("started_at", "ended_at")
    def _ser_process_dt(self, dt: datetime.datetime | None) -> str | None:
        return _serialize_datetime(dt)

    @classmethod
    def from_orm_task(cls, task_process: "db_models.TaskProcess") -> "TaskProcess":
        return cls(
            process_index=task_process.process_index,
            started_at=task_process.started_at,
            ended_at=task_process.ended_at,
            process_program=task_process.process_program,
            process_args=task_process.process_args,
            process_env=task_process.process_env,
            process_stdout=task_process.process_stdout,
            process_stderr=task_process.process_stderr,
            nix_status=task_process.nix_status,
            nix_errors=task_process.nix_errors,
            nix_files_linked=task_process.nix_files_linked,
            nix_bytes_linked=task_process.nix_bytes_linked,
            nix_corrupted_paths=task_process.nix_corrupted_paths,
            nix_untrusted_paths=task_process.nix_untrusted_paths,
            nix_error_logs=task_process.nix_error_logs,
            nix_warning_logs=task_process.nix_warning_logs,
            nix_notice_logs=task_process.nix_notice_logs,
            nix_info_logs=task_process.nix_info_logs,
        )


class Task(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID  # uuid
    submitted_time: datetime.datetime
    start_time: Optional[datetime.datetime]
    end_time: Optional[datetime.datetime]
    state: TaskState
    exception: Optional[str]
    task_type: str
    task_submission_data: Optional["TaskSubmissionData"] = None
    task_submission_data_raw: Optional[JsonValue]

    parent_task_id: Optional[uuid.UUID] = None
    children: Optional[list[uuid.UUID]] = None

    processes: list[TaskProcess] = []
    progress: Optional[TaskProgress] = None

    @field_serializer("submitted_time", "start_time", "end_time")
    def _ser_dt(self, dt: datetime.datetime | None) -> str | None:
        return _serialize_datetime(dt)

    @classmethod
    def from_orm_task(
        cls, task: "db_models.Task", progress: Optional[TaskProgress] = None
    ) -> "Task":
        try:
            # first check wether TaskSubmissionData is still parseable, if not, return None for task_submission_data
            submission_data = TaskSubmissionDataWrapper(
                inner=task.task_submission_data
            ).inner
            submission_data_raw = None
        except ValidationError:
            submission_data = None
            submission_data_raw = task.task_submission_data
        if progress is None:
            from thymis_controller.task.progress import estimate_task_progress

            progress = estimate_task_progress(task)
        return cls(
            id=task.id,
            submitted_time=task.submitted_time,
            start_time=task.start_time,
            end_time=task.end_time,
            state=task.state,
            exception=task.exception,
            task_type=task.task_type,
            task_submission_data=submission_data,
            task_submission_data_raw=submission_data_raw,
            parent_task_id=task.parent_task_id,
            children=task.children,
            processes=[TaskProcess.from_orm_task(tp) for tp in task.processes],
            progress=progress,
        )


class TaskShort(BaseModel):
    id: uuid.UUID  # uuid
    task_type: str
    state: TaskState
    submitted_time: datetime.datetime
    start_time: Optional[datetime.datetime]
    end_time: Optional[datetime.datetime]
    exception: Optional[str]
    task_submission_data: Optional["TaskSubmissionData"]
    nix_status: Optional[NixProcessStatus]
    progress: Optional[TaskProgress] = None

    @field_serializer("submitted_time", "start_time", "end_time")
    def _ser_dt(self, dt: datetime.datetime | None) -> str | None:
        return _serialize_datetime(dt)

    @classmethod
    def from_orm_task(
        cls, task: "db_models.Task", progress: Optional[TaskProgress] = None
    ) -> "TaskShort":
        try:
            # first check wether TaskSubmissionData is still parseable, if not, return None for task_submission_data
            submission_data = TaskSubmissionDataWrapper(
                inner=task.task_submission_data
            ).inner
        except ValidationError:
            submission_data = None
        if progress is None:
            from thymis_controller.task.progress import estimate_task_progress

            progress = estimate_task_progress(task)
        return cls(
            id=task.id,
            task_type=task.task_type,
            state=task.state,
            submitted_time=task.submitted_time,
            start_time=task.start_time,
            end_time=task.end_time,
            exception=task.exception,
            task_submission_data=submission_data,
            nix_status=next(
                (p.nix_status for p in reversed(task.processes) if p.nix_status), None
            ),
            progress=progress,
        )


# sent from frontend to controller

# none yet

# sent from controller to task runner


class TaskSubmission(BaseModel):
    id: uuid.UUID  # uuid
    data: "TaskSubmissionData" = Field(discriminator="type")

    @classmethod
    def from_orm_task(cls, task: Task) -> "TaskSubmission":
        return cls(id=task.id, data=task.task_submission_data)


TaskSubmissionData = Union[
    "DeployDevicesTaskSubmission",
    "DeployDeviceTaskSubmission",
    "ProjectFlakeUpdateTaskSubmission",
    "BuildProjectTaskSubmission",
    "BuildDeviceImageTaskSubmission",
    "SSHCommandTaskSubmission",
    "RebootDevicesTaskSubmission",
    "RunNixOSVMTaskSubmission",
    "AutoUpdateTaskSubmission",
]


class TaskSubmissionDataWrapper(BaseModel):
    inner: TaskSubmissionData = Field(discriminator="type")


# Whether a device is rebooted once its deploy succeeded: never, only when it
# reports a reboot is required, or always.
RebootPolicy = Literal["never", "if_required", "always"]


class DeployDeviceInformation(BaseModel):
    identifier: str
    source_identifier: str | None = None
    deployment_info_id: uuid.UUID
    deployment_public_key: str
    secrets: list[messages.SecretForDevice] = []


class DeployDevicesTaskSubmission(BaseModel):
    type: Literal["deploy_devices_task"] = "deploy_devices_task"
    devices: list[DeployDeviceInformation]
    project_path: str
    ssh_key_path: str
    known_hosts_path: str
    controller_ssh_pubkey: str
    config_commit: str
    reboot_policy: RebootPolicy = "never"
    parent_task_id: Optional[uuid.UUID] = None


class DeployDeviceTaskSubmission(BaseModel):
    type: Literal["deploy_device_task"] = "deploy_device_task"
    device: DeployDeviceInformation
    project_path: str
    ssh_key_path: str
    known_hosts_path: str
    controller_ssh_pubkey: str
    controller_access_client_endpoint: str
    access_client_token: str
    config_commit: str
    reboot_policy: RebootPolicy = "never"
    parent_task_id: Optional[uuid.UUID] = None


class ProjectFlakeUpdateTaskSubmission(BaseModel):
    type: Literal["project_flake_update_task"] = "project_flake_update_task"
    project_path: str
    nix_access_tokens: str


class BuildProjectTaskSubmission(BaseModel):
    type: Literal["build_project_task"] = "build_project_task"
    project_path: str


class BuildDeviceImageTaskSubmission(BaseModel):
    type: Literal["build_device_image_task"] = "build_device_image_task"
    project_path: str
    configuration_id: str
    config_state: dict
    commit: str
    controller_ssh_pubkey: str
    secrets: list[messages.SecretForDevice] = []


class SSHCommandTaskSubmission(BaseModel):
    type: Literal["ssh_command_task"] = "ssh_command_task"
    controller_access_client_endpoint: str
    deployment_info_id: uuid.UUID
    access_client_token: str
    deployment_public_key: str
    ssh_key_path: str
    target_user: str
    target_port: int
    command: str


class RebootDeviceInformation(BaseModel):
    deployment_info_id: uuid.UUID
    deployment_public_key: str


class RebootDevicesTaskSubmission(BaseModel):
    """Parent task: one ssh_command_task child per device reboots it."""

    type: Literal["reboot_devices_task"] = "reboot_devices_task"
    devices: list[RebootDeviceInformation]
    ssh_key_path: str
    parent_task_id: Optional[uuid.UUID] = None


class RunNixOSVMTaskSubmission(BaseModel):
    type: Literal["run_nixos_vm_task"] = "run_nixos_vm_task"
    configuration_id: str
    project_path: str
    parent_task_id: Optional[uuid.UUID] = None


class AutoUpdateTaskSubmission(BaseModel):
    type: Literal["auto_update_task"] = "auto_update_task"
    project_path: str
    nix_access_tokens: str
    devices: list[DeployDeviceInformation]
    ssh_key_path: str
    known_hosts_path: str
    controller_ssh_pubkey: str
    git_author_name: Optional[str] = None
    git_author_email: Optional[str] = None
    reboot_policy: RebootPolicy = "never"
    parent_task_id: Optional[uuid.UUID] = None


# sent from task runner to controller


class RunnerToControllerTaskUpdate(BaseModel):
    id: uuid.UUID  # uuid of the task
    update: "TaskUpdate" = Field(discriminator="type")


TaskUpdate = Union[
    "TaskPickedUpdate",
    "TaskRejectedUpdate",
    "TaskStdOutErrUpdate",
    "TaskNixStatusUpdate",
    "TaskCompletedUpdate",
    "TaskFailedUpdate",
    "CommandRunUpdate",
    "ImageBuiltUpdate",
    "AgentShouldSwitchToNewConfigurationUpdate",
    "WorkerRequestsSecretsUpdate",
    "AgentShouldReceiveNewSecretsUpdate",
]


class TaskPickedUpdate(BaseModel):
    type: Literal["task_picked"] = "task_picked"


class TaskRejectedUpdate(BaseModel):
    type: Literal["task_rejected"] = "task_rejected"
    reason: str


class TaskStdOutErrUpdate(BaseModel):
    type: Literal["task_stdout_err"] = "task_stdout_err"
    process_index: int
    stdoutb64: str  # base64 encoded
    stderrb64: str  # base64 encoded


class TaskNixStatusUpdate(BaseModel):
    type: Literal["task_nix_status"] = "task_nix_status"
    process_index: int
    status: ParsedNixProcess


class TaskCompletedUpdate(BaseModel):
    type: Literal["task_completed"] = "task_completed"


class TaskFailedUpdate(BaseModel):
    type: Literal["task_failed"] = "task_failed"
    reason: str


class CommandRunUpdate(BaseModel):
    type: Literal["command_run"] = "command_run"
    process_index: int
    args: list[str]
    env: Optional[dict[str, str]] = None
    cwd: Optional[str] = None


class ImageBuiltUpdate(BaseModel):
    type: Literal["image_built"] = "image_built"
    image_format: str
    configuration_id: str
    configuration_commit: str
    token: str


class AgentShouldSwitchToNewConfigurationUpdate(BaseModel):
    type: Literal[
        "agent_should_switch_to_new_configuration"
    ] = "agent_should_switch_to_new_configuration"
    configuration_id: str
    path_to_configuration: str
    deployment_info_id: uuid.UUID
    config_commit: str


class AgentSwitchedToNewConfigurationUpdate(BaseModel):
    type: Literal[
        "agent_switched_to_new_configuration"
    ] = "agent_switched_to_new_configuration"
    success: bool
    reason: Optional[str]


class WorkerRequestsSecretsUpdate(BaseModel):
    type: Literal["worker_requests_secrets"] = "worker_requests_secrets"
    secret_ids: list[uuid.UUID]
    target_recipient_token: str


class AgentShouldReceiveNewSecretsUpdate(BaseModel):
    type: Literal[
        "agent_should_receive_new_secrets"
    ] = "agent_should_receive_new_secrets"
    secrets: list[messages.SecretForDevice]
    target_deployment_info_id: uuid.UUID
    target_recipient_ssh_pubkey: str


# sent from controller to task runner
class ControllerToRunnerTaskUpdate(BaseModel):
    inner: Union[
        "CancelTask",
        "AgentSwitchToNewConfigurationResult",
        "AgentGotNewSecretsResult",
        "SecretsResult",
    ] = Field(discriminator="kind")


class CancelTask(BaseModel):
    kind: Literal["cancel_task"] = "cancel_task"
    id: uuid.UUID


class AgentSwitchToNewConfigurationResult(BaseModel):
    kind: Literal[
        "agent_switch_to_new_configuration_result"
    ] = "agent_switch_to_new_configuration_result"
    success: bool
    stdout: str
    stderr: str


class AgentGotNewSecretsResult(BaseModel):
    kind: Literal["agent_got_new_secrets_result"] = "agent_got_new_secrets_result"
    success: bool


class SecretsResult(BaseModel):
    kind: Literal["secrets_result"] = "secrets_result"
    secrets: dict[uuid.UUID, bytes]


__all__ = [
    "TaskState",
    "Task",
    "NixTransferStatus",
    "NixTransferSummary",
    "NixProcessStatus",
    "NixActivityStatus",
    "TaskProgress",
    "TaskProgressStep",
    "TaskShort",
    "TaskSubmission",
    "TaskSubmissionData",
    "DeployDeviceInformation",
    "DeployDeviceTaskSubmission",
    "DeployDevicesTaskSubmission",
    "ProjectFlakeUpdateTaskSubmission",
    "BuildProjectTaskSubmission",
    "BuildDeviceImageTaskSubmission",
    "SSHCommandTaskSubmission",
    "RebootPolicy",
    "RebootDeviceInformation",
    "RebootDevicesTaskSubmission",
    "AutoUpdateTaskSubmission",
    "RunnerToControllerTaskUpdate",
    "TaskUpdate",
    "TaskPickedUpdate",
    "TaskRejectedUpdate",
    "TaskStdOutErrUpdate",
    "TaskNixStatusUpdate",
    "TaskCompletedUpdate",
    "TaskFailedUpdate",
    "CommandRunUpdate",
    "ImageBuiltUpdate",
    "AgentShouldSwitchToNewConfigurationUpdate",
    "ControllerToRunnerTaskUpdate",
    "CancelTask",
    "AgentSwitchToNewConfigurationResult",
    "WorkerRequestsSecretsUpdate",
    "AgentShouldReceiveNewSecretsUpdate",
    "AgentGotNewSecretsResult",
    "SecretsResult",
]
