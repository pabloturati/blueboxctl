"""The benchmark must give one checksum, however it is split."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "workloads"))

import isolation_probe  # noqa: E402
from collatz import count_steps  # noqa: E402
from merge import checksum, merge  # noqa: E402


def test_known_values() -> None:
    whole = count_steps(27, 0, 1)
    assert whole["longest"] == {"steps": 111, "n": 27}
    assert sum(whole["histogram"].values()) == 27
    assert count_steps(1, 0, 1)["histogram"] == {"0": 1}


@pytest.mark.parametrize("parts", [1, 2, 3, 4, 8, 16, 32])
def test_any_split_gives_the_same_checksum(parts: int) -> None:
    whole = checksum(merge([count_steps(5000, 0, 1)]))
    split = [count_steps(5000, index, parts) for index in range(parts)]
    assert checksum(merge(split)) == whole


def test_incomplete_parts_are_refused() -> None:
    with pytest.raises(ValueError, match="whole range"):
        merge([count_steps(100, 0, 2)])
    with pytest.raises(ValueError, match="different workloads"):
        merge([count_steps(100, 0, 2), count_steps(101, 1, 2)])


def test_frozen_file_matches_the_parameters() -> None:
    frozen = json.loads((ROOT / "workloads/collatz.v1.json").read_text())
    for size, entry in frozen["sizes"].items():
        parameters = json.loads((ROOT / f"workloads/params/{size}.json").read_text())
        assert parameters["limit"] == entry["limit"]
        assert len(entry["sha256"]) == 64


@pytest.fixture
def probe_folders(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The probe with every connection refused, and only the two allowed folders writable."""
    for name in ("in", "out"):
        (tmp_path / name).mkdir()
    (tmp_path / "in/params.json").write_text("{}")
    monkeypatch.setenv("BLUEBOX_INPUT_DIR", str(tmp_path / "in"))
    monkeypatch.setenv("BLUEBOX_OUTPUT_DIR", str(tmp_path / "out"))
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS")  # set by the suite's own guard
    allowed = {str(tmp_path / "out"), "/tmp"}
    monkeypatch.setattr(isolation_probe, "writes", lambda folder: folder in allowed)
    for name in ("connects", "resolves", "dns_answers"):
        monkeypatch.setattr(isolation_probe, name, lambda target: False)
    monkeypatch.setattr(isolation_probe, "launches", lambda *flags, code: False)
    return tmp_path


def test_probe_passes_only_when_everything_is_as_expected(
    probe_folders: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert all(item["ok"] for item in isolation_probe.probe().values())
    for name in ("connects", "resolves", "dns_answers"):
        with monkeypatch.context() as patch:
            patch.setattr(isolation_probe, name, lambda target: True)
            failed = [key for key, item in isolation_probe.probe().items() if not item["ok"]]
            assert failed
    monkeypatch.setenv("GOOGLE_ANYTHING", "x")
    assert not isolation_probe.probe()["inherited variables"]["ok"]
    monkeypatch.setattr(isolation_probe, "launches", lambda *flags, code: True)
    assert not isolation_probe.probe()["start another sandbox"]["ok"]
    assert not isolation_probe.probe()["start one with internet"]["ok"]


def test_probe_write_check_is_real(tmp_path: Path) -> None:
    assert isolation_probe.writes(str(tmp_path)) is True
    assert list(tmp_path.iterdir()) == []
    tmp_path.chmod(0o500)
    assert isolation_probe.writes(str(tmp_path)) is False
    tmp_path.chmod(0o700)


def test_probe_paths_match_the_job_request() -> None:
    """If a mount moves, the probe must look in the new place."""
    from blueboxctl import gcp, runner

    for path in (gcp.OUTPUT_MOUNT, runner.HOST_INPUT, runner.HOST_WORK):
        assert path in isolation_probe.OUTER_PATHS
    assert f"{gcp.INPUT_MOUNT}/spec.json" in isolation_probe.OUTER_PATHS
    assert [isolation_probe.LAUNCHER] == runner.LAUNCHER
    assert runner.METADATA_SERVER in isolation_probe.CONNECTIONS.values()
    assert runner.CLOSED["the internet"] in isolation_probe.CONNECTIONS.values()
