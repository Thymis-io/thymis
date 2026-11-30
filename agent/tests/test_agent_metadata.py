"""The metadata file lives on the boot partition, which is vfat and has no
journal: a write that returned can still be lost. The agent keeps the previous
contents as a backup and must read it when the primary file comes back empty.
"""

import json

import pytest
from thymis_agent import storage

METADATA = storage.AGENT_METADATA_FILENAME
BACKUP = f"{METADATA}.old"


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "AGENT_DATA_PATHS", [tmp_path])
    return tmp_path


def test_no_metadata_at_all(data_dir):
    assert storage.find_agent_metadata() is None


def test_primary_wins_over_backup(data_dir):
    (data_dir / METADATA).write_text(json.dumps({"configuration_id": "primary"}))
    (data_dir / BACKUP).write_text(json.dumps({"configuration_id": "backup"}))
    assert storage.find_agent_metadata()["configuration_id"] == "primary"


def test_reads_backup_when_primary_is_empty(data_dir):
    (data_dir / METADATA).write_text("")  # what a lost vfat write looks like
    (data_dir / BACKUP).write_text(
        json.dumps({"configuration_id": "cfg", "configuration_commit": "abc"})
    )
    metadata = storage.find_agent_metadata()
    assert metadata["configuration_id"] == "cfg"
    assert metadata["configuration_commit"] == "abc"
    assert metadata["datetime"] is None  # missing keys are filled in


def test_update_keeps_previous_metadata_as_backup(data_dir):
    (data_dir / METADATA).write_text(json.dumps({"configuration_id": "previous"}))
    storage.update_agent_metadata(
        {"configuration_id": "current", "configuration_commit": "c", "datetime": None}
    )
    assert (
        json.loads((data_dir / METADATA).read_text())["configuration_id"] == "current"
    )
    assert json.loads((data_dir / BACKUP).read_text())["configuration_id"] == "previous"
    # the primary is lost afterwards; the previous deployment is still known
    (data_dir / METADATA).write_text("")
    assert storage.find_agent_metadata()["configuration_id"] == "previous"
