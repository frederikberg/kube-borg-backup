"""Which PVCs the two restore commands of kbb copy into."""

from __future__ import annotations

from argparse import Namespace
from collections.abc import Callable
from unittest.mock import Mock

import pytest
from kubernetes import client

from common import hooks
from kbb.commands import backup, snapshot

CONFIG = {
    "restore": {"preHooks": [{"type": "scale", "deployment": "app", "replicas": 0}]},
    "backups": [{"name": "app-db", "pvc": "db-1"}],
}

COMMANDS: list[tuple[Callable[[Namespace], None], str]] = [
    (snapshot.restore_snapshot, "db-1-snap-20260101000000"),
    (backup.restore_borg_archive, "app-db-2026-01-01-00-00-00"),
]


@pytest.fixture
def pre_hooks(monkeypatch: pytest.MonkeyPatch) -> Mock:
    """Fail the pre-hooks, so a restore that gets as far as running them stops right there."""
    fake = Mock(return_value={"success": False, "failed": ["scale"]})
    monkeypatch.setattr(snapshot, "execute_hooks", fake)
    monkeypatch.setattr(hooks, "execute_hooks", fake)
    return fake


def run_restore(
    monkeypatch: pytest.MonkeyPatch,
    command: Callable[[Namespace], None],
    source: str,
    labels: dict[str, str] | None,
) -> None:
    v1 = Mock(spec=client.CoreV1Api)
    v1.api_client = Mock()
    v1.read_namespaced_persistent_volume_claim.return_value = client.V1PersistentVolumeClaim(
        metadata=client.V1ObjectMeta(name="db-1", labels=labels)
    )
    custom_api = Mock()
    custom_api.get_namespaced_custom_object.return_value = {
        "status": {"readyToUse": True},
        "spec": {"source": {"persistentVolumeClaimName": "db-1"}},
    }
    for module in (snapshot, backup):
        monkeypatch.setattr(module, "find_app_config", lambda *a, **k: CONFIG)
        monkeypatch.setattr(module, "load_kube_client", lambda: (v1, custom_api))

    command(Namespace(namespace="ns", app="app", release="rel", pvc=None, snapshot_id=source, archive_id=source))


@pytest.mark.parametrize(("command", "source"), COMMANDS)
def test_database_volume_is_refused_before_any_hook(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    pre_hooks: Mock,
    command: Callable[[Namespace], None],
    source: str,
) -> None:
    with pytest.raises(SystemExit) as exit_info:
        run_restore(monkeypatch, command, source, {"cnpg.io/pvcRole": "PG_DATA"})

    assert exit_info.value.code == 1
    assert "spec.bootstrap.recovery.volumeSnapshots" in capsys.readouterr().err
    pre_hooks.assert_not_called()


@pytest.mark.parametrize(("command", "source"), COMMANDS)
def test_other_volume_reaches_the_hooks(
    monkeypatch: pytest.MonkeyPatch,
    pre_hooks: Mock,
    command: Callable[[Namespace], None],
    source: str,
) -> None:
    with pytest.raises(SystemExit):
        run_restore(monkeypatch, command, source, None)

    pre_hooks.assert_called_once()
