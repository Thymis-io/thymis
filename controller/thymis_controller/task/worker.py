import base64
import datetime
import glob
import json
import os
import pathlib
import platform
import queue
import random
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from multiprocessing.connection import Connection
from typing import IO, AnyStr, List, assert_never

import thymis_controller.models.task as models_task
from pydantic import BaseModel
from thymis_agent import messages
from thymis_controller.config import global_settings
from thymis_controller.nix import NIX_CMD, nix_subprocess_env
from thymis_controller.nix.log_parse import NixParser
from thymis_controller.repo import git_commit_cmd


def no_new_privs() -> bool:
    """True if PR_SET_NO_NEW_PRIVS is set: setuid binaries (sudo) can't gain privileges (prctl(2))."""
    try:
        with open("/proc/self/status", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("NoNewPrivs:"):
                    return line.split()[1] == "1"
    except OSError:
        pass
    return False


def access_client_proxy_command(
    endpoint: str, deployment_info_id: uuid.UUID | str
) -> str:
    return (
        f"{sys.executable} -m thymis_controller.access_client "
        f"{endpoint} {deployment_info_id}"
    )


class ProcessList:
    def __init__(self):
        self.processes: list[subprocess.Popen[bytes]] = []
        self.terminated = False
        self._lock = threading.Lock()
        self.msg_queue = queue.Queue()

    def add(self, process: subprocess.Popen[bytes]):
        with self._lock:
            self.processes.append(process)
        if self.terminated:
            process.terminate()

    def terminate_all(self):
        self.terminated = True
        with self._lock:
            for process in self.processes:
                if process.poll() is None:
                    os.killpg(os.getpgid(process.pid), signal.SIGTERM)
                    process.terminate()

    def kill_all(self):
        with self._lock:
            for process in self.processes:
                if process.poll() is None:
                    os.killpg(os.getpgid(process.pid), signal.SIGKILL)
                    process.kill()


def listen_for_executor(conn: Connection, process_list: ProcessList):
    while not conn.closed:
        try:
            if not conn.poll(1):
                continue
            message = conn.recv()
            if not isinstance(message, models_task.ControllerToRunnerTaskUpdate):
                print("Received unexpected message type %s", type(message))
                continue
            match message.inner:
                case models_task.CancelTask():
                    process_list.terminate_all()
                    time.sleep(1)
                    process_list.kill_all()
                case models_task.AgentSwitchToNewConfigurationResult():
                    process_list.msg_queue.put(message)
                case models_task.AgentGotNewSecretsResult():
                    pass
                case models_task.SecretsResult():
                    process_list.msg_queue.put(message)
                case _:
                    print("Received unexpected message %s", message)
                    assert_never(message)
        except EOFError:
            print("Connection closed, EOFError")
            break
        except OSError:
            print("Connection closed, OSError")
            break


def worker_run_task(task: models_task.TaskSubmission, conn: Connection):
    process_list = ProcessList()
    executor_thread = threading.Thread(
        target=listen_for_executor, args=(conn, process_list)
    )
    executor_thread.start()

    if task.data.type not in SUPPORTED_TASK_TYPES:
        reject_task(f"Task type {task.data.type} not supported", task, conn)
        conn.close()
        return
    pick_task(task, conn)
    try:
        SUPPORTED_TASK_TYPES[task.data.type](task, conn, process_list)
    except Exception as e:
        import traceback

        exception_str = traceback.format_exc()
        report_task_finished(task, conn, False, f"Exception: {e}\n{exception_str}")

    conn.close()
    executor_thread.join()


def pick_task(task: models_task.TaskSubmission, conn: Connection):
    conn.send(
        models_task.RunnerToControllerTaskUpdate(
            id=task.id,
            update=models_task.TaskPickedUpdate(),
        )
    )
    print("Task picked")


def reject_task(reason: str, task: models_task.TaskSubmission, conn: Connection):
    conn.send(
        models_task.RunnerToControllerTaskUpdate(
            id=task.id, update=models_task.TaskRejectedUpdate(reason=reason)
        )
    )


def project_flake_update_task(
    task: models_task.TaskSubmission, conn: Connection, process_list: ProcessList
):
    task_data = task.data
    assert task_data.type == "project_flake_update_task"
    repo_path = (pathlib.Path(task_data.project_path) / "repository").resolve()

    # runs `nix flake update` in the project directory
    returncode = run_command(
        task,
        conn,
        process_list,
        [*NIX_CMD, "flake", "update", "--allow-dirty-locks"],
        cwd=repo_path,
        env=nix_subprocess_env(NIX_CONFIG=task_data.nix_access_tokens),
    )
    if returncode == 0:
        report_task_finished(task, conn)
    else:
        report_task_finished(task, conn, False, "Flake update failed")


def build_project_task(
    task: models_task.TaskSubmission, conn: Connection, process_list: ProcessList
):
    task_data = task.data
    assert task_data.type == "build_project_task"
    repo_path = (pathlib.Path(task_data.project_path) / "repository").resolve()

    # runs `nix build` in the project directory
    returncode = run_command(
        task,
        conn,
        process_list,
        [
            *NIX_CMD,
            "build",
            ".#thymis",
            "--out-link",
            # concurrent controllers on one runner must not share a gc root
            str(pathlib.Path(task_data.project_path) / "result-thymis"),
            "--allow-dirty-locks",
        ],
        cwd=repo_path,
    )
    if returncode == 0:
        report_task_finished(task, conn)
    else:
        report_task_finished(task, conn, False, "Build failed")


def deploy_device_task(
    task: models_task.TaskSubmission, conn: Connection, process_list: ProcessList
):
    task_data = task.data
    assert task_data.type == "deploy_device_task"
    repo_path = (pathlib.Path(task_data.project_path) / "repository").resolve()

    # ask for secrets
    conn.send(
        models_task.RunnerToControllerTaskUpdate(
            id=task.id,
            update=models_task.AgentShouldReceiveNewSecretsUpdate(
                secrets=task_data.device.secrets,
                target_deployment_info_id=task_data.device.deployment_info_id,
                target_recipient_ssh_pubkey=task_data.device.deployment_public_key,
            ),
        )
    )

    # first print verison of `nix` and `nix-copy-closure`

    with tempfile.TemporaryDirectory() as tmpdir:
        # write deployment_public_key to tmpfile
        # Use 127.0.0.1 (not "localhost") because Nix's SSHMaster sets
        # fakeSSH=true when host=="localhost", which bypasses SSH entirely and
        # connects to the local nix daemon instead of the remote VM.
        # See: src/libstore/ssh.cc — `fakeSSH(authority.host == "localhost")`
        hostfile_path = f"{tmpdir}/known_hosts"
        with open(hostfile_path, "w", encoding="utf-8") as hostfile:
            hostfile.write(f"127.0.0.1 {task_data.device.deployment_public_key}\n")
            hostfile.write(f"localhost {task_data.device.deployment_public_key}\n")
            hostfile.writelines(
                f"{extra_known_host}\n"
                for extra_known_host in global_settings.EXTRA_KNOWN_HOSTS
            )
            hostfile.flush()
        ssh_config_path = f"{tmpdir}/ssh_config"
        with open(ssh_config_path, "w", encoding="utf-8") as ssh_config:
            ssh_config.write(
                f"Host 127.0.0.1 localhost\n"
                f"   ProxyCommand {access_client_proxy_command(task_data.controller_access_client_endpoint, task_data.device.deployment_info_id)}\n"
            )
        env = nix_subprocess_env(
            NIX_SSHOPTS=f"-i {task_data.ssh_key_path} "
            f"-F {ssh_config_path} "
            f"-o UserKnownHostsFile={hostfile_path} "
            f"-o StrictHostKeyChecking=yes "
            f"-o PasswordAuthentication=no "
            f"-o KbdInteractiveAuthentication=no "
            f"-o ConnectTimeout=10 "
            f"-o BatchMode=yes "
            "-T",
            HTTP_NETWORK_RELAY_SECRET=task_data.access_client_token,
            **(
                {"DBUS_SESSION_BUS_ADDRESS": os.getenv("DBUS_SESSION_BUS_ADDRESS")}
                if "DBUS_SESSION_BUS_ADDRESS" in os.environ
                else {}
            ),
        )
        toplevel_path = f"{tmpdir}/toplevel"
        returncode = run_command(
            task,
            conn,
            process_list,
            [
                *NIX_CMD,
                "build",
                f'git+file:{repo_path}?rev={task_data.config_commit}#nixosConfigurations."{task_data.device.identifier}".config.system.build.toplevel',
                "--out-link",
                toplevel_path,
                "--allow-dirty-locks",
            ],
            env,
            cwd=tmpdir,
            process_index=0,
        )

        if returncode != 0:
            report_task_finished(task, conn, False, "Build failed")
            return

        # resolve the toplevel path
        config_path = str(pathlib.Path(toplevel_path).resolve())

        # Try to find systemd-run for better process isolation
        systemd_run = None
        for path in [
            "systemd-run",
            "/bin/systemd-run",
            "/run/current-system/sw/bin/systemd-run",
        ]:
            if shutil.which(path):
                systemd_run = path
                break

        # DynamicUser= forces no_new_privs, so sudo can't escalate. Force the unprivileged branch below.
        needs_system_sudo = (
            "RUNNING_IN_PLAYWRIGHT" in os.environ
            and "DBUS_SESSION_BUS_ADDRESS" not in os.environ
        )
        if systemd_run and needs_system_sudo and no_new_privs():
            systemd_run = None

        # If systemd-run is available, use it for better process isolation
        if systemd_run:
            sudo = None
            if needs_system_sudo:
                for path in [
                    "sudo",
                    "/bin/sudo",
                    "/run/current-system/sw/bin/sudo",
                ]:
                    if shutil.which(path):
                        sudo = path
                        break

                if sudo is None:
                    report_task_finished(task, conn, False, "sudo not found")
                    return

            returncode = run_command(
                task,
                conn,
                process_list,
                [
                    *([sudo, "-n", "-E"] if needs_system_sudo else []),
                    systemd_run,
                    "-E",
                    "NIX_SSHOPTS",
                    "-E",
                    "HTTP_NETWORK_RELAY_SECRET",
                    "-E",
                    "PATH",
                    *(["--user"] if "DBUS_SESSION_BUS_ADDRESS" in os.environ else []),
                    "--collect",
                    "--no-ask-password",
                    "--pipe",
                    "--quiet",
                    "--service-type=exec",
                    f"--unit=thymis-nix-copy-closure-{random.randbytes(8).hex()}",
                    "--wait",
                    # Resolve nix to an absolute path so systemd-run can find it
                    # without PATH search; systemd on newer Ubuntu/NixOS does not
                    # use the unit's PATH env var to resolve ExecStart.
                    shutil.which(NIX_CMD[0]) or NIX_CMD[0],
                    *NIX_CMD[1:],
                    "copy",
                    "--no-check-sigs",
                    "--to",
                    "ssh-ng://root@127.0.0.1",
                    config_path,
                ],
                env,
                cwd=tmpdir,
                process_index=1,
            )
        else:
            # Fallback to direct nix copy without systemd-run
            returncode = run_command(
                task,
                conn,
                process_list,
                [
                    *NIX_CMD,
                    "copy",
                    "--no-check-sigs",
                    "--to",
                    "ssh-ng://root@127.0.0.1",
                    config_path,
                ],
                env,
                cwd=tmpdir,
                stderr_read_size=1,
                process_index=1,
                idle_timeout=NIX_COPY_IDLE_TIMEOUT,
            )

        if returncode != 0:
            report_task_finished(task, conn, False, "Copy closure failed")
            return

        # `nix copy` writes large files in place, so a power loss while copying
        # can leave a truncated path in the device's store. Nix skips existing
        # paths on the next copy and the switch then dies with `203/EXEC`, which
        # looks like a broken configuration and never recovers by itself. Verify
        # the closure, drop a corrupt path and tell the user to re-run.
        verify_returncode = run_command(
            task,
            conn,
            process_list,
            [
                "ssh",
                "-i",
                task_data.ssh_key_path,
                "-o",
                f"UserKnownHostsFile={hostfile_path}",
                "-o",
                "StrictHostKeyChecking=yes",
                "-o",
                "PasswordAuthentication=no",
                "-o",
                "KbdInteractiveAuthentication=no",
                "-o",
                "ConnectTimeout=10",
                "-o",
                "BatchMode=yes",
                "-o",
                f"ProxyCommand={access_client_proxy_command(task_data.controller_access_client_endpoint, task_data.device.deployment_info_id)}",
                "root@localhost",
                f"/run/current-system/sw/bin/nix-store --verify-path {config_path}",
            ],
            env={
                "PATH": os.getenv("PATH"),
                "HTTP_NETWORK_RELAY_SECRET": task_data.access_client_token,
            },
            cwd=tmpdir,
            process_index=4,
        )
        if verify_returncode != 0:
            # remove the corrupt path so that a re-run of the deploy copies it
            # again instead of skipping it
            run_command(
                task,
                conn,
                process_list,
                [
                    "ssh",
                    "-i",
                    task_data.ssh_key_path,
                    "-o",
                    f"UserKnownHostsFile={hostfile_path}",
                    "-o",
                    "StrictHostKeyChecking=yes",
                    "-o",
                    "PasswordAuthentication=no",
                    "-o",
                    "KbdInteractiveAuthentication=no",
                    "-o",
                    "ConnectTimeout=10",
                    "-o",
                    "BatchMode=yes",
                    "-o",
                    f"ProxyCommand={access_client_proxy_command(task_data.controller_access_client_endpoint, task_data.device.deployment_info_id)}",
                    "root@localhost",
                    f"/run/current-system/sw/bin/nix-store --delete --ignore-liveness {config_path}",
                ],
                env={
                    "PATH": os.getenv("PATH"),
                    "HTTP_NETWORK_RELAY_SECRET": task_data.access_client_token,
                },
                cwd=tmpdir,
                process_index=5,
            )
            report_task_finished(
                task,
                conn,
                False,
                "Copied closure is incomplete on the device (corrupt path removed, re-run the deploy)",
            )
            return

        # send message to agent on device that it should switch to the new configuration
        conn.send(
            models_task.RunnerToControllerTaskUpdate(
                id=task.id,
                update=models_task.AgentShouldSwitchToNewConfigurationUpdate(
                    configuration_id=task_data.device.identifier,
                    deployment_info_id=task_data.device.deployment_info_id,
                    path_to_configuration=config_path,
                    config_commit=task_data.config_commit,
                ),
            )
        )

        # wait for agent to switch to new configuration
        try:
            message = process_list.msg_queue.get(timeout=300)
            if not isinstance(
                message.inner, models_task.AgentSwitchToNewConfigurationResult
            ):
                report_task_finished(task, conn, False, "Unexpected message from agent")
                return
            # write message stdout and stderr to task log
            conn.send(
                models_task.RunnerToControllerTaskUpdate(
                    id=task.id,
                    update=models_task.TaskStdOutErrUpdate(
                        process_index=2,
                        stdoutb64=base64.b64encode(
                            message.inner.stdout.encode("utf-8")
                        ).decode("utf-8"),
                        stderrb64=base64.b64encode(
                            message.inner.stderr.encode("utf-8")
                        ).decode("utf-8"),
                    ),
                )
            )
        except queue.Empty:
            report_task_finished(task, conn, False, "Timeout waiting for agent")
        except Exception as e:
            report_task_finished(task, conn, False, f"Exception: {e}")
        else:
            if message.inner.success:
                report_task_finished(task, conn)
            else:
                report_task_finished(task, conn, False, "Agent failed to switch")


def deploy_devices_task(
    task: models_task.TaskSubmission, conn: Connection, process_list: ProcessList
):
    task_data = task.data
    assert task_data.type == "deploy_devices_task"

    report_task_finished(task, conn, True, "Waiting for child tasks to finish")


def reboot_devices_task(
    task: models_task.TaskSubmission, conn: Connection, process_list: ProcessList
):
    task_data = task.data
    assert task_data.type == "reboot_devices_task"

    report_task_finished(task, conn, True, "Waiting for child tasks to finish")


class SecretsDiskJson(BaseModel):
    secrets: dict[uuid.UUID, str]
    secret_infos: list[messages.SecretForDevice]


def build_device_image_task(
    task: models_task.TaskSubmission, conn: Connection, process_list: ProcessList
):
    task_data = task.data
    assert task_data.type == "build_device_image_task"
    project_path = pathlib.Path(task_data.project_path).resolve()
    repo_path = (pathlib.Path(task_data.project_path) / "repository").resolve()

    device_module = next(
        (
            module
            for module in task_data.config_state.get("modules", [])
            if module.get("type") == "thymis_controller.modules.thymis.ThymisDevice"
        ),
        None,
    )
    if device_module is None:
        report_task_finished(task, conn, False, "Device module not found")
        return
    image_format = device_module.get("settings", {}).get("image_format")
    if image_format is None:
        report_task_finished(task, conn, False, "Image format not found")
        return

    final_image_dest_base = (
        f"{task_data.project_path}/images/{task_data.configuration_id}"
    )
    # create images dir only
    os.makedirs(project_path / "images", exist_ok=True)

    architectures = ["x86_64", "aarch64"]
    architecture = None
    for arch in architectures:
        if arch in platform.machine():
            architecture = arch
            break
    if architecture is None:
        report_task_finished(task, conn, False, "Unsupported build host architecture")
        return

    with tempfile.TemporaryDirectory() as tmpdir:
        # Create subdirectories for organization
        builder_dir = f"{tmpdir}/builder"
        secrets_dir = f"{tmpdir}/secrets"
        os.makedirs(builder_dir, exist_ok=True)
        os.makedirs(secrets_dir, exist_ok=True)

        secrets_builder_dest = (
            f"{builder_dir}/{task_data.configuration_id}.secrets-builder"
        )

        returncode = run_command(
            task,
            conn,
            process_list,
            [
                *NIX_CMD,
                "build",
                f'git+file:{repo_path}?rev={task_data.commit}#nixosConfigurations."{task_data.configuration_id}".config.system.build.thymis-image-with-secrets-builder-{architecture}',
                "--out-link",
                secrets_builder_dest,
                "--allow-dirty-locks",
            ],
            cwd=repo_path,
            process_index=0,
        )

        if returncode != 0:
            report_task_finished(task, conn, False, "Build failed")
            return

        token = f"thymis-{secrets.token_hex(64)}"  # see agent/thymis_agent/storage.py `AGENT_TOKEN_EXPECTED_FORMAT =`

        conn.send(
            models_task.RunnerToControllerTaskUpdate(
                id=task.id,
                update=models_task.WorkerRequestsSecretsUpdate(
                    secret_ids=[secret.secret_id for secret in task_data.secrets],
                    target_recipient_token=token,
                ),
            )
        )
        try:
            message = process_list.msg_queue.get(timeout=300)
            if not isinstance(message.inner, models_task.SecretsResult):
                report_task_finished(
                    task, conn, False, "Unexpected message from controller"
                )
                return
        except queue.Empty:
            report_task_finished(task, conn, False, "Timeout waiting for secrets")
            return
        except Exception as e:
            report_task_finished(task, conn, False, f"Exception: {e}")
            return
        secrets_disk_json = {
            "secrets": {
                k: base64.b64encode(v) for k, v in message.inner.secrets.items()
            },
            "secret_infos": task_data.secrets,
        }
        with open(
            f"{secrets_dir}/thymis-secrets-initial.json", "w", encoding="utf-8"
        ) as f:
            f.write(SecretsDiskJson(**secrets_disk_json).model_dump_json())
        with open(f"{secrets_dir}/thymis-token.txt", "w", encoding="utf-8") as f:
            f.write(token)
        with open(f"{secrets_dir}/thymis-metadata.json", "w", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {
                        "configuration_id": task_data.configuration_id,
                        "configuration_commit": task_data.commit,
                        "datetime": str(datetime.datetime.now()),
                    }
                )
            )
        with open(
            f"{secrets_dir}/thymis-controller-ssh-pubkey.txt", "w", encoding="utf-8"
        ) as f:
            f.write(task_data.controller_ssh_pubkey)

        # delete all old files in final_image_dest_base*
        for file in glob.glob(f"{final_image_dest_base}*"):
            if os.path.isdir(file):
                shutil.rmtree(file)
            else:
                os.remove(file)
        returncode = run_command(
            task,
            conn,
            process_list,
            [secrets_builder_dest, secrets_dir, final_image_dest_base],
            cwd=repo_path,
            process_index=1,
        )
        if returncode != 0:
            report_task_finished(task, conn, False, "Image secrets builder failed")
            return

        conn.send(
            models_task.RunnerToControllerTaskUpdate(
                id=task.id,
                update=models_task.ImageBuiltUpdate(
                    configuration_id=task_data.configuration_id,
                    configuration_commit=task_data.commit,
                    image_format=image_format,
                    token=token,
                ),
            )
        )

    if not glob.glob(f"{final_image_dest_base}*"):
        report_task_finished(
            task, conn, False, "Image build failed, no image found at destination"
        )

    report_task_finished(task, conn)


def run_nixos_vm_task(
    task: models_task.TaskSubmission, conn: Connection, process_list: ProcessList
):
    task_data = task.data
    assert task_data.type == "run_nixos_vm_task"
    project_path = pathlib.Path(task_data.project_path).resolve()

    with tempfile.TemporaryDirectory() as tmpdir:
        returncode = run_command(
            task,
            conn,
            process_list,
            [
                f"{project_path}/images/{task_data.configuration_id}.start-vm",
                "-display",
                "none",
                "-vnc",
                "localhost:0,to=99",
            ],
            cwd=tmpdir,
        )

    if returncode == 0:
        report_task_finished(task, conn)
    else:
        report_task_finished(task, conn, False, "VM run failed")


def ssh_command_task(
    task: models_task.TaskSubmission, conn: Connection, process_list: ProcessList
):
    task_data = task.data
    assert task_data.type == "ssh_command_task"

    with tempfile.TemporaryDirectory() as tmpdir:
        # write deployment_public_key to tmpfile
        hostfile_path = f"{tmpdir}/known_hosts"
        with open(hostfile_path, "w", encoding="utf-8") as hostfile:
            hostfile.write(f"localhost {task_data.deployment_public_key}\n")
            hostfile.flush()

        returncode = run_command(
            task,
            conn,
            process_list,
            [
                "ssh",
                "-i",
                f"{task_data.ssh_key_path}",
                "-o",
                f"UserKnownHostsFile={hostfile.name}",
                "-o",
                "StrictHostKeyChecking=yes",
                "-o",
                "PasswordAuthentication=no",
                "-o",
                "KbdInteractiveAuthentication=no",
                "-o",
                "ConnectTimeout=10",
                "-o",
                "BatchMode=yes",
                "-o",
                f"ProxyCommand={access_client_proxy_command(task_data.controller_access_client_endpoint, task_data.deployment_info_id)}",
                f"{task_data.target_user}@localhost",
                task_data.command,
            ],
            env={
                "PATH": os.getenv("PATH"),
                "HTTP_NETWORK_RELAY_SECRET": task_data.access_client_token,
            },
            cwd=tmpdir,
        )

        if returncode == 0:
            report_task_finished(task, conn)
        else:
            report_task_finished(task, conn, False, "SSH command failed")


def auto_update_task(
    task: models_task.TaskSubmission, conn: Connection, process_list: ProcessList
):
    """
    Auto-update task: stash all changes except flake.lock, run nix flake update,
    commit flake.lock, then signal the controller to spawn a deploy task, and
    finally pop the stash.
    """
    task_data = task.data
    assert task_data.type == "auto_update_task"
    repo_path = (pathlib.Path(task_data.project_path) / "repository").resolve()

    git_env = {
        "PATH": os.getenv("PATH"),
        "GIT_TERMINAL_PROMPT": "0",
        "HOME": os.getenv("HOME"),
    }
    # Remove None values
    git_env = {k: v for k, v in git_env.items() if v is not None}

    stash_created = False

    try:
        # Step 1: stash all changes except flake.lock
        # We use `git stash push -- $(git ls-files --modified --others --exclude-standard | grep -v flake.lock)`
        # to stash everything except flake.lock.
        # First, find files to stash (modified tracked files, excluding flake.lock)
        list_proc = subprocess.run(
            ["git", "diff", "--name-only"],
            cwd=repo_path,
            capture_output=True,
            text=True,
        )
        staged_proc = subprocess.run(
            ["git", "diff", "--cached", "--name-only"],
            cwd=repo_path,
            capture_output=True,
            text=True,
        )
        files_to_stash = [
            f
            for f in (list_proc.stdout.splitlines() + staged_proc.stdout.splitlines())
            if f != "flake.lock"
        ]

        if files_to_stash:
            stash_returncode = run_command(
                task,
                conn,
                process_list,
                ["git", "stash", "push", "--include-untracked", "--", *files_to_stash],
                env=git_env,
                cwd=str(repo_path),
                process_index=0,
            )
            if stash_returncode == 0:
                stash_created = True
            else:
                report_task_finished(task, conn, False, "git stash push failed")
                return

        # Step 2: nix flake update
        flake_update_returncode = run_command(
            task,
            conn,
            process_list,
            [*NIX_CMD, "flake", "update", "--allow-dirty-locks"],
            cwd=str(repo_path),
            env=nix_subprocess_env(NIX_CONFIG=task_data.nix_access_tokens),
            process_index=1,
        )
        if flake_update_returncode != 0:
            report_task_finished(task, conn, False, "nix flake update failed")
            return

        # Step 3: git add flake.lock && git commit
        add_returncode = run_command(
            task,
            conn,
            process_list,
            ["git", "add", "flake.lock"],
            env=git_env,
            cwd=str(repo_path),
            process_index=2,
        )
        if add_returncode != 0:
            report_task_finished(task, conn, False, "git add flake.lock failed")
            return

        author = (
            (task_data.git_author_name, task_data.git_author_email)
            if task_data.git_author_name and task_data.git_author_email
            else None
        )
        commit_returncode = run_command(
            task,
            conn,
            process_list,
            git_commit_cmd("flake.lock: Auto-update", "--allow-empty", author=author),
            env=git_env,
            cwd=str(repo_path),
            process_index=3,
        )
        if commit_returncode != 0:
            report_task_finished(task, conn, False, "git commit failed")
            return

    finally:
        # Step 5 (always): git stash pop if we created a stash
        if stash_created:
            run_command(
                task,
                conn,
                process_list,
                ["git", "stash", "pop"],
                env=git_env,
                cwd=str(repo_path),
                process_index=4,
            )

    # Step 4: signal controller to deploy — done via TaskCompletedUpdate;
    # the controller's task/controller.py spawns deploy_devices_task as a child.
    report_task_finished(task, conn)


SUPPORTED_TASK_TYPES = {
    "project_flake_update_task": project_flake_update_task,
    "build_project_task": build_project_task,
    "deploy_devices_task": deploy_devices_task,
    "deploy_device_task": deploy_device_task,
    "build_device_image_task": build_device_image_task,
    "ssh_command_task": ssh_command_task,
    "reboot_devices_task": reboot_devices_task,
    "run_nixos_vm_task": run_nixos_vm_task,
    "auto_update_task": auto_update_task,
}

# A deploy copies the whole system closure to the device, and nix reports
# progress while it does. If that stops for this long the copy is stuck (a relay
# connection that stopped forwarding, a device that ran out of disk space), and
# the task has to fail instead of keeping a worker busy forever.
NIX_COPY_IDLE_TIMEOUT = 300.0


def run_command(
    task: models_task.TaskSubmission,
    conn: Connection,
    process_list: ProcessList,
    args: List[str],
    env: dict = None,
    cwd: str = None,
    input: AnyStr = None,
    stderr_read_size: int = 1024,
    process_index: int = 0,
    idle_timeout: float | None = None,
):
    if process_list.terminated:
        return -1

    env_without_none = {k: v for k, v in env.items() if v is not None} if env else None

    conn.send(
        models_task.RunnerToControllerTaskUpdate(
            id=task.id,
            update=models_task.CommandRunUpdate(
                process_index=process_index,
                args=args,
                env=env_without_none,
                cwd=str(cwd),
            ),
        )
    )

    proc = subprocess.Popen(
        args,
        env=env_without_none,
        cwd=cwd,
        stdin=(subprocess.PIPE if input else None),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,  # Creates new process group to isolate children
    )

    process_list.add(proc)

    buffer_lock = threading.Lock()
    stdout_buffer = bytearray()
    stderr_buffer = bytearray()
    # When the command last produced output; `idle_timeout` watches this.
    last_output = time.monotonic()

    def mark_output():
        nonlocal last_output
        last_output = time.monotonic()

    stdout_thread = threading.Thread(
        target=stream_to_buffer,
        args=(proc.stdout, stdout_buffer, buffer_lock),
        kwargs={"on_data": mark_output},
    )
    stderr_thread = threading.Thread(
        target=stream_to_buffer,
        args=(proc.stderr, stderr_buffer, buffer_lock),
        kwargs={"read_size": stderr_read_size, "on_data": mark_output},
    )

    nix_parser = NixParser()

    # another thread for regularly sending updates to the controller (every second?)
    # this thread should also clear the buffers after sending
    def flush_buffers():
        nonlocal stdout_buffer
        nonlocal stderr_buffer
        if stdout_buffer or stderr_buffer:
            with buffer_lock:
                stdout = stdout_buffer.copy()
                stdout_buffer.clear()
                if proc.poll() is None:
                    stderr = nix_parser.take_complete_lines(stderr_buffer)
                else:
                    stderr = stderr_buffer.copy()
                    stderr_buffer.clear()

            has_processed_nix_lines = nix_parser.process_buffer(stderr)
            if has_processed_nix_lines:
                conn.send(
                    models_task.RunnerToControllerTaskUpdate(
                        id=task.id,
                        update=models_task.TaskNixStatusUpdate(
                            process_index=process_index, status=nix_parser.get_model()
                        ),
                    )
                )
            if stdout or stderr:
                conn.send(
                    models_task.RunnerToControllerTaskUpdate(
                        id=task.id,
                        update=models_task.TaskStdOutErrUpdate(
                            process_index=process_index,
                            stdoutb64=base64.b64encode(stdout).decode("utf-8"),
                            stderrb64=base64.b64encode(stderr).decode("utf-8"),
                        ),
                    )
                )

    def send_update():
        while stdout_buffer or stderr_buffer or (proc.poll() is None):
            flush_buffers()
            time.sleep(0.5)

    update_thread = threading.Thread(target=send_update)

    stdout_thread.start()
    stderr_thread.start()
    update_thread.start()

    if input:
        proc.stdin.write(input)
        proc.stdin.close()

    idle_expired = False
    if idle_timeout is None:
        proc.wait()
    else:
        # A command that stops producing output would otherwise block the task
        # forever: the worker never finishes, so the task stays "running" and
        # keeps its worker slot until the controller is restarted. A `nix copy`
        # over a relay connection that stopped forwarding looks like that
        # (observed: deploy tasks still "running" 8 days later, their processes
        # long gone, and copies that sat at the same byte count for 30 minutes).
        while proc.poll() is None:
            if time.monotonic() - last_output > idle_timeout:
                print(
                    f"No output from '{' '.join(args)}' for {idle_timeout:.0f}s, killing it",
                    flush=True,
                )
                idle_expired = True
                break
            time.sleep(0.5)

    # Kill the entire process group to ensure SSH and any child processes are cleaned up
    # This closes any lingering pipes that might be keeping stderr open
    try:
        pgid = os.getpgid(proc.pid)
        os.killpg(pgid, signal.SIGTERM)
        # Give processes a moment to terminate gracefully
        time.sleep(0.1)
    except ProcessLookupError:
        pass
    except Exception:
        pass

    stdout_thread.join(0.5)
    stderr_thread.join(0.5)
    update_thread.join(1.5)

    # Do a final flush to capture any remaining data
    with buffer_lock:
        if stdout_buffer or stderr_buffer:
            flush_buffers()

    if idle_expired:
        raise RuntimeError(
            f"No output from the command for {idle_timeout:.0f}s, killed it"
        )
    # if anything is still alive, don't fail - the data has been captured
    if proc.poll() is None:
        raise RuntimeError("Process did not stop properly")
    # complain about still living threads
    if stdout_thread.is_alive() or stderr_thread.is_alive() or update_thread.is_alive():
        print("Warning: One of the IO threads is still alive after process termination")
        print(f"stdout_thread alive: {stdout_thread.is_alive()}")
        print(f"stderr_thread alive: {stderr_thread.is_alive()}")
        print(f"update_thread alive: {update_thread.is_alive()}")

    return proc.returncode


def report_task_finished(task, conn, success=True, reason=None):
    if success:
        conn.send(
            models_task.RunnerToControllerTaskUpdate(
                id=task.id,
                update=models_task.TaskCompletedUpdate(),
            )
        )
    else:
        conn.send(
            models_task.RunnerToControllerTaskUpdate(
                id=task.id,
                update=models_task.TaskFailedUpdate(reason=reason),
            )
        )


def stream_to_buffer(
    stream: IO[bytes],
    buffer: bytearray,
    lock: threading.Lock,
    read_size=1024,
    on_data=None,
):
    while True:
        data = stream.read(read_size)
        if not data:
            break
        if on_data is not None:
            on_data()
        with lock:
            buffer += data
    stream.close()
