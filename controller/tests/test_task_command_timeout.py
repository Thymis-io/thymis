"""A task command that stops producing output must not block its worker forever.

`run_command` waited on the child without a bound, so a `nix copy` over a relay
connection that stopped forwarding kept the deploy task "running" for days and
held its worker slot until the controller was restarted.
"""

import uuid
from types import SimpleNamespace

import pytest

from thymis_controller.task.worker import ProcessList, run_command


def run(args, idle_timeout):
    task = SimpleNamespace(id=uuid.uuid4())
    sent = []
    conn = SimpleNamespace(send=sent.append)
    return run_command(task, conn, ProcessList(), args, idle_timeout=idle_timeout)


def test_silent_command_is_killed():
    with pytest.raises(RuntimeError, match="No output"):
        run(["sleep", "60"], idle_timeout=2)


def test_progress_resets_the_idle_timeout():
    # ~6 KB over 3s, in bursts bigger than the reader's read size, so the reader
    # reports activity: with a 2s idle timeout this must still finish, otherwise
    # the timeout would kill healthy copies on slow devices.
    script = "for i in 1 2 3; do yes x | head -c 2000; sleep 1; done"
    assert run(["bash", "-c", script], idle_timeout=2) == 0
