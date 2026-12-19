"""What reaches this disk, what is held back, and what may be deleted in the cloud."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest
from conftest import Bench

from blueboxctl import lifecycle as module
from blueboxctl.errors import ProviderAmbiguous, Uncertain
from blueboxctl.ledger import Record
from blueboxctl.lifecycle import compute_state, exit_code, report
from blueboxctl.provider import ObjectView, execution_name, job_name


def submitted(bench: Bench, **options: Any) -> Record:
    return bench.lifecycle().submit(bench.request(**options), bench.out())


def task_folder(bench: Bench, record: Record, index: int = 0) -> Path:
    return bench.cloud.root / "objects/runs" / record.run_id / f"out/task-{index}"


def publish(bench: Bench, record: Record, files: dict[str, bytes]) -> dict[str, bytes]:
    """Outputs as the runner leaves them, kept in memory: this disk may ignore case."""
    base = f"runs/{record.run_id}/out/task-0"
    path = bench.cloud.root / "objects" / base / "result.json"
    listed = [
        {"path": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        for name, data in files.items()
    ]
    path.write_text(json.dumps(json.loads(path.read_text()) | {"files": listed}))
    store = {f"{base}/files/{name}": data for name, data in files.items()}
    cloud = bench.cloud
    real_list, real_download, real_delete = cloud.list_objects, cloud.download, cloud.delete_object

    def list_objects(prefix: str) -> list[ObjectView]:
        others = [item for item in real_list(prefix) if "/files/" not in item.name]
        return others + [
            ObjectView(name, len(data), 1)
            for name, data in store.items()
            if name.startswith(prefix)
        ]

    def delete_object(item: ObjectView) -> None:
        if store.pop(item.name, None) is None:
            real_delete(item)

    cloud.list_objects = list_objects  # type: ignore[method-assign]
    cloud.delete_object = delete_object  # type: ignore[method-assign]
    cloud.download = (  # type: ignore[method-assign]
        lambda item: store[item.name] if item.name in store else real_download(item)
    )
    return store


# --- names ---------------------------------------------------------------------------------


@pytest.mark.parametrize("names", [("Result.txt", "result.txt"), ("A", "a/b"), ("d/A/x", "D/a")])
def test_outputs_that_would_overwrite_each_other_are_held(
    bench: Bench, names: tuple[str, str]
) -> None:
    record = submitted(bench)
    store = publish(bench, record, {names[0]: b"first", names[1]: b"second"})
    held = bench.lifecycle().finish(record.run_id)
    assert (held.state, exit_code(held), held.data["outputs"]["verified"]) == ("held", 20, False)
    assert "upper and lower case" in held.data["outputs"]["problems"][0]
    assert len(store) == 2, "both files are still in the bucket"
    assert not bench.out().exists()
    closed = bench.lifecycle().reconcile(record.run_id, discard=True)
    assert (closed.state, exit_code(closed), store) == ("closed", 20, {})


def test_names_that_do_not_collide_are_delivered(bench: Bench) -> None:
    record = submitted(bench)
    files = {"a": b"1", "a.b": b"2", "d/a": b"3", "d/e/a": b""}
    publish(bench, record, files)
    done = bench.lifecycle().finish(record.run_id)
    assert (exit_code(done), done.data["outputs"]["files"]) == (0, 4)
    assert {name: (bench.out() / "task-0" / name).read_bytes() for name in files} == files


# --- files that nothing explains -------------------------------------------------------------


@pytest.mark.parametrize("state", ["failed", "cancelled", "succeeded"])
def test_outputs_without_a_result_are_held(bench: Bench, state: str) -> None:
    """The container died after it copied the outputs and before it wrote the result."""
    record = submitted(bench)
    (task_folder(bench, record) / "result.json").unlink()
    bench.cloud.set_execution(job_name(record.run_id), state=state)
    held = bench.lifecycle().finish(record.run_id)
    assert (held.state, exit_code(held), held.data["outputs"]["verified"]) == ("held", 20, False)
    assert "task-0/files/index.txt" in held.data["outputs"]["problems"][0]
    assert (task_folder(bench, record) / "files/index.txt").exists()
    assert bench.lifecycle().reconcile(record.run_id, discard=True).state == "closed"
    assert bench.leftovers() == 0


@pytest.mark.parametrize("name", ["task-0/files/more.txt", "task-7/files/a", "stray"])
def test_a_file_that_no_result_lists_is_held(bench: Bench, name: str) -> None:
    record = submitted(bench)
    bench.cloud.put(f"runs/{record.run_id}/out/{name}", b"x")
    held = bench.lifecycle().finish(record.run_id)
    assert (held.state, exit_code(held)) == ("held", 20)
    assert name in held.data["outputs"]["problems"][0]


def test_folder_marks_of_the_bucket_mount_are_not_files(bench: Bench) -> None:
    record = submitted(bench)
    real = bench.cloud.list_objects
    prefix = f"runs/{record.run_id}/out/"
    gone: list[str] = []
    marks = [ObjectView(f"{prefix}{name}", 0, 1) for name in ("task-0/", "task-0/files/")]
    bench.cloud.list_objects = lambda wanted: (  # type: ignore[method-assign]
        real(wanted)
        + [item for item in marks if item.name.startswith(wanted) and item.name not in gone]
    )
    delete = bench.cloud.delete_object
    bench.cloud.delete_object = (  # type: ignore[method-assign]
        lambda item: gone.append(item.name) if item.name.endswith("/") else delete(item)
    )
    done = bench.lifecycle().finish(record.run_id)
    assert (done.state, exit_code(done)) == ("closed", 0)
    assert len(gone) == 2


@pytest.mark.parametrize(
    ("state", "code", "status"), [("failed", 10, "failed"), ("cancelled", 12, "cancelled")]
)
def test_a_run_that_left_nothing_keeps_its_exit_code_but_is_not_verified(
    bench: Bench, state: str, code: int, status: str
) -> None:
    bench.cloud.mode = "manual"
    record = submitted(bench, tasks=2)
    bench.cloud.set_execution(job_name(record.run_id), state=state)
    done = bench.lifecycle().finish(record.run_id)
    assert (done.state, exit_code(done)) == ("closed", code)
    assert done.data["workload"]["status"] == status
    assert done.data["outputs"] == {
        "verified": False, "files": 0, "directory": None, "problems": [],
    }  # fmt: skip
    assert bench.leftovers() == 0


def test_one_task_without_a_result_is_not_verified_but_the_others_are_delivered(
    bench: Bench,
) -> None:
    record = submitted(bench, tasks=2)
    for path in (task_folder(bench, record, 1) / "files/index.txt",
                 task_folder(bench, record, 1) / "result.json"):  # fmt: skip
        path.unlink()
    bench.cloud.set_execution(job_name(record.run_id), state="failed")
    done = bench.lifecycle().finish(record.run_id)
    assert (done.state, exit_code(done)) == ("closed", 10)
    outputs = done.data["outputs"]
    assert (outputs["verified"], outputs["files"], outputs["problems"]) == (False, 1, [])


# --- a collection that breaks -----------------------------------------------------------------


@pytest.mark.parametrize("damage", [{"status": []}, {"environment": "x"}, {"sandbox": [1]}])
def test_odd_types_in_a_result_do_not_wedge_the_run(bench: Bench, damage: dict[str, Any]) -> None:
    record = submitted(bench)
    path = task_folder(bench, record) / "result.json"
    path.write_text(json.dumps(json.loads(path.read_text()) | damage))
    assert bench.lifecycle().finish(record.run_id).state == "held"
    assert bench.lifecycle().reconcile(record.run_id, discard=True).state == "closed"


def test_a_full_disk_holds_the_run_and_leaves_no_side_folder(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = submitted(bench)

    def full(handle: int) -> None:
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(module.os, "fsync", full)
        held = bench.lifecycle().finish(record.run_id)
    assert (held.state, exit_code(held)) == ("held", 20)
    assert held.data["outputs"]["problems"] == [
        f"the outputs cannot be saved in {bench.out().parent}: No space left on device"
    ]
    assert list(bench.folder.glob(".bluebox-partial-*")) == []
    assert bench.leftovers() > 0
    assert exit_code(bench.lifecycle().finish(record.run_id)) == 0, "fetch works again later"


def test_files_are_read_back_before_they_are_delivered(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = submitted(bench)
    real = module._flush

    def damaged(folder: Path, **options: bool) -> None:
        for path in folder.glob("index.txt"):
            path.write_text("x")
        real(folder, **options)

    monkeypatch.setattr(module, "_flush", damaged)
    held = bench.lifecycle().finish(record.run_id)
    assert held.state == "held"
    assert "do not match" in held.data["outputs"]["problems"][0]
    assert not bench.out().exists()


@pytest.mark.parametrize("state", ["pending", "running"])
def test_an_ended_run_can_be_discarded_without_collecting(bench: Bench, state: str) -> None:
    """The way out if the collection itself fails every time, whatever the reason."""
    record = submitted(bench)
    lifecycle = bench.lifecycle()
    lifecycle.ledger.update(record.run_id, state)
    lifecycle._load_results = None  # type: ignore[assignment, method-assign]
    done = lifecycle.reconcile(record.run_id, discard=True)
    assert (done.state, exit_code(done), compute_state(done)) == ("closed", 20, "ended")
    assert report(done)["outputs"]["problems"] == ["the outputs were discarded and not collected"]
    assert bench.leftovers() == 0


@pytest.mark.parametrize("state", ["pending", "held"])
def test_an_active_run_cannot_be_discarded(bench: Bench, state: str) -> None:
    bench.cloud.mode = "manual"
    record = submitted(bench)
    bench.cloud.set_execution(job_name(record.run_id), state="running")
    bench.lifecycle().ledger.update(record.run_id, state)
    with pytest.raises(Uncertain, match="nothing was deleted"):
        bench.lifecycle().reconcile(record.run_id, discard=True)
    assert bench.leftovers() > 0
    assert bench.lifecycle().ledger.get(record.run_id).state in ("running", "held")
    assert exit_code(bench.lifecycle().cancel(record.run_id)) == 12


def test_a_run_without_an_execution_yet_cannot_be_discarded(bench: Bench) -> None:
    bench.cloud.mode = "manual"
    record = submitted(bench)
    (bench.cloud.root / "executions" / f"{execution_name(record.run_id)}.json").unlink()
    with pytest.raises(Uncertain, match="not seen to end"):
        bench.lifecycle().reconcile(record.run_id, discard=True)
    assert bench.cloud.count("delete_job") == 0


def test_a_held_run_whose_job_may_still_start_cannot_be_discarded(bench: Bench) -> None:
    bench.cloud.mode = "manual"
    record = submitted(bench)
    (bench.cloud.root / "executions" / f"{execution_name(record.run_id)}.json").unlink()
    real, missing = bench.cloud.get_job, [None] * 5
    bench.cloud.get_job = (  # type: ignore[method-assign]
        lambda name: missing.pop() if missing else real(name)
    )
    assert bench.lifecycle().finish(record.run_id).state == "held"
    with pytest.raises(Uncertain, match="nothing was deleted"):
        bench.lifecycle().reconcile(record.run_id, discard=True)
    assert bench.cloud.count("delete_job") == 0
    bench.clock.time += 2000  # past the last moment at which the provider must have ended it
    assert bench.lifecycle().reconcile(record.run_id, discard=True).state == "closed"
    assert bench.leftovers() == 0


def test_outputs_of_an_expired_submission_are_deleted_only_on_request(bench: Bench) -> None:
    bench.cloud.fail("create_job", ProviderAmbiguous("provider_unclear", "x"))
    with pytest.raises(Uncertain):
        submitted(bench)
    (record,) = bench.lifecycle().ledger.all()
    bench.cloud.put(f"runs/{record.run_id}/out/task-0/files/a", b"x")
    bench.clock.time += 1000
    with pytest.raises(Uncertain, match="--discard-outputs"):
        bench.lifecycle().reconcile(record.run_id)
    assert bench.lifecycle().reconcile(record.run_id, discard=True).state == "closed"
    assert bench.leftovers() == 0


# --- the local folder ---------------------------------------------------------------------------


def test_planted_or_unrelated_folders_next_to_the_target_are_not_touched(bench: Bench) -> None:
    shared, victim = bench.folder / "shared", bench.folder / "victim"
    shared.mkdir()
    victim.mkdir()
    (shared / ".results.partial").symlink_to(victim)
    (shared / ".bluebox-partial-mine").mkdir()
    (shared / ".bluebox-partial-mine/keep").write_text("x")
    lifecycle = bench.lifecycle()
    record = lifecycle.submit(bench.request(), shared / "results")
    assert exit_code(lifecycle.finish(record.run_id)) == 0
    assert list(victim.iterdir()) == []
    assert (shared / ".results.partial").is_symlink()
    assert (shared / ".bluebox-partial-mine/keep").read_text() == "x"
    assert (shared / "results").is_dir()
    assert not (shared / "results").is_symlink()


def test_a_planted_link_at_the_target_is_not_followed(bench: Bench) -> None:
    record = submitted(bench)
    bench.out().symlink_to(bench.folder / "elsewhere")  # leads nowhere, so it does not "exist"
    held = bench.lifecycle().finish(record.run_id)
    assert held.state == "held"
    assert not (bench.folder / "elsewhere").exists()


def test_outputs_are_private_and_flushed_before_the_cloud_copies_are_deleted(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    bench.script.write_text(
        "import os,pathlib\nd=pathlib.Path(os.environ['BLUEBOX_OUTPUT_DIR'])/'a/b'\n"
        "d.mkdir(parents=True);(d/'c').write_text('1')"
    )
    events: list[str] = []
    real_fsync, real_call = os.fsync, bench.cloud._call

    def fsync(handle: int) -> None:
        events.append("file" if stat.S_ISREG(os.fstat(handle).st_mode) else "folder")
        real_fsync(handle)

    def call(method: str, action: Any) -> Any:
        events.append(method)
        return real_call(method, action)

    monkeypatch.setattr(module.os, "fsync", fsync)
    bench.cloud._call = call  # type: ignore[method-assign]
    old = os.umask(0)
    try:
        record = submitted(bench)
        assert exit_code(bench.lifecycle().finish(record.run_id)) == 0
    finally:
        os.umask(old)
    modes = {
        str(path.relative_to(bench.out())): stat.S_IMODE(path.stat().st_mode)
        for path in [bench.out(), *bench.out().rglob("*")]
    }
    assert modes == {
        ".": 0o700, "task-0": 0o700, "task-0/a": 0o700, "task-0/a/b": 0o700,
        "task-0/a/b/c": 0o600,
    }  # fmt: skip
    assert events.count("file") == 1
    assert events.count("folder") == 5, "each new folder, and the one that holds the result"
    last = max(index for index, event in enumerate(events) if event in ("file", "folder"))
    assert last < events.index("delete_job") < events.index("delete_object")


class Crash(BaseException):
    """Like a killed process."""


def killed_after_the_move(bench: Bench) -> Record:
    record = submitted(bench)
    lifecycle = bench.lifecycle()
    real = lifecycle.ledger.update

    def update(run_id: str, state: str | None = None, **data: Any) -> Record:
        if state == "collected":
            raise Crash
        return real(run_id, state, **data)

    lifecycle.ledger.update = update  # type: ignore[method-assign]
    with pytest.raises(Crash):
        lifecycle.finish(record.run_id)
    assert (bench.out() / "task-0/index.txt").exists()
    return record


def test_outputs_that_arrived_before_a_crash_are_accepted(bench: Bench) -> None:
    record = killed_after_the_move(bench)
    done = bench.lifecycle().finish(record.run_id)
    assert (done.state, exit_code(done)) == ("closed", 0)
    assert done.data["outputs"]["files"] == 1


@pytest.mark.parametrize("change", ["changed", "extra", "missing", "link"])
def test_a_folder_that_differs_after_a_crash_is_not_accepted(bench: Bench, change: str) -> None:
    record = killed_after_the_move(bench)
    path = bench.out() / "task-0/index.txt"
    if change == "changed":
        path.write_text("1")
    elif change == "extra":
        (bench.out() / "extra").write_text("1")
    elif change == "missing":
        path.unlink()
    else:
        path.rename(bench.folder / "moved")
        path.symlink_to(bench.folder / "moved")
    held = bench.lifecycle().finish(record.run_id)
    assert (held.state, exit_code(held)) == ("held", 20)
    assert "already exists" in held.data["outputs"]["problems"][0]
