import asyncio
import base64
import concurrent.futures
import json
import logging
import multiprocessing
import os
import subprocess
import sys
import threading
import traceback
import uuid
from concurrent.futures import Future, ProcessPoolExecutor
from datetime import datetime, timedelta, timezone
from multiprocessing.connection import Connection, Pipe
from typing import TYPE_CHECKING, assert_never

import sqlalchemy.orm
import thymis_controller.crud as crud
import thymis_controller.crud.task as crud_task
import thymis_controller.db_models as db_models
import thymis_controller.models.task as models_task
from pyrage import ssh
from thymis_agent import messages
from thymis_controller.notifier import Notifier
from thymis_controller.reboot import reboot_targets, should_reboot_after_deploy
from thymis_controller.task.worker import worker_run_task

if TYPE_CHECKING:
    from thymis_controller.task.controller import TaskController

logger = logging.getLogger(__name__)


# A task that runs longer than this is stuck: either its command keeps
# producing output (so the worker's idle timeout never fires) or it is blocked
# in a step that never returns. Its worker is still alive, so `finish_task`
# cannot notice, and the row would stay "running" until the next controller
# restart. Measured worst case: a deploy copies a whole system closure to a
# Raspberry Pi over the relay in ~30 minutes.
TASK_MAX_RUNTIME = {
    "auto_update_task": timedelta(hours=1),
    "deploy_device_task": timedelta(hours=2),
    "deploy_devices_task": timedelta(hours=3),
    "build_project_task": timedelta(hours=3),
    "build_device_image_task": timedelta(hours=3),
    "run_nixos_vm_task": timedelta(hours=3),
}
TASK_MAX_RUNTIME_DEFAULT = timedelta(hours=6)
STALE_TASK_SWEEP_INTERVAL = 300.0


def copy_unit_from_args(args: list[str]) -> str | None:
    """The `systemd-run` unit name of a closure copy, if `args` start one."""
    for arg in args:
        if isinstance(arg, str) and arg.startswith("--unit=thymis-nix-copy-closure-"):
            return arg.split("=", 1)[1]
    return None


def stop_copy_unit(task: db_models.Task) -> None:
    """Stop the copy a failed task left behind; best effort.

    The copy runs in its own `systemd-run` unit, so killing the worker's
    `systemd-run` process would leave it writing to the device.
    """
    for process in task.processes or []:
        try:
            args = json.loads(process.process_args or "[]")
        except (TypeError, ValueError):
            continue
        unit = copy_unit_from_args(args)
        if not unit:
            continue
        try:
            subprocess.run(
                ["systemctl", "stop", unit],
                capture_output=True,
                timeout=60,
                check=False,
            )
            logger.info("Stopped %s left behind by task %s", unit, task.id)
        except Exception as e:
            logger.warning("Could not stop %s of task %s: %s", unit, task.id, e)


class TaskWorkerPoolManager:
    def __init__(self, controller: "TaskController"):
        # forkserver: workers are forked from a clean helper process, so they don't
        # inherit the controller's open file descriptors (e.g. uvicorn client
        # sockets, which would otherwise stay open after the server closes them).
        # Also the default start method from Python 3.14 on.
        self.pool = ProcessPoolExecutor(
            mp_context=multiprocessing.get_context("forkserver")
        )
        self.futures = {}
        self.future_to_id = {}
        self.listen_threads = {}
        self.controller = controller
        self._db_engine = None
        self.on_new_task = Notifier()
        self.on_task_update = Notifier()
        self.on_task_output = Notifier()

    @property
    def db_engine(self):
        if self._db_engine is None:
            raise ValueError("TaskWorkerPoolManager not started")
        return self._db_engine

    def submit(self, task_submission: models_task.TaskSubmission):
        executor_side, worker_side = Pipe()
        try:
            future = self.pool.submit(worker_run_task, task_submission, worker_side)
        except concurrent.futures.process.BrokenProcessPool:
            logger.error("Failed to submit task, process pool is closed")
            import signal

            os.kill(os.getpid(), signal.SIGINT)
            sys.exit(1)
        future.add_done_callback(self.finish_task)
        self.futures[task_submission.id] = (future, executor_side)
        self.future_to_id[future] = task_submission.id
        thread = threading.Thread(
            target=self.listen_child_messages,
            args=(executor_side, task_submission.id),
        )
        thread.start()
        self.listen_threads[task_submission.id] = thread

    async def start(self, db_engine: sqlalchemy.Engine):
        self._db_engine = db_engine

        with (sqlalchemy.orm.Session(bind=self.db_engine) as db_session,):
            amount_running_when_shut_down = crud_task.fail_running_tasks(db_session)
            logger.info(
                "Failed %d tasks that were running when the controller shut down",
                amount_running_when_shut_down,
            )
            pending_tasks = crud_task.get_tasks_with_state(db_session, "pending")
            for task in pending_tasks:
                self.submit(models_task.TaskSubmission.from_orm_task(task))
            logger.info(
                "TaskWorkerPoolManager started, %d pending tasks submitted",
                len(pending_tasks),
            )
            connected_agents = crud.agent_connection.get_all_connected(db_session)
            for connected_agent in connected_agents:
                crud.agent_connection.create(
                    db_session,
                    connection_type="disconnect",
                    deployment_info_id=connected_agent.deployment_info_id,
                )
            logger.info(
                "%d connected agents marked as disconnected",
                len(connected_agents),
            )

        self._stale_task_sweeper = asyncio.create_task(self._sweep_stale_tasks())

    async def _sweep_stale_tasks(self) -> None:
        while True:
            await asyncio.sleep(STALE_TASK_SWEEP_INTERVAL)
            try:
                await asyncio.to_thread(self.fail_stale_tasks)
            except Exception:
                logger.exception("Sweeping stale tasks failed")

    def fail_stale_tasks(self) -> int:
        """Fail tasks that have been running far longer than any real run."""
        with sqlalchemy.orm.Session(bind=self.db_engine) as db_session:
            stale = crud_task.fail_stale_running_tasks(
                db_session, TASK_MAX_RUNTIME, TASK_MAX_RUNTIME_DEFAULT
            )
            for task in stale:
                logger.error(
                    "Task %s (%s) exceeded its maximum runtime, failing it",
                    task.id,
                    task.task_type,
                )
                stop_copy_unit(task)
                self.on_task_update.notify(task)
            return len(stale)

    def stop(self):
        logger.info("Stopping TaskWorkerPoolManager")
        # join all pending futures
        concurrent.futures.wait([future for future, _ in self.futures.values()])
        logger.info("All worker futures finished")
        # close all worker connections
        for _, child_out in self.futures.values():
            child_out.close()
        logger.info("All worker connections closed")
        for thread in self.listen_threads.values():
            thread.join()
        logger.info("All listen threads joined")
        self.pool.shutdown(wait=True)
        logger.info("TaskWorkerPoolManager stopped")

    def cancel_task(self, task_id: uuid.UUID):
        with sqlalchemy.orm.Session(bind=self.db_engine) as db_session:
            task = crud_task.get_task_by_id(db_session, task_id)
            task.add_exception("Task was cancelled")
            db_session.commit()
            self.on_task_update.notify(task)
        try:
            self.send_message_to_task(
                task_id,
                models_task.ControllerToRunnerTaskUpdate(
                    inner=models_task.CancelTask(id=task_id)
                ),
            )
        except OSError as e:
            logger.error("Failed to send message to task %s: %s", task_id, e)

    def send_message_to_task(
        self, task_id: uuid.UUID, message: models_task.ControllerToRunnerTaskUpdate
    ):
        if task_id in self.futures:
            self.futures[task_id][1].send(message)

    def listen_child_messages(self, conn: Connection, task_id: uuid.UUID):
        message = None
        try:
            with sqlalchemy.orm.Session(bind=self.db_engine) as db_session:
                task = crud_task.get_task_by_id(db_session, task_id)
                self.on_new_task.notify(task)

            while True:
                message_avail = conn.poll(0.5)
                if not message_avail:
                    if not task_id in self.futures:
                        logger.info("Task %s no longer in futures", task_id)
                        break
                    if not self.futures[task_id][0].running():
                        logger.error(
                            "Task %s future is not running, no message available, but future is not popped",
                            task_id,
                        )
                    continue
                message = conn.recv()
                try:
                    if not isinstance(
                        message, models_task.RunnerToControllerTaskUpdate
                    ):
                        logger.error(
                            "Received invalid message from worker: %s", message
                        )
                        continue
                    with sqlalchemy.orm.Session(bind=self.db_engine) as db_session:
                        task = crud_task.get_task_by_id(db_session, message.id)
                        if task is None:
                            logger.error(
                                "Received message for unknown task: %s", message
                            )
                            continue
                        # logger.info("Received message from worker: %s", message)
                        match message.update:
                            case models_task.TaskPickedUpdate():
                                task.start_time = datetime.now(timezone.utc)
                                task.state = "running"
                                db_session.commit()
                            case models_task.TaskRejectedUpdate(reason=reason):
                                task.state = "failed"
                                task.add_exception(f"Task rejected: {reason}")
                                task.end_time = datetime.now(timezone.utc)
                                db_session.commit()
                            case models_task.TaskStdOutErrUpdate(
                                stdoutb64=stdoutb64, stderrb64=stderrb64
                            ):
                                process = task.get_process_by_index(
                                    message.update.process_index
                                )
                                if process is None:
                                    process = db_models.TaskProcess(
                                        task_id=task_id,
                                        process_index=message.update.process_index,
                                    )
                                    task.processes.append(process)

                                # initialize stdout and stderr if not already set
                                if process.process_stdout is None:
                                    process.process_stdout = b""
                                if process.process_stderr is None:
                                    process.process_stderr = b""
                                # append new data to stdout and stderr
                                process.process_stdout += base64.b64decode(stdoutb64)
                                process.process_stderr += base64.b64decode(stderrb64)
                                db_session.commit()
                                self.on_task_output.notify(task)
                            case models_task.TaskNixStatusUpdate(status=status):
                                process = task.get_process_by_index(
                                    message.update.process_index
                                )
                                if process is None:
                                    process = db_models.TaskProcess(
                                        task_id=task_id,
                                        process_index=message.update.process_index,
                                    )
                                    task.processes.append(process)
                                process.nix_status = status.model_dump(
                                    include=(
                                        "done",
                                        "expected",
                                        "running",
                                        "failed",
                                        "transfer",
                                    )
                                )
                                process.nix_errors = status.model_dump(
                                    include=("errors")
                                )["errors"]
                                process.nix_error_logs = status.logs_by_level.get(0)
                                process.nix_warning_logs = status.logs_by_level.get(1)
                                process.nix_notice_logs = status.logs_by_level.get(2)
                                process.nix_info_logs = status.logs_by_level.get(3)
                                db_session.commit()
                                self.on_task_output.notify(task)
                            case models_task.TaskCompletedUpdate():
                                # task.state = "completed"
                                if not task.children:
                                    task.state = "completed"
                                    task.end_time = datetime.now(timezone.utc)
                                db_session.commit()
                                conn.close()
                                break
                            case models_task.TaskFailedUpdate(reason=reason):
                                submission_data = task.task_submission_data or {}
                                device = submission_data.get("device", {})
                                deployment_info_id = device.get("deployment_info_id")
                                source_identifier = device.get("source_identifier")
                                if (
                                    task.task_type == "deploy_device_task"
                                    and source_identifier
                                    and deployment_info_id
                                ):
                                    crud.deployment_info.update(
                                        db_session,
                                        uuid.UUID(deployment_info_id),
                                        pending_config_id=None,
                                    )
                                task.state = "failed"
                                task.add_exception(reason)
                                task.end_time = datetime.now(timezone.utc)
                                logger.error("Task %s failed: %s", task_id, reason)
                                db_session.commit()
                                conn.close()
                                break
                            case models_task.CommandRunUpdate():
                                process = db_models.TaskProcess(
                                    task_id=task_id,
                                    process_index=message.update.process_index,
                                    process_program=message.update.args[0],
                                    process_args=message.update.args[1:],
                                    process_env=message.update.env,
                                )
                                task.processes.append(process)
                                db_session.commit()
                            case models_task.ImageBuiltUpdate():
                                crud.agent_token.create(
                                    db_session,
                                    original_disk_config_commit=message.update.configuration_commit,
                                    original_disk_config_id=message.update.configuration_id,
                                    token=message.update.token,
                                )

                                if message.update.image_format == "nixos-vm":
                                    # start a new task to start the VM
                                    if task.task_submission_data is None:
                                        raise ValueError("Task submission data is None")
                                    if "project_path" not in task.task_submission_data:
                                        raise ValueError(
                                            "project_path not in task submission data"
                                        )

                                    new_task_submission = models_task.RunNixOSVMTaskSubmission(
                                        configuration_id=message.update.configuration_id,
                                        parent_task_id=task_id,
                                        project_path=task.task_submission_data[
                                            "project_path"
                                        ],
                                    )
                                    new_task = self.controller.submit(
                                        new_task_submission,
                                        task.user_session_id,
                                        db_session,
                                    )
                                    db_session.commit()
                                else:
                                    self.controller.notification_manager.broadcast_image_built_notification(
                                        task.user_session_id,
                                        message.update.configuration_id,
                                        message.update.image_format,
                                    )
                            case (
                                models_task.AgentShouldSwitchToNewConfigurationUpdate()
                            ):
                                deployment_info = crud.deployment_info.get_by_id(
                                    db_session, message.update.deployment_info_id
                                )
                                relay_con_id = self.controller.network_relay.public_key_to_connection_id[
                                    deployment_info.ssh_public_key
                                ]
                                relay_con = self.controller.network_relay.registered_agent_connections[
                                    relay_con_id
                                ]
                                logger.info(
                                    "Switching agent to new configuration: %s",
                                    message.update.path_to_configuration,
                                )
                                asyncio.run_coroutine_threadsafe(
                                    relay_con.send_text(
                                        messages.RelayToAgentMessage(
                                            inner=messages.RtESwitchToNewConfigMessage(
                                                new_path_to_config=message.update.path_to_configuration,
                                                configuration_id=message.update.configuration_id,
                                                config_commit=message.update.config_commit,
                                                task_id=task_id,
                                            )
                                        ).model_dump_json()
                                    ),
                                    self.controller.network_relay.loop,
                                )
                            case models_task.WorkerRequestsSecretsUpdate():
                                # message.update.secret_ids
                                secrets = self.controller.project.get_processed_secrets(
                                    db_session,
                                    message.update.secret_ids,
                                    message.update.target_recipient_token,
                                )
                                conn.send(
                                    models_task.ControllerToRunnerTaskUpdate(
                                        inner=models_task.SecretsResult(
                                            secrets=secrets,
                                        )
                                    )
                                )
                            case models_task.AgentShouldReceiveNewSecretsUpdate():
                                # message.update.secret_ids
                                secrets = self.controller.project.get_processed_secrets(
                                    db_session,
                                    [s.secret_id for s in message.update.secrets],
                                    ssh.Recipient.from_str(
                                        message.update.target_recipient_ssh_pubkey
                                    ),
                                )
                                # send to agent
                                relay_con_id = self.controller.network_relay.public_key_to_connection_id[
                                    message.update.target_recipient_ssh_pubkey
                                ]
                                relay_con = self.controller.network_relay.registered_agent_connections[
                                    relay_con_id
                                ]
                                asyncio.run_coroutine_threadsafe(
                                    relay_con.send_text(
                                        messages.RelayToAgentMessage(
                                            inner=messages.RtESendSecretsMessage(
                                                secrets={
                                                    k: base64.b64encode(v).decode(
                                                        "utf-8"
                                                    )
                                                    for k, v in secrets.items()
                                                },
                                                secret_infos=message.update.secrets,
                                            )
                                        ).model_dump_json()
                                    ),
                                    self.controller.network_relay.loop,
                                )

                                conn.send(
                                    models_task.ControllerToRunnerTaskUpdate(
                                        inner=models_task.AgentGotNewSecretsResult(
                                            success=True
                                        )
                                    )
                                )

                            case _:
                                assert_never(message.update)
                        db_session.commit()
                        self.on_task_update.notify(task)
                except Exception as e:
                    traceback.print_exc()
                    logger.error("Error processing message from worker: %s", e)
                    db_session.close()
        except EOFError:
            logger.info("Worker connection closed")
        except OSError as e:
            logger.info("Worker connection closed: %s", e)
        if message:
            with sqlalchemy.orm.Session(bind=self.db_engine) as db_session:
                task = crud_task.get_task_by_id(db_session, message.id)
                self.on_task_update.notify(task)
        conn.close()

    def update_composite_task(self, task_id: uuid.UUID):
        with sqlalchemy.orm.Session(bind=self.db_engine) as db_session:
            task = crud_task.get_task_by_id(db_session, task_id)

            if not task.children:
                return

            child_states = crud_task.child_task_states(
                db_session, [uuid.UUID(child) for child in task.children]
            )

            if "pending" in child_states or "running" in child_states:
                return

            # All children are terminal — determine final state
            if "failed" in child_states and task.state != "failed":
                task.state = "failed"
            elif set(["completed"]) == child_states:
                task.state = "completed"

            if not task.end_time:
                task.end_time = datetime.now(timezone.utc)

            db_session.commit()
            self.on_task_update.notify(task)

            # Propagate up to grandparent
            if task.parent_task_id:
                self.update_composite_task(task.parent_task_id)

    def reboot_after_device_deploy(self, db_session, task) -> bool:
        """Reboot a successfully deployed device as its reboot policy asks.

        The reboot is an ssh_command_task child of the deploy_device_task, so
        the device task (and its deploy) only finishes once the reboot was
        sent. Returns whether the child was submitted.
        """
        task_data = models_task.DeployDeviceTaskSubmission.model_validate(
            task.task_submission_data
        )
        deployment_info = crud.deployment_info.get_by_id(
            db_session, task_data.device.deployment_info_id
        )
        if deployment_info is None or not should_reboot_after_deploy(
            task_data.reboot_policy, deployment_info.reboot_required
        ):
            return False
        devices, skipped = reboot_targets(
            db_session, self.controller.network_relay, [deployment_info.id]
        )
        if not devices:
            logger.warning(
                "Not rebooting %s after deploy task %s: %s",
                deployment_info.id,
                task.id,
                skipped[0]["reason"],
            )
            return False

        task.state = "running"
        task.end_time = None
        reboot_task = self.controller.create_reboot_subtask(
            devices[0],
            task_data.ssh_key_path,
            task.id,
            task.user_session_id,
            db_session,
        )
        task.children = [str(reboot_task.id)]
        db_session.commit()
        self.on_task_update.notify(task)
        self.submit(models_task.TaskSubmission.from_orm_task(reboot_task))
        logger.info(
            "Rebooting %s after deploy task %s (%s)",
            deployment_info.id,
            task.id,
            task_data.reboot_policy,
        )
        return True

    def format_nix_error_list(self, errors: list[dict]) -> str:
        return "\n".join([error["msg"] for error in errors if "msg" in error])

    def finish_task(self, future: Future):
        task_id = self.future_to_id[future]
        future, child_out = self.futures.pop(task_id)
        # join listen thread
        logger.info("Task %s worker finished, joining listen thread", task_id)
        self.listen_threads[task_id].join()
        logger.info("Task %s worker finished execution", task_id)
        # if task is still running in the database, mark it as failed due to worker finishing before signalling success
        with sqlalchemy.orm.Session(bind=self.db_engine) as db_session:
            try:
                task = crud_task.get_task_by_id(db_session, task_id)
            except ValueError:
                logger.error(
                    "Task %s not found in DB during finish_task (already deleted?)",
                    task_id,
                )
                return

            if task.children:
                self.update_composite_task(task_id)
            elif task.state == "running" or task.state == "pending":
                task.state = "failed"
                task.end_time = datetime.now(timezone.utc)
                task.add_exception("Worker finished before signalling success")
                db_session.commit()
                self.on_task_update.notify(task)
                logger.info("Task %s marked as failed", task_id)
            elif task.state == "completed" and task.task_type == "deploy_device_task":
                try:
                    self.reboot_after_device_deploy(db_session, task)
                except Exception:
                    logger.exception("Failed to reboot after deploy task %s", task_id)
                    db_session.rollback()

            if task.parent_task_id:
                self.update_composite_task(task.parent_task_id)

                if task.state == "failed":
                    parent_task = crud_task.get_task_by_id(
                        db_session, task.parent_task_id
                    )

                    parent_task.add_exception(f"Child Task {task_id} failed")

                    db_session.commit()
                    self.on_task_update.notify(parent_task)

            logger.info("Task %s finished with state %s", task_id, task.state)

            # If an auto_update_task completed successfully, spawn the deploy child
            if task.state == "completed" and task.task_type == "auto_update_task":
                try:
                    task_data = models_task.AutoUpdateTaskSubmission.model_validate(
                        task.task_submission_data
                    )
                    if task_data.devices:
                        deploy_submission = models_task.DeployDevicesTaskSubmission(
                            devices=task_data.devices,
                            project_path=task_data.project_path,
                            ssh_key_path=task_data.ssh_key_path,
                            known_hosts_path=task_data.known_hosts_path,
                            controller_ssh_pubkey=task_data.controller_ssh_pubkey,
                            config_commit=self.controller.project.repo.head_commit(),
                            parent_task_id=task_id,
                            reboot_policy=task_data.reboot_policy,
                        )
                        # Mark auto_update_task as running again while deploy is pending
                        task.state = "running"
                        task.end_time = None
                        db_session.commit()
                        self.on_task_update.notify(task)

                        deploy_task = self.controller.submit(
                            deploy_submission,
                            task.user_session_id,
                            db_session,
                        )
                        # Register deploy task as a child so update_composite_task
                        # will flip the parent to completed when all deploys finish
                        children = list(task.children or [])
                        children.append(str(deploy_task.id))
                        task.children = children
                        db_session.commit()
                        logger.info(
                            "Spawned deploy_devices_task %s as child of auto_update_task %s",
                            deploy_task.id,
                            task_id,
                        )
                except Exception as e:
                    logger.error(
                        "Failed to spawn deploy after auto_update_task %s: %s",
                        task_id,
                        e,
                    )

            if "RUNNING_IN_PLAYWRIGHT" in os.environ and task.state == "failed":
                logger.error("Task submission data for task %s:", task_id)
                logger.error(task.task_submission_data)
                logger.error("Task error for task %s:", task_id)
                logger.error(task.exception)
                for process in task.processes:
                    logger.error(
                        "Process %d for task %s:", process.process_index, task_id
                    )
                    logger.error("STDOUT for process %d:", process.process_index)
                    if process.process_stdout:
                        logger.error(process.process_stdout.decode("utf-8"))
                    else:
                        logger.error("No stdout")
                    logger.error("STDERR for process %d:", process.process_index)
                    if process.process_stderr:
                        logger.error(process.process_stderr.decode("utf-8"))
                    else:
                        logger.error("No stderr")
                    logger.error("Nix status for process %d:", process.process_index)
                    if process.nix_status:
                        logger.error(process.nix_status)
                    else:
                        logger.error("No nix status")
                    logger.error("Nix errors for process %d:", process.process_index)
                    if process.nix_errors:
                        logger.error(self.format_nix_error_list(process.nix_errors))
                    else:
                        logger.error("No nix errors")
                    logger.error(
                        "Nix error logs for process %d:", process.process_index
                    )
                    logger.error(process.nix_error_logs or "No nix error logs")
                    logger.error(
                        "Nix warning logs for process %d:", process.process_index
                    )
                    logger.error(process.nix_warning_logs or "No nix warning logs")
                    logger.error(
                        "Nix notice logs for process %d:", process.process_index
                    )
                    logger.error(process.nix_notice_logs or "No nix notice logs")
                    logger.error("Nix info logs for process %d:", process.process_index)
                    logger.error(process.nix_info_logs or "No nix info logs")
