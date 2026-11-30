from typing import TYPE_CHECKING, List, Optional

from sqlalchemy import (
    JSON,
    BigInteger,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    LargeBinary,
    String,
    Text,
    Uuid,
)
from sqlalchemy.orm import Mapped, relationship
from thymis_controller.database.base import Base

if TYPE_CHECKING:
    from thymis_controller.db_models.agent_token import AccessClientToken


class TaskProcess(Base):
    __tablename__ = "task_processes"

    task_id = Column(Uuid(as_uuid=True), ForeignKey("tasks.id"), primary_key=True)
    process_index = Column(Integer, primary_key=True)

    # When the process was started and when the controller saw it finish. Used
    # to give the progress estimator a real time base for steps that do not
    # report counters of their own (agent switch, image assembly, ...).
    started_at = Column(DateTime, nullable=True)
    ended_at = Column(DateTime, nullable=True)

    # Unified Process Fields
    process_program = Column(String(255), nullable=True)
    process_args = Column(JSON, nullable=True)
    process_env = Column(JSON, nullable=True)
    process_stdout = Column(LargeBinary, nullable=True)
    process_stderr = Column(LargeBinary, nullable=True)

    # Nix-Specific Extensions
    nix_status = Column(JSON, nullable=True)
    nix_errors = Column(JSON, nullable=True)
    nix_files_linked = Column(Integer, nullable=True)
    nix_bytes_linked = Column(BigInteger, nullable=True)
    nix_corrupted_paths = Column(Integer, nullable=True)
    nix_untrusted_paths = Column(Integer, nullable=True)
    nix_error_logs = Column(JSON, nullable=True)
    nix_warning_logs = Column(JSON, nullable=True)
    nix_notice_logs = Column(JSON, nullable=True)
    nix_info_logs = Column(JSON, nullable=True)

    task = relationship("Task", back_populates="processes")


class Task(Base):
    __tablename__ = "tasks"

    id = Column(Uuid(as_uuid=True), primary_key=True, index=True)
    submitted_time = Column(DateTime, nullable=False)
    start_time = Column(DateTime, nullable=True)
    end_time = Column(DateTime, nullable=True)
    state = Column(String(50), nullable=False)
    exception = Column(Text, nullable=True)
    task_type = Column(String(50), nullable=False)
    user_session_id = Column(
        Uuid(as_uuid=True), ForeignKey("sessions.id"), nullable=True
    )
    task_submission_data = Column(JSON, nullable=True)  # New field for submission data

    # Composite Task Fields
    parent_task_id = Column(Uuid(as_uuid=True), ForeignKey("tasks.id"), nullable=True)
    children = Column(JSON, nullable=True)

    access_client_tokens: Mapped[List["AccessClientToken"]] = relationship(
        back_populates="deploy_device_task"
    )

    processes: Mapped[List["TaskProcess"]] = relationship(
        "TaskProcess", order_by="TaskProcess.process_index"
    )

    def add_exception(self, exception: str):
        if self.exception is None:
            self.exception = exception
        else:
            self.exception += "\n" + exception

    def get_process_by_index(self, process_index: int) -> Optional[TaskProcess]:
        for process in self.processes:
            if process.process_index == process_index:
                return process
        return None
