"""Files the agent keeps in its data directory, and how they are written."""

import json
import os
import pathlib
import secrets
from collections.abc import Iterable
from typing import Any, cast

from thymis_agent import logger

DEFAULT_DATA_PATH = pathlib.Path("/etc/thymis")
AGENT_DATA_PATHS = [
    pathlib.Path("/boot/firmware"),  # raspberry-pi-nix generated sd-cards
    pathlib.Path("/boot"),  # boot.loader.efi.efiSysMountPoint
    DEFAULT_DATA_PATH,  # non-nixos systems
]

AGENT_TOKEN_FILENAME = "thymis-token.txt"
AGENT_TOKEN_EXPECTED_FORMAT = (
    "thymis-[0-9a-f]{128}"  # see controller/thymis_controller/task/worker.py `token =`
)
AGENT_METADATA_FILENAME = "thymis-metadata.json"
DEVICE_NONCE_FILENAME = "device-nonce.txt"


def find_file(paths: Iterable[pathlib.Path], *filenames: str) -> pathlib.Path | None:
    """The first of `filenames` that exists, trying each of `paths` in order."""
    for path in paths:
        for filename in filenames:
            file_path = path / filename
            if os.path.exists(file_path):
                return file_path
    return None


def atomic_write(path: str | os.PathLike[str], data: str, mode: int = 0o600) -> None:
    """Durably replace `path` with `data`, forcing its permissions to `mode`.

    rename(2) atomically replaces the destination, so the readable path never
    points at a partial file. fsync of the data before and of the directory
    after means a crash leaves either the old or the new contents, never a
    truncated one.
    """
    path = pathlib.Path(path)
    tmp_path = path.with_name(f"{path.name}.new")
    # create restrictively, then apply `mode`: the content is never readable
    # by anyone else, not even for the instant between create and chmod
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        f = os.fdopen(fd, "w", encoding="utf-8")
    except Exception:
        os.close(fd)
        raise
    with f:
        try:
            # O_CREAT's mode is masked by umask and ignored when tmp_path
            # survived an earlier crash, so set it explicitly
            os.fchmod(f.fileno(), mode)
        except OSError as e:
            # /boot and /boot/firmware are usually vfat, which has no per-file
            # permission bits; the mount's fmask governs instead
            logger.warning("Could not set mode %o on %s: %s", mode, tmp_path, e)
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, path)
    dir_fd = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def find_data_path() -> pathlib.Path | None:
    """The data directory is the first of `AGENT_DATA_PATHS` holding the token."""
    token_path = find_file(AGENT_DATA_PATHS, AGENT_TOKEN_FILENAME)
    if token_path:
        return token_path.parent
    return None


def find_agent_token() -> str | None:
    token_path = find_file(AGENT_DATA_PATHS, AGENT_TOKEN_FILENAME)
    if token_path:
        with open(token_path, "r", encoding="utf-8") as f:
            return f.read().strip()
    return None


def update_token(new_token: str) -> None:
    token_path = find_file(AGENT_DATA_PATHS, AGENT_TOKEN_FILENAME)
    if not token_path:
        token_path = DEFAULT_DATA_PATH / AGENT_TOKEN_FILENAME
        os.makedirs(token_path.parent, exist_ok=True, mode=0o700)
    atomic_write(token_path, new_token)
    logger.info("Token updated successfully")


def get_device_nonce() -> str:
    nonce_path = DEFAULT_DATA_PATH / DEVICE_NONCE_FILENAME
    if nonce_path.exists():
        with open(nonce_path, "r", encoding="utf-8") as f:
            return f.read().strip()
    nonce = secrets.token_hex(32)
    os.makedirs(nonce_path.parent, exist_ok=True, mode=0o700)
    atomic_write(nonce_path, nonce)
    logger.info("Generated new device nonce and stored in %s", nonce_path)
    return nonce


def _parse_metadata(path: pathlib.Path) -> dict[str, Any] | None:
    """`path` as a dict, or None if it is missing, unreadable or not an object."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            val = json.load(f)
    except OSError as e:
        logger.debug("Could not read agent metadata at %s: %s", path, e)
        return None
    except json.JSONDecodeError as e:
        # A truncated or empty file: a bad block on the boot partition, or a
        # write that did not survive a reboot. The boot partition is vfat, which
        # has no journal, so a power cut can lose a write that already returned.
        logger.error("Agent metadata is unreadable at %s: %s", path, e)
        return None
    if not isinstance(val, dict):
        logger.error("Agent metadata is not a dict: %s", path)
        return None
    return cast(dict[str, Any], val)


def metadata_backup_path(metadata_path: pathlib.Path) -> pathlib.Path:
    return metadata_path.with_name(f"{metadata_path.name}.old")


def find_agent_metadata() -> dict[str, Any] | None:
    """The deployed configuration's metadata, with every expected key present."""
    logger.debug("Looking for agent metadata in %s", AGENT_DATA_PATHS)
    metadata_path = find_file(
        AGENT_DATA_PATHS,
        AGENT_METADATA_FILENAME,
        f"{AGENT_METADATA_FILENAME}.old",  # legacy recovery
    )
    if not metadata_path:
        logger.warning("Agent metadata not found")
        return None
    logger.debug("Found agent metadata at %s", metadata_path)
    val = _parse_metadata(metadata_path)
    if val is None and not metadata_path.name.endswith(".old"):
        # The primary file is unreadable: the backup the agent keeps next to it
        # describes the previous deployment, which is better than nothing.
        backup_path = metadata_backup_path(metadata_path)
        if backup_path.exists():
            logger.warning("Falling back to agent metadata backup %s", backup_path)
            val = _parse_metadata(backup_path)
    # Start with empty metadata rather than crashing: the agent has to reach the
    # controller, which can then re-deploy.
    metadata = cast(dict[str, Any], val if val is not None else {})
    for key in ["configuration_id", "configuration_commit", "datetime"]:
        metadata.setdefault(key, None)
    return metadata


def update_agent_metadata(metadata: dict[str, Any]) -> None:
    """Persist `metadata`, if the image shipped a metadata file to update.

    Keep the previous contents as `<name>.old` so a write that the vfat boot
    partition loses (see `_parse_metadata`) does not take the last good copy
    with it.
    """
    metadata_path = find_file(AGENT_DATA_PATHS, AGENT_METADATA_FILENAME)
    if not metadata_path:
        return
    if metadata_path.exists():
        try:
            atomic_write(
                metadata_backup_path(metadata_path),
                metadata_path.read_text(encoding="utf-8"),
                mode=0o644,
            )
        except OSError as e:
            logger.warning("Could not write the agent metadata backup: %s", e)
    atomic_write(metadata_path, json.dumps(metadata), mode=0o644)
    # A write that did not reach the disk must not go unnoticed until the next
    # boot, where the agent has no other way to report it.
    if _parse_metadata(metadata_path) is None:
        logger.error("Agent metadata unreadable right after writing %s", metadata_path)
