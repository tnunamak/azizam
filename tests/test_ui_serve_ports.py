"""The browser test server names a busy port instead of dying with a generic readiness error."""
import socket
import subprocess
import sys
from pathlib import Path

from scripts.ui.serve_ports import busy_port_message, busy_ports


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


def test_a_held_port_is_reported_busy_and_a_free_one_is_not():
    with socket.socket() as holder:
        holder.bind(('127.0.0.1', 0))
        holder.listen()
        held = holder.getsockname()[1]
        free = _free_port()
        assert busy_ports([held, free]) == [held]


def test_the_check_releases_every_port_it_probes():
    port = _free_port()
    assert busy_ports([port]) == []
    with socket.socket() as again:
        again.bind(('127.0.0.1', port))


def test_the_message_names_each_busy_port_and_the_setting():
    message = busy_port_message([18700, 18702])
    assert '18700' in message and '18702' in message
    assert 'UI_E2E_PORT' in message


def _held_pair() -> tuple[socket.socket, int]:
    """A listening socket on the first free port p in the browser-test range whose neighbour p + 1 is free too."""
    for port in range(18400, 18998):
        if busy_ports([port, port + 1]):
            continue
        holder = socket.socket()
        holder.bind(('127.0.0.1', port + 1))
        holder.listen()
        return holder, port
    raise AssertionError('no free port pair in the browser-test range')


def test_serve_exits_naming_a_busy_engine_port_before_creating_any_state(tmp_path):
    holder, port = _held_pair()
    state = tmp_path / 'state'
    with holder:
        result = subprocess.run(
            [sys.executable, str(Path(__file__).resolve().parents[1] / 'scripts' / 'ui' / 'serve.py')],
            env={'PATH': '/usr/bin:/bin', 'UI_E2E_PORT': str(port), 'UI_E2E_STATE_ROOT': str(state),
                 'PYTHONDONTWRITEBYTECODE': '1'},
            capture_output=True, text=True, timeout=60,
        )
    assert result.returncode != 0
    assert result.stderr.strip() == busy_port_message([port + 1])
    assert not state.exists()
