"""SSH power connector — paramiko mocked, no real network."""

from __future__ import annotations

from unittest import mock

import pytest

from app.connectors import power
from app.connectors.errors import PowerError
from app.connectors.power import PbsPower


@pytest.fixture(autouse=True)
def _known_host_key(monkeypatch):
    """Default the host key to "already trusted" so these tests exercise the connect
    path only, without falling into the TOFU-scan branch (which would otherwise hit
    the real network since no known_hosts/data-dir fixture is set up here)."""
    monkeypatch.setattr(power.ssh, "host_key_known", lambda host, port=22: True)


def _mock_client(exit_status: int = 0, answered: bool = True):
    """Build a fake SSHClient whose command ends with ``exit_status``. ``-1`` is paramiko's
    "the channel closed without one" (the host went down mid-command); ``answered=False`` is
    a command still running when the wait gives up."""
    client = mock.MagicMock()
    stdout = mock.MagicMock()
    stdout.channel.recv_exit_status.return_value = exit_status
    stdout.channel.exit_status = exit_status
    stdout.channel.status_event.wait.return_value = answered
    client.exec_command.return_value = (mock.MagicMock(), stdout, mock.MagicMock())
    return client


def test_test_connection_ok():
    client = _mock_client(exit_status=0)
    with mock.patch("paramiko.SSHClient", return_value=client):
        PbsPower("10.0.0.12", user="root", key_path="/k").test_connection()
    client.connect.assert_called_once()
    kwargs = client.connect.call_args.kwargs
    assert kwargs["hostname"] == "10.0.0.12"
    assert kwargs["username"] == "root"
    assert kwargs["key_filename"] == "/k"
    assert kwargs["look_for_keys"] is False
    client.close.assert_called_once()


def test_test_connection_does_not_exec():
    """The installed key forces a poweroff command, so a test must never run anything —
    authenticating (connect) is the whole check."""
    client = _mock_client(exit_status=0)
    with mock.patch("paramiko.SSHClient", return_value=client):
        PbsPower("10.0.0.12").test_connection()
    client.exec_command.assert_not_called()
    client.close.assert_called_once()


def test_connect_failure_raises_and_closes():
    client = mock.MagicMock()
    client.connect.side_effect = OSError("refused")
    with mock.patch("paramiko.SSHClient", return_value=client):
        with pytest.raises(PowerError):
            PbsPower("10.0.0.12").test_connection()
    client.close.assert_called_once()


def test_poweroff_runs_command():
    client = _mock_client()
    with mock.patch("paramiko.SSHClient", return_value=client):
        PbsPower("10.0.0.12", poweroff_command="systemctl poweroff").poweroff()
    cmd = client.exec_command.call_args.args[0]
    assert cmd == "systemctl poweroff"
    client.close.assert_called_once()


def test_poweroff_refused_on_the_pbs_raises():
    # `systemctl suspend` on hardware without S3, or the forced command refusing a command it
    # doesn't know, exit 1 at once. Calling that "powered off" left the box running unreported.
    client = _mock_client(exit_status=1)
    with mock.patch("paramiko.SSHClient", return_value=client):
        with pytest.raises(PowerError, match="exit status 1"):
            PbsPower("10.0.0.12", poweroff_command="systemctl suspend").poweroff()
    client.close.assert_called_once()


@pytest.mark.parametrize(
    "exit_status, answered",
    [(-1, True), (0, False)],
    ids=["connection-dropped-as-it-went-down", "still-running-when-the-wait-ended"],
)
def test_poweroff_without_a_failing_exit_status_counts_as_sent(exit_status, answered):
    client = _mock_client(exit_status=exit_status, answered=answered)
    with mock.patch("paramiko.SSHClient", return_value=client):
        PbsPower("10.0.0.12").poweroff()
    client.close.assert_called_once()


def test_connect_uses_strict_client(monkeypatch, tmp_path):
    used = {}

    class FakeClient:
        def __init__(self):
            used["made"] = True

        def load_system_host_keys(self):
            pass

        def connect(self, **kw):
            used["connected"] = True

        def close(self):
            pass

        def get_transport(self):
            return None

    monkeypatch.setattr(power.ssh, "strict_client", lambda: FakeClient())
    monkeypatch.setattr(power.ssh, "host_key_known", lambda host, port=22: True)
    p = power.PbsPower(host="pbs.local", key_path=str(tmp_path / "k"))
    client = p._connect()
    assert used["connected"] and used["made"]
    client.close()


def test_connect_tofu_adds_unknown_host_key(monkeypatch, tmp_path, caplog):
    """When the host key isn't yet known, _connect should scan it, save it (TOFU-add),
    warn, and then still proceed to connect."""
    used = {}

    class FakeClient:
        def connect(self, **kw):
            used["connected"] = True

        def close(self):
            pass

    saved = {}

    def fake_save_host_key(host, key_type, key_b64, port=22):
        saved["args"] = (host, key_type, key_b64, port)

    monkeypatch.setattr(power.ssh, "host_key_known", lambda *a, **k: False)
    monkeypatch.setattr(
        power.ssh,
        "scan_host_key",
        lambda host, port, timeout: ("ssh-ed25519", "AAAA", "SHA256:xx"),
    )
    monkeypatch.setattr(power.ssh, "save_host_key", fake_save_host_key)
    monkeypatch.setattr(power.ssh, "strict_client", lambda: FakeClient())

    p = power.PbsPower(host="pbs.local", key_path=str(tmp_path / "k"))
    with caplog.at_level("WARNING"):
        client = p._connect()

    assert saved["args"] == ("pbs.local", "ssh-ed25519", "AAAA", 22)
    assert used.get("connected") is True
    assert any("Trusted PBS SSH host key on first use" in rec.message for rec in caplog.records)
    client.close()


def test_connect_tofu_scan_failure_is_non_fatal(monkeypatch, tmp_path, caplog):
    """If scanning the host key fails, _connect must swallow the error (best-effort)
    and still proceed to connect."""
    used = {}

    class FakeClient:
        def connect(self, **kw):
            used["connected"] = True

        def close(self):
            pass

    def fake_scan_host_key(host, port, timeout):
        raise RuntimeError("no route")

    save_called = {"called": False}

    def fake_save_host_key(host, key_type, key_b64, port=22):
        save_called["called"] = True

    monkeypatch.setattr(power.ssh, "host_key_known", lambda *a, **k: False)
    monkeypatch.setattr(power.ssh, "scan_host_key", fake_scan_host_key)
    monkeypatch.setattr(power.ssh, "save_host_key", fake_save_host_key)
    monkeypatch.setattr(power.ssh, "strict_client", lambda: FakeClient())

    p = power.PbsPower(host="pbs.local", key_path=str(tmp_path / "k"))
    with caplog.at_level("WARNING"):
        client = p._connect()

    assert used.get("connected") is True
    assert save_called["called"] is False
    assert any("Could not pre-scan PBS host key" in rec.message for rec in caplog.records)
    client.close()
