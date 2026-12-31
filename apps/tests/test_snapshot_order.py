"""A volume with ``after`` is cut after the volume it names, and the two are kept together."""

from __future__ import annotations

import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from kubernetes.client.rest import ApiException

from kube_pvc_snapshot import main as snap


class FakeCluster:
    """VolumeSnapshot API that logs creations and the moment each snapshot is seen ready.

    The others are ready at once; ``data`` takes several polls and, with ``data_waits_for``, stays
    unready until that volume has been created.
    """

    def __init__(
        self, refused: str | None = None, never_ready: str | None = None, data_waits_for: str | None = None
    ) -> None:
        self.refused = refused
        self.never_ready = never_ready
        self.data_waits_for = data_waits_for
        self.snapshots: set[str] = set()
        self.events: list[str] = []
        self.pruned: list[str] = []
        self.data_polls = 0

    def create_namespaced_custom_object(self, group: str, version: str, ns: str, plural: str, body: Any) -> Any:
        pvc = body["spec"]["source"]["persistentVolumeClaimName"]
        if pvc == self.refused:
            raise ApiException(status=403, reason="refused")
        self.events.append(f"create {pvc}")
        self.snapshots.add(pvc)
        return body

    def delete_namespaced_custom_object(self, group: str, version: str, ns: str, plural: str, name: str) -> Any:
        pvc = name.split("-snap-")[0]
        if pvc not in self.snapshots:
            raise ApiException(status=404, reason="not found")
        self.snapshots.remove(pvc)

    def get_namespaced_custom_object(self, group: str, version: str, ns: str, plural: str, name: str) -> Any:
        pvc = name.split("-snap-")[0]
        if pvc == self.never_ready:
            raise ApiException(status=403, reason="stays unready")
        if pvc == "data":
            self.data_polls += 1
            waiting = self.data_waits_for and f"create {self.data_waits_for}" not in self.events
            if self.data_polls < 10 or waiting:
                return {"status": {"readyToUse": False}}
        self.events.append(f"ready {pvc}")
        return {"status": {"readyToUse": True}}

    def list_namespaced_custom_object(
        self, group: str, version: str, ns: str, plural: str, label_selector: str
    ) -> Any:
        self.pruned.append(label_selector.removeprefix("pvc="))
        return {"items": []}


def run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, cluster: FakeCluster, after: dict[str, str]) -> int:
    """Run the snapshot controller over the volumes wal, data and media; return its exit code."""
    pvcs = []
    for name in ("wal", "data", "media"):
        pvc = {"name": name, "snapshotClass": "csi"}
        if name in after:
            pvc["after"] = after[name]
        pvcs.append(pvc)
    config = tmp_path / "config.yaml"
    config.write_text(yaml.safe_dump({
        "namespace": "ns",
        "snapshots": {"unreadyConsumerGraceSeconds": 900, "retention": {"hourly": 1}, "pvcs": pvcs},
    }))

    real_sleep = time.sleep
    monkeypatch.setattr(sys, "argv", ["snapshot", "-c", str(config)])
    monkeypatch.setattr(snap.time, "sleep", lambda seconds: real_sleep(0.01))
    monkeypatch.setattr(snap.signal, "signal", lambda *args: None)
    monkeypatch.setattr(snap, "init_clients", lambda: (cluster, object()))
    monkeypatch.setattr(
        snap.client, "CoreV1Api",
        lambda api_client: SimpleNamespace(list_namespaced_pod=lambda ns: SimpleNamespace(items=[])),
    )
    for name in ("_config", "_namespace", "_api_client"):
        monkeypatch.setattr(snap, name, None)

    try:
        snap.main()
    except SystemExit as exc:
        assert isinstance(exc.code, int)
        return exc.code
    return 0


def test_dependent_volume_is_cut_after_its_predecessor_is_ready(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cluster = FakeCluster(data_waits_for="media")

    assert run(monkeypatch, tmp_path, cluster, {"wal": "data"}) == 0

    assert cluster.events.index("create wal") > cluster.events.index("ready data")
    assert cluster.events.index("create media") < cluster.events.index("ready data")


def test_failed_predecessor_leaves_the_dependent_uncut_and_failed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cluster = FakeCluster(refused="data")

    assert run(monkeypatch, tmp_path, cluster, {"wal": "data"}) == 1

    assert cluster.events == ["create media", "ready media"]
    assert cluster.pruned == ["media"]


@pytest.mark.parametrize(
    ("after", "failure", "kept"),
    [
        ({"wal": "data"}, {"refused": "wal"}, {"media"}),
        ({"wal": "data"}, {"never_ready": "wal"}, {"media"}),
        ({"wal": "data"}, {"never_ready": "data"}, {"media"}),
        ({"data": "media", "wal": "data"}, {"refused": "wal"}, set()),
        ({"wal": "data", "media": "data"}, {"refused": "wal"}, set()),
    ],
    ids=["second not cut", "second not ready", "first not ready", "chain of three", "successful sibling"],
)
def test_half_cut_linked_volumes_keep_no_snapshot_of_the_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, after: dict[str, str], failure: dict[str, str], kept: set[str]
) -> None:
    cluster = FakeCluster(**failure)

    assert run(monkeypatch, tmp_path, cluster, after) == 1

    assert cluster.snapshots == kept
    assert set(cluster.pruned) == kept


def test_interrupted_run_keeps_no_half_of_a_pair(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def terminated(futures: Any) -> Any:
        raise SystemExit(143)

    monkeypatch.setattr(snap.concurrent.futures, "as_completed", terminated)
    cluster = FakeCluster(refused="wal")

    assert run(monkeypatch, tmp_path, cluster, {"wal": "data"}) == 143

    assert cluster.snapshots == {"media"}


@pytest.mark.parametrize(
    "after",
    [{"wal": "nosuchvolume"}, {"wal": "wal"}, {"wal": "data", "data": "wal"}],
    ids=["unknown name", "itself", "circle"],
)
def test_impossible_order_is_refused_before_anything_is_cut(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, after: dict[str, str]
) -> None:
    cluster = FakeCluster()

    assert run(monkeypatch, tmp_path, cluster, after) == 2

    assert cluster.events == []
