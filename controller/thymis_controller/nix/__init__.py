import json
import logging
import os
import pathlib
import re
import subprocess
from typing import TYPE_CHECKING

from thymis_controller.models.external_repo import (
    FlakeReference,
    GitFlakeReference,
    GithubFlakeReference,
    GitlabFlakeReference,
)
from thymis_controller.nix.flake_reference import parse_flake_reference

from .log_parse import NixParser

if TYPE_CHECKING:
    from thymis_controller.models.secrets import SecretShort

logger = logging.getLogger(__name__)

_BUILDER_UNAVAILABLE_MARKERS = (
    "cannot connect to",
    "Failed to find a machine for remote build",
    "Connection refused",
    "No route to host",
    "Connection timed out",
    "Failed to start any build",
    "Host key verification failed",
    "Permission denied (publickey)",
)


def builder_unavailable(stderr: bytes | bytearray | str) -> bool:
    """True when a nix build failed because the remote builder was unreachable."""
    # The deploy path accumulates stderr in a bytearray (run_command's
    # stderr_sink), which is not a `bytes` instance but does not support
    # `str in ...` either — without the conversion the check raises
    # TypeError instead of falling back, failing the whole task.
    if isinstance(stderr, (bytes, bytearray)):
        stderr = stderr.decode("utf-8", "replace")
    return any(marker in stderr for marker in _BUILDER_UNAVAILABLE_MARKERS)


def nix_subprocess_env(**extra: str) -> dict[str, str]:
    env: dict[str, str] = {
        "PATH": os.getenv("PATH"),
        "NIX_SSHOPTS": NIX_SSHOPTS,
        "GIT_TERMINAL_PROMPT": "0",
    }
    if home := os.getenv("HOME"):
        env["HOME"] = home
    env.update(extra)
    return env


def get_input_out_paths(flake_path, input_names) -> dict[str, str] | None:
    """
    Resolve the out paths of several flake inputs with a single `nix eval`.

    Every nix invocation re-evaluates the flake and re-hashes `path:` inputs,
    so resolving all inputs in one process is much faster than one call per
    input. Returns None if the evaluation fails (e.g. one input is broken);
    callers should then fall back to `get_input_out_path` per input to get
    per-input error messages.
    """
    if not input_names:
        return {}
    wanted = json.dumps(json.dumps(dict.fromkeys(input_names)))
    cmd = NIX_CMD + [
        "eval",
        f"{flake_path}#inputs",
        "--json",
        "--allow-dirty-locks",
        "--refresh",
        "--apply",
        "inputs: builtins.mapAttrs (_: i: i.outPath) "
        f"(builtins.intersectAttrs (builtins.fromJSON {wanted}) inputs)",
    ]
    try:
        result = subprocess.run(
            cmd,
            check=True,
            capture_output=True,
            cwd=flake_path,
            env=nix_subprocess_env(),
        )
    except subprocess.CalledProcessError as e:
        nix_parser = NixParser()
        nix_parser.process_buffer(bytearray(e.stderr))
        logger.warning(
            "Batch resolution of flake inputs failed, falling back to per-input resolution: %s",
            nix_parser.msg_output,
        )
        return None
    return json.loads(result.stdout)


def get_input_out_path(flake_path, input_name):
    cmd = NIX_CMD + [
        "build",
        f"{flake_path}#inputs.{input_name}.outPath",
        "--no-link",
        "--print-out-paths",
        "--allow-dirty-locks",
        "--refresh",
    ]

    try:
        result = subprocess.run(
            cmd,
            check=True,
            capture_output=True,
            cwd=flake_path,
            env=nix_subprocess_env(),
        )
    except subprocess.CalledProcessError as e:
        nix_parser = NixParser()
        nix_parser.process_buffer(bytearray(e.stderr))
        logger.error(
            "Command failed: %s with exit code %s: %s",
            e.cmd,
            e.returncode,
            nix_parser.msg_output,
        )
        return None, nix_parser.msg_output

    out_paths = set(result.stdout.decode().split())
    if len(out_paths) != 1:
        msg = f"Expected exactly one out path for input {input_name}, got {sorted(out_paths)}"
        logger.error(msg)
        return None, msg
    return out_paths.pop(), None


def get_build_output(flake_path, identifier):
    cmd = NIX_CMD + [
        "build",
        f"{flake_path}#nixosConfigurations.{identifier}.config.system.build.toplevel",
        "--json",
        "--allow-dirty-locks",
    ]

    try:
        result = subprocess.run(cmd, check=True, cwd=flake_path, capture_output=True)
    except subprocess.CalledProcessError as e:
        nix_parser = NixParser()
        nix_parser.process_buffer(bytearray(e.stderr))
        logger.error(
            "Command failed: %s with exit code %s: %s",
            e.cmd,
            e.returncode,
            nix_parser.msg_output,
        )
        if not builder_unavailable(e.stderr):
            return None
        logger.warning("Remote aarch64 builder unavailable; building locally")
        local_cmd = cmd + ["--max-jobs", "2", "--cores", "1"]
        try:
            result = subprocess.run(
                local_cmd,
                check=True,
                cwd=flake_path,
                capture_output=True,
                env={
                    **os.environ,
                    "NIX_REMOTE": "local",
                    "NIX_CONFIG": "builders =\nextra-platforms = aarch64-linux i686-linux",
                },
            )
        except subprocess.CalledProcessError as local_error:
            logger.error("Local fallback build failed: %s", local_error.stderr)
            return None

    result = json.loads(result.stdout)
    # should be a dict
    assert isinstance(result, list)
    return result[0]


def check_device_reference(
    flake_path: pathlib.Path, commit_hash: str, config_id: str
) -> bool:
    """
    Check if a device can be mapped to the Nix repository
    :param flake_path: path to the flake
    :param commit_hash: commit hash
    :param config_id: configuration id
    :return: True if the device can be mapped to the Nix repository, False otherwise
    """

    def check_is_commit_hash(s):
        return re.match(r"^[0-9a-f]{40}$", s) is not None

    if not check_is_commit_hash(commit_hash):
        return False

    def check_is_config_id(s):
        # just don't make it too long, we don't want to have a DoS attack
        return len(s) < 1024

    if not check_is_config_id(config_id):
        return False

    git_check_commit_exists_cmd = ["git", "cat-file", "-e", commit_hash + "^{commit}"]
    try:
        subprocess.run(
            git_check_commit_exists_cmd,
            check=True,
            cwd=flake_path,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except subprocess.CalledProcessError as e:
        logger.error(
            "Check device reference failed: Commit hash %s does not exist: %s",
            commit_hash,
            e.stderr.decode(),
        )
        return False

    cmd = NIX_CMD + [
        "eval",
        f"{flake_path}?rev={commit_hash}#nixosConfigurations",
        "--apply",
        "builtins.attrNames",
        "--json",
    ]

    try:
        result = subprocess.run(
            cmd,
            check=True,
            cwd=flake_path,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except subprocess.CalledProcessError as e:
        logger.error(
            "Check device reference failed: %s with exit code %s: %s\n%s",
            e.cmd,
            e.returncode,
            e.stdout.decode(),
            e.stderr.decode(),
        )

    try:
        result = json.loads(result.stdout)
    except json.JSONDecodeError as e:
        logger.error("Check device reference failed: Could not decode JSON: %s", e)
        return False

    if not isinstance(result, list):
        logger.error(
            "Check device reference failed: Expected a list, got %s", type(result)
        )
        return False

    return config_id in result


def build_token(reference: FlakeReference, api_key: "SecretShort") -> str:
    if not reference or not api_key:
        return ""
    if isinstance(reference, GitFlakeReference):
        if reference.host and reference.host.startswith("git@"):
            host = reference.host[4:]
        else:
            host = reference.host
        if host:
            return f"{host}={api_key.value_str}"
    if isinstance(reference, GithubFlakeReference):
        return f"github.com={api_key.value_str}"
    if isinstance(reference, GitlabFlakeReference):
        if api_key.value_str.startswith("PAT:"):
            return f"gitlab.com={api_key.value_str}"
        elif api_key.value_str.startswith("glpat-"):
            return f"gitlab.com=PAT:{api_key.value_str}"
        else:
            return f"gitlab.com={api_key.value_str}"
    return ""


def nix_access_tokens(flake_url: str, api_key: "SecretShort | None") -> str:
    flake_ref = parse_flake_reference(flake_url)
    token = build_token(flake_ref, api_key)
    if token:
        return f"access-tokens = {token}"
    return ""


def all_nix_access_tokens(flake_urls: list[str], api_keys: list["SecretShort"]) -> str:
    access_tokens = []
    for flake_url, api_key in zip(flake_urls, api_keys):
        flake_ref = parse_flake_reference(flake_url)
        token = build_token(flake_ref, api_key)
        if token and token not in access_tokens:
            access_tokens.append(token)
    if len(access_tokens) > 0:
        return "access-tokens = " + " ".join(access_tokens)
    return ""


def nix_flake_prefetch(url: str, api_key: "SecretShort | None"):
    access_tokens = nix_access_tokens(url, api_key)
    try:
        subprocess.run(
            [
                "nix",
                *NIX_CMD[1:],
                "flake",
                "prefetch",
                url,
                "--refresh",
                "--tarball-ttl",
                "0",
            ],
            capture_output=True,
            check=True,
            env=nix_subprocess_env(NIX_CONFIG=access_tokens),
        )
    except subprocess.CalledProcessError as e:
        nix_parser = NixParser()
        nix_parser.process_buffer(bytearray(e.stderr))
        return False, nix_parser.msg_output
    return True, None


NIX_CMD = [
    "nix",
    "--option",
    "extra-experimental-features",
    "nix-command flakes",
    "--option",
    "extra-substituters",
    "https://cache.thymis.io",
    "--option",
    "extra-trusted-public-keys",
    "cache.thymis.io-1:pEeKkNXiK17TLKls0KM8cEp0NGy08gc5chAmCyuQo8M=",
    "--log-format",
    "internal-json",
]

NIX_SSHOPTS = (
    "-o PasswordAuthentication=no "
    "-o KbdInteractiveAuthentication=no "
    "-o BatchMode=yes "
    "-o NumberOfPasswordPrompts=0 "
    "-o ConnectTimeout=10 "
    "-o StrictHostKeyChecking=accept-new "
)
