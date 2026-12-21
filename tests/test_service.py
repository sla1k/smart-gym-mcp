"""service.py on a fake client: dry run, snapshot, ordered sends, verification, failures."""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from fakes import (
    HISTORY,
    SINGLE,
    FakeClient,
    account_client,
    catalog_exercise,
    routine_service,
)
from smartgym_mcp.api.client import ApiError, WriteOutcomeUnknown
from smartgym_mcp.diff import DiffError
from smartgym_mcp.inputs import (
    DesiredExercise,
    DesiredRoutine,
    ExerciseSpec,
    RoutineSpec,
    SetSpec,
)
from smartgym_mcp.lookups import RoutineNotFound
from smartgym_mcp.model import Routine
from smartgym_mcp.service import RoutineService
from smartgym_mcp.writes.common import WriteVerifyError, save_snapshot

NOW = datetime(2026, 10, 6, 10, 0, tzinfo=UTC)
FIRST_HASH = 26100600000001


BUNDLE = {
    300: catalog_exercise(300, "Shoulder Circling"),
    207: catalog_exercise(207, "Cable Chest Press"),
    20: catalog_exercise(20, "Plank"),
}


def test_snapshot_written_under_timestamped_folder(tmp_path: Path) -> None:
    """The fetched routine JSON is saved verbatim before a write."""
    raw = {"identifier": "3000001", "name": "FB-A — Return W1", "exercises": []}
    path = save_snapshot(tmp_path, raw, now=datetime(2026, 10, 6, 9, 30, 1, 5))
    assert path == tmp_path / "20261006-093001-000005" / "routine-3000001.json"
    assert json.loads(path.read_text(encoding="utf-8")) == raw
    assert "—" in path.read_text(encoding="utf-8")


def _raw_ex(
    ident: int,
    cat: int,
    group: int,
    idx: int,
    sets: list[tuple[int, float, float]],
    *,
    pause: str = "60",
    note: str | None = None,
    mode: str = "0",
) -> dict[str, Any]:
    return {
        "id": str(cat),
        "name": BUNDLE[cat].name,
        "identifier": str(ident),
        "uniqueHashID": str(ident),
        "idx": str(idx),
        "pause": pause,
        "note": note,
        "dateRemoved": None,
        "listGroup": str(group),
        "mode": mode,
        "sets": [
            {
                "identifier": str(sid),
                "uniqueHashID": str(sid),
                "firstValue": "1",
                "secondValue": str(r),
                "thirdValue": str(w),
                "type": "0",
                "index": str(i),
                "dateAdded": "2026-10-05 10:00:00",
                "dateRemoved": None,
                "dateLogged": None,
            }
            for i, (sid, r, w) in enumerate(sets)
        ],
    }


def _raw_routine(
    *exs: dict[str, Any],
    ident: str = "3000001",
    name: str = "ZZ-Svc",
    hashid: str = "26100500000001",
    goal: str = "",
    archived: str | None = None,
) -> dict[str, Any]:
    return {
        "identifier": ident,
        "uniqueHashID": hashid,
        "name": name,
        "days": "2,4,6",
        "goal": goal,
        "note": None,
        "number": "5",
        "dateArchived": archived,
        "dateRemoved": None,
        "exercises": list(exs),
    }


def _account(*routines: dict[str, Any]) -> dict[str, Any]:
    return {
        "code": "SUCCESS",
        "hasMore": False,
        "routines": list(routines),
        "histories": [],
        "equipmentLists": [],
    }


WARM = _raw_ex(10, 300, 1, 0, [(100, 10, 0)])
CHEST = _raw_ex(11, 207, 0, 1, [(110, 10, 40)])
BEFORE = _raw_routine(WARM, CHEST)


def _single(*bodies: dict[str, Any]) -> list[dict[str, Any]]:
    return [{"code": "SUCCESS", "routines": [b]} for b in bodies]


def _service(client: FakeClient, tmp_path: Path) -> RoutineService:
    return routine_service(client, tmp_path, BUNDLE.values(), now=NOW, first_hash=FIRST_HASH)


def _rest(seconds: int) -> Callable[[Routine], DesiredRoutine]:
    return lambda _r: DesiredRoutine(
        main=[DesiredExercise(exercise_id=11, rest_seconds=seconds)]
    )


def test_dry_run_sends_nothing(tmp_path: Path) -> None:
    client = account_client({HISTORY: _account(BEFORE), SINGLE: _single(BEFORE)})
    result = _service(client, tmp_path).edit("ZZ-Svc", _rest(90), dry_run=True)
    assert result.dry_run and result.requests == ["routine/update/"]
    assert client.sent == [] and result.snapshot is None


def test_apply_snapshots_sends_and_verifies(tmp_path: Path) -> None:
    after = _raw_routine(WARM, {**CHEST, "pause": "90"})
    client = account_client({HISTORY: _account(BEFORE), SINGLE: _single(BEFORE, after)})
    result = _service(client, tmp_path).edit("ZZ-Svc", _rest(90), dry_run=False)
    assert [path for path, _ in client.sent] == ["routine/update/"]
    assert json.loads(client.sent[0][1]["updateExercises"]) == [
        {"pause": "90", "exerciseID": 11}
    ]
    assert result.snapshot is not None
    assert json.loads(Path(result.snapshot).read_text(encoding="utf-8")) == BEFORE


def test_server_ignoring_the_edit_is_a_verify_error(tmp_path: Path) -> None:
    client = account_client({HISTORY: _account(BEFORE), SINGLE: _single(BEFORE, BEFORE)})
    with pytest.raises(WriteVerifyError, match="rest_seconds: expected 90, got 60"):
        _service(client, tmp_path).edit("ZZ-Svc", _rest(90), dry_run=False)


def test_server_losing_a_superset_is_a_verify_error(tmp_path: Path) -> None:
    linked = _raw_routine(WARM, {**CHEST, "mode": "1"}, _raw_ex(12, 207, 0, 2, [(120, 10, 0)]))
    after = copy.deepcopy(linked)
    after["exercises"][1] |= {"pause": "90", "mode": "0"}
    client = account_client({HISTORY: _account(linked), SINGLE: _single(linked, after)})
    desired = DesiredRoutine(
        main=[
            DesiredExercise(exercise_id=11, rest_seconds=90),
            DesiredExercise(exercise_id=12),
        ]
    )
    with pytest.raises(WriteVerifyError, match="superset_with_next: expected True, got False"):
        _service(client, tmp_path).edit("ZZ-Svc", lambda _r: desired, dry_run=False)


def test_server_losing_hiit_on_an_unlink_is_a_verify_error(tmp_path: Path) -> None:
    circuit = _raw_routine(
        WARM, {**CHEST, "mode": "3"}, _raw_ex(12, 207, 0, 2, [(120, 10, 0)])
    )
    after = copy.deepcopy(circuit)
    after["exercises"][1]["mode"] = "0"
    client = account_client({HISTORY: _account(circuit), SINGLE: _single(circuit, after)})
    unlink = DesiredExercise(exercise_id=11, superset_with_next=False)
    desired = DesiredRoutine(main=[unlink, DesiredExercise(exercise_id=12)])
    with pytest.raises(WriteVerifyError, match="hiit: expected True, got False"):
        _service(client, tmp_path).edit("ZZ-Svc", lambda _r: desired, dry_run=False)


def test_failure_after_first_request_keeps_class_and_reports_progress(tmp_path: Path) -> None:
    client = account_client(
        {HISTORY: _account(BEFORE), SINGLE: _single(BEFORE)},
        posts=[{"code": "SUCCESS"}, WriteOutcomeUnknown("timeout")],
    )
    build = lambda _r: DesiredRoutine(
        main=[DesiredExercise(exercise_id=11, rest_seconds=90, note="Slow")]
    )
    with pytest.raises(WriteOutcomeUnknown) as exc:
        _service(client, tmp_path).edit("ZZ-Svc", build, dry_run=False)
    message = str(exc.value)
    assert "Already sent: routine/update/" in message and "Snapshot" in message
    assert "Outcome unknown: routine/updateExercise/" in message
    assert [path for path, _ in client.sent] == ["routine/update/", "routine/updateExercise/"]


@pytest.mark.parametrize(
    ("pause_after", "verdict"),
    [("90", "the change landed."), ("60", "the change did not land.")],
)
def test_unknown_outcome_rereads_and_reports_whether_it_landed(
    tmp_path: Path, pause_after: str, verdict: str
) -> None:
    after = _raw_routine(WARM, {**CHEST, "pause": pause_after})
    client = account_client(
        {HISTORY: _account(BEFORE), SINGLE: _single(BEFORE, after)},
        posts=[WriteOutcomeUnknown("timeout")],
    )
    with pytest.raises(WriteOutcomeUnknown) as exc:
        _service(client, tmp_path).edit("ZZ-Svc", _rest(90), dry_run=False)
    message = str(exc.value)
    assert "Already sent: nothing" in message
    assert "Outcome unknown: routine/update/" in message and verdict in message
    assert "Not sent" not in message


def test_failed_first_request_lists_the_requests_never_sent(tmp_path: Path) -> None:
    client = account_client(
        {HISTORY: _account(BEFORE), SINGLE: _single(BEFORE)},
        posts=[ApiError("SmartGym answered 'FAIL'.")],
    )
    build = lambda _r: DesiredRoutine(
        main=[DesiredExercise(exercise_id=11, rest_seconds=90, note="Slow")]
    )
    with pytest.raises(ApiError) as exc:
        _service(client, tmp_path).edit("ZZ-Svc", build, dry_run=False)
    message = str(exc.value)
    assert "Already sent: nothing. Failed: routine/update/." in message
    assert "Not sent: routine/updateExercise/." in message
    assert [path for path, _ in client.sent] == ["routine/update/"]


def test_failed_second_request_keeps_class_message_and_reports_progress(
    tmp_path: Path,
) -> None:
    client = account_client(
        {HISTORY: _account(BEFORE), SINGLE: _single(BEFORE)},
        posts=[{"code": "SUCCESS"}, ApiError("SmartGym answered 'FAIL'.")],
    )
    build = lambda _r: DesiredRoutine(
        main=[DesiredExercise(exercise_id=11, rest_seconds=90, note="Slow")]
    )
    with pytest.raises(ApiError) as exc:
        _service(client, tmp_path).edit("ZZ-Svc", build, dry_run=False)
    assert type(exc.value) is ApiError
    message = str(exc.value)
    assert message.startswith("SmartGym answered 'FAIL'.")
    assert "Already sent: routine/update/" in message
    assert "Failed: routine/updateExercise/" in message
    assert "Not sent" not in message
    snapshot = next(tmp_path.rglob("routine-3000001.json"))
    assert str(snapshot) in message


def test_unknown_outcome_reports_partial_landing(tmp_path: Path) -> None:
    after = _raw_routine(WARM, {**CHEST, "pause": "90"})
    client = account_client(
        {HISTORY: _account(BEFORE), SINGLE: _single(BEFORE, after)},
        posts=[{"code": "SUCCESS"}, WriteOutcomeUnknown("timeout")],
    )
    build = lambda _r: DesiredRoutine(
        main=[DesiredExercise(exercise_id=11, rest_seconds=90, note="Slow")]
    )
    with pytest.raises(
        WriteOutcomeUnknown, match=r"landed only partially.*note: expected 'Slow'"
    ):
        _service(client, tmp_path).edit("ZZ-Svc", build, dry_run=False)


def test_edit_of_a_routine_the_server_lacks_sends_nothing(tmp_path: Path) -> None:
    client = account_client(
        {HISTORY: _account(BEFORE), SINGLE: {"code": "SUCCESS", "routines": []}}
    )
    with pytest.raises(RoutineNotFound, match="SmartGym has no routine with id 3000001"):
        _service(client, tmp_path).edit("ZZ-Svc", _rest(90), dry_run=False)
    assert client.sent == []


def test_failing_verification_read_reports_sent_requests_and_snapshot(tmp_path: Path) -> None:
    gone = {"code": "SUCCESS", "routines": []}
    client = account_client({HISTORY: _account(BEFORE), SINGLE: [*_single(BEFORE), gone]})
    with pytest.raises(RoutineNotFound) as exc:
        _service(client, tmp_path).edit("ZZ-Svc", _rest(90), dry_run=False)
    message = str(exc.value)
    assert "All requests were sent (routine/update/)" in message
    assert str(next(tmp_path.rglob("routine-3000001.json"))) in message


def test_mid_routine_add_sends_order_in_the_same_update(tmp_path: Path) -> None:
    plank = _raw_ex(555, 20, 1, 1, [(600, 30, 0)], pause="0")
    after = _raw_routine(WARM, plank, {**CHEST, "idx": "2"})
    client = account_client(
        {HISTORY: _account(BEFORE), SINGLE: _single(BEFORE, after)},
        posts=[
            {"code": "SUCCESS", "exercises": [{"original_id": FIRST_HASH, "server_id": "555"}]}
        ],
    )
    build = lambda _r: DesiredRoutine(
        warmup=[
            DesiredExercise(exercise_id=10),
            DesiredExercise(exercise="Plank", sets=[SetSpec(reps=30)]),
        ]
    )
    result = _service(client, tmp_path).edit("ZZ-Svc", build, dry_run=False)
    assert result.requests == ["routine/update/"]
    ((path, form),) = client.sent
    assert path == "routine/update/" and form["exercisesOrder"] == "10:0,11:2"
    (added,) = json.loads(form["exercises"])
    assert (added["idx"], added["listGroup"]) == (1, 1)


def test_pure_reorder_sends_order_in_the_structure_update(tmp_path: Path) -> None:
    row = _raw_ex(12, 20, 0, 2, [(120, 30, 0)])
    before = _raw_routine(WARM, CHEST, row)
    after = _raw_routine(WARM, {**CHEST, "idx": "2"}, {**row, "idx": "1"})
    client = account_client({HISTORY: _account(before), SINGLE: _single(before, after)})
    build = lambda _r: DesiredRoutine(
        main=[DesiredExercise(exercise_id=12), DesiredExercise(exercise_id=11)]
    )
    result = _service(client, tmp_path).edit("ZZ-Svc", build, dry_run=False)
    assert result.requests == ["routine/update/"]
    ((_, form),) = client.sent
    assert form["exercisesOrder"] == "10:0,12:1,11:2"


def test_section_move_is_sent_in_place(tmp_path: Path) -> None:
    after = _raw_routine(WARM, {**CHEST, "listGroup": "1"})
    client = account_client({HISTORY: _account(BEFORE), SINGLE: _single(BEFORE, after)})
    build = lambda _r: DesiredRoutine(
        warmup=[DesiredExercise(exercise_id=10), DesiredExercise(exercise_id=11)], main=[]
    )
    result = _service(client, tmp_path).edit("ZZ-Svc", build, dry_run=False)
    assert result.changes.removed == [] and result.changes.added == []
    ((_, form),) = client.sent
    assert json.loads(form["updateExercises"]) == [{"listGroup": "1", "exerciseID": 11}]
    assert "exercisesOrder" not in form


def test_nothing_to_change_sends_nothing(tmp_path: Path) -> None:
    client = account_client({HISTORY: _account(BEFORE), SINGLE: _single(BEFORE)})
    result = _service(client, tmp_path).edit("ZZ-Svc", _rest(60), dry_run=False)
    assert client.sent == [] and "Nothing to change" in result.notice


def test_create_rejects_existing_name(tmp_path: Path) -> None:
    client = account_client({HISTORY: _account(BEFORE)})
    spec = RoutineSpec(name="zz-svc", goal="G", exercises=[ExerciseSpec(exercise="Plank")])
    with pytest.raises(DiffError, match=r"\'zz-svc\' already exists — rename it\."):
        _service(client, tmp_path).create([spec], dry_run=True)


ARCHIVED = _raw_routine(
    ident="3000002", name="ZZ-Old", hashid="2", archived="2026-09-30 10:00:00"
)


def test_create_may_reuse_an_archived_routines_name(tmp_path: Path) -> None:
    created = _raw_routine(
        _raw_ex(902, 20, 0, 0, [(903, 30, 0)], pause="0"),
        ident="3000009",
        name="ZZ-Old",
        hashid=str(FIRST_HASH),
        goal="G",
    )
    created["days"] = ""
    client = account_client(
        {HISTORY: [_account(BEFORE, ARCHIVED), _account(BEFORE, ARCHIVED)]}
    )
    spec = RoutineSpec(
        name="zz-old",
        goal="G",
        exercises=[ExerciseSpec(exercise="Plank", sets=[SetSpec(reps=30)])],
    )
    plan = _service(client, tmp_path).create([spec], dry_run=True)
    assert plan.dry_run and [p.name for p in plan.plan] == ["zz-old"]

    spec = RoutineSpec(
        name="ZZ-Old",
        goal="G",
        exercises=[ExerciseSpec(exercise="Plank", sets=[SetSpec(reps=30)])],
    )
    client = account_client(
        {HISTORY: [_account(BEFORE, ARCHIVED), _account(BEFORE, ARCHIVED, created)]}
    )
    result = _service(client, tmp_path).create([spec], dry_run=False)
    assert [path for path, _ in client.sent] == ["routine/add/"]
    assert [(c.identifier, c.name) for c in result.created] == [(3000009, "ZZ-Old")]


def test_rename_onto_an_active_routines_name_is_rejected(tmp_path: Path) -> None:
    two = _raw_routine(ident="3000002", name="ZZ-Two", hashid="2")
    client = account_client({HISTORY: _account(BEFORE, two), SINGLE: _single(BEFORE)})
    with pytest.raises(DiffError, match=r"\'zz-two\' already exists — rename it\."):
        _service(client, tmp_path).edit(
            "ZZ-Svc", lambda _r: DesiredRoutine(name="zz-two"), dry_run=True
        )
    assert client.sent == []


@pytest.mark.parametrize("new_name", ["ZZ-Old", "zz-svc"], ids=["archived", "own-name-case"])
def test_rename_onto_an_archived_or_own_name_is_allowed(tmp_path: Path, new_name: str) -> None:
    client = account_client({HISTORY: _account(BEFORE, ARCHIVED), SINGLE: _single(BEFORE)})
    result = _service(client, tmp_path).edit(
        "ZZ-Svc", lambda _r: DesiredRoutine(name=new_name), dry_run=True
    )
    assert [c.new for c in result.changes.routine_changes] == [new_name]


def test_create_sends_sections_and_verifies(tmp_path: Path) -> None:
    created = _raw_routine(
        _raw_ex(900, 300, 1, 0, [(901, 10, 0)], pause="0"),
        _raw_ex(902, 20, 0, 1, [(903, 30, 0)], pause="0"),
        ident="3000009",
        name="ZZ-New",
        hashid=str(FIRST_HASH),
        goal="G",
    )
    created["days"] = ""
    client = account_client({HISTORY: [_account(BEFORE), _account(BEFORE, created)]})
    spec = RoutineSpec(
        name="ZZ-New",
        goal="G",
        warmup=[ExerciseSpec(exercise="Shoulder Circling", sets=[SetSpec(reps=10)])],
        exercises=[ExerciseSpec(exercise="Plank", sets=[SetSpec(reps=30)])],
    )
    result = _service(client, tmp_path).create([spec], dry_run=False)
    ((path, form),) = client.sent
    (payload,) = json.loads(form["routines"])
    assert path == "routine/add/" and payload["number"] == 6
    assert [e["listGroup"] for e in payload["exercises"]] == [1, 0]
    assert [(c.identifier, c.name) for c in result.created] == [(3000009, "ZZ-New")]


def test_create_rejects_a_superset_with_nothing_after_it(tmp_path: Path) -> None:
    client = account_client({HISTORY: _account(BEFORE)})
    linked = ExerciseSpec(exercise="Plank", superset_with_next=True)
    spec = RoutineSpec(
        name="ZZ-New", goal="G", warmup=[linked], exercises=[ExerciseSpec(exercise="Plank")]
    )
    with pytest.raises(DiffError, match="ZZ-New / warmup: 'Plank' is last in warmup"):
        _service(client, tmp_path).create([spec], dry_run=False)
    assert client.sent == []


def _created_with_days(server_days: str) -> dict[str, Any]:
    created = _raw_routine(
        _raw_ex(902, 20, 0, 0, [(903, 10, 0)], pause="0"),
        ident="3000009",
        name="ZZ-New",
        hashid=str(FIRST_HASH),
        goal="G",
    )
    created["days"] = server_days
    return created


def test_create_without_days_accepts_the_servers_default_days(tmp_path: Path) -> None:
    client = account_client(
        {HISTORY: [_account(BEFORE), _account(BEFORE, _created_with_days("0001"))]}
    )
    spec = RoutineSpec(name="ZZ-New", goal="G", exercises=[ExerciseSpec(exercise="Plank")])
    result = _service(client, tmp_path).create([spec], dry_run=False)
    ((_, form),) = client.sent
    (payload,) = json.loads(form["routines"])
    assert "days" not in payload
    assert [c.name for c in result.created] == ["ZZ-New"]


def test_create_with_blank_days_accepts_the_servers_default_days(tmp_path: Path) -> None:
    client = account_client(
        {HISTORY: [_account(BEFORE), _account(BEFORE, _created_with_days("0001"))]}
    )
    spec = RoutineSpec(
        name="ZZ-New", goal="G", days=[], exercises=[ExerciseSpec(exercise="Plank")]
    )
    result = _service(client, tmp_path).create([spec], dry_run=False)
    assert [c.name for c in result.created] == ["ZZ-New"]


def test_create_with_days_still_verifies_them(tmp_path: Path) -> None:
    client = account_client(
        {HISTORY: [_account(BEFORE), _account(BEFORE, _created_with_days("0001"))]}
    )
    spec = RoutineSpec(
        name="ZZ-New", goal="G", days=[2, 4], exercises=[ExerciseSpec(exercise="Plank")]
    )
    with pytest.raises(WriteVerifyError, match="days: expected '2,4', got '0001'"):
        _service(client, tmp_path).create([spec], dry_run=False)


def test_create_without_days_still_verifies_the_other_fields(tmp_path: Path) -> None:
    created = _created_with_days("0001")
    created["name"] = "ZZ-Other"
    client = account_client({HISTORY: [_account(BEFORE), _account(BEFORE, created)]})
    spec = RoutineSpec(name="ZZ-New", goal="G", exercises=[ExerciseSpec(exercise="Plank")])
    with pytest.raises(WriteVerifyError, match="name: expected 'ZZ-New'") as exc:
        _service(client, tmp_path).create([spec], dry_run=False)
    assert "days" not in str(exc.value)


def test_editing_a_routine_with_server_default_days_keeps_them(tmp_path: Path) -> None:
    before = {**BEFORE, "days": "0001"}
    after = {**before, "note": "Heavy"}
    client = account_client({HISTORY: _account(before), SINGLE: _single(before, after)})
    result = _service(client, tmp_path).edit(
        "ZZ-Svc", lambda _r: DesiredRoutine(note="Heavy"), dry_run=False
    )
    assert result.changes.expected.days == "0001"
    ((path, form),) = client.sent
    assert path == "routine/update/"
    assert form["days"] == "0001" and form["note"] == "Heavy"


def test_archive_and_skip_already_archived(tmp_path: Path) -> None:
    old = _raw_routine(
        ident="3000002", name="ZZ-Old", hashid="2", archived="2026-09-30 10:00:00"
    )
    archived_now = {**BEFORE, "dateArchived": "2026-10-06 10:00:00"}
    client = account_client({HISTORY: [_account(BEFORE, old), _account(archived_now, old)]})
    result = _service(client, tmp_path).set_archived(
        ["ZZ-Svc", "ZZ-Old"], archived=True, dry_run=False
    )
    assert client.sent == [("routine/archive/", {"routinesIDs": "3000001"})]
    assert [r.name for r in result.routines] == ["ZZ-Svc"]
    assert [r.name for r in result.skipped] == ["ZZ-Old"]


def test_unarchive_of_a_nameless_routine_asks_for_a_name_first(tmp_path: Path) -> None:
    nameless = _raw_routine(ident="3000002", name="", hashid="2", archived="2026-09-30")
    client = account_client({HISTORY: [_account(BEFORE, nameless)]})
    with pytest.raises(DiffError, match=r"id=3000002 has no name"):
        _service(client, tmp_path).set_archived([3000002], archived=False, dry_run=True)
    assert client.sent == []


def test_archive_not_reflected_is_a_verify_error(tmp_path: Path) -> None:
    client = account_client({HISTORY: _account(BEFORE)})
    with pytest.raises(WriteVerifyError, match="ZZ-Svc"):
        _service(client, tmp_path).set_archived(["ZZ-Svc"], archived=True, dry_run=False)


def test_create_with_unknown_outcome_rereads_and_reports(tmp_path: Path) -> None:
    created = _raw_routine(
        _raw_ex(902, 20, 0, 0, [(903, 30, 0)], pause="0"),
        ident="3000009",
        name="ZZ-New",
        hashid=str(FIRST_HASH),
        goal="G",
    )
    client = account_client(
        {HISTORY: [_account(BEFORE), _account(BEFORE, created)]},
        posts=[WriteOutcomeUnknown("timeout")],
    )
    spec = RoutineSpec(name="ZZ-New", goal="G", exercises=[ExerciseSpec(exercise="Plank")])
    with pytest.raises(WriteOutcomeUnknown) as exc:
        _service(client, tmp_path).create([spec], dry_run=False)
    message = str(exc.value)
    assert "Outcome unknown: routine/add/" in message
    assert "Re-read: created 'ZZ-New' (id 3000009)" in message


def test_failing_create_verification_read_keeps_class_and_reports_what_was_sent(
    tmp_path: Path,
) -> None:
    client = account_client(
        {HISTORY: [_account(BEFORE), ApiError("SmartGym answered 'FAIL'.")]}
    )
    spec = RoutineSpec(name="ZZ-New", goal="G", exercises=[ExerciseSpec(exercise="Plank")])
    with pytest.raises(ApiError) as exc:
        _service(client, tmp_path).create([spec], dry_run=False)
    assert type(exc.value) is ApiError
    message = str(exc.value)
    assert message.startswith("SmartGym answered 'FAIL'.")
    assert "routine/add/ was sent and accepted, but re-reading to verify failed" in message
    assert "'ZZ-New'" in message
    assert [path for path, _ in client.sent] == ["routine/add/"]


@pytest.mark.parametrize("archived", [True, False], ids=["archive", "unarchive"])
def test_failing_archive_verification_read_keeps_class_and_reports_what_was_sent(
    tmp_path: Path, archived: bool
) -> None:
    routine = BEFORE if archived else ARCHIVED
    client = account_client({HISTORY: [_account(routine), WriteOutcomeUnknown("timeout")]})
    with pytest.raises(WriteOutcomeUnknown) as exc:
        _service(client, tmp_path).set_archived(
            [routine["name"]], archived=archived, dry_run=False
        )
    path = "routine/archive/" if archived else "routine/unarchive/"
    message = str(exc.value)
    assert f"{path} was sent and accepted, but re-reading to verify failed" in message
    assert f"Sent: {path} ({routine['name']})" in message


def test_archive_failure_reports_what_was_already_sent(tmp_path: Path) -> None:
    two = _raw_routine(ident="3000002", name="ZZ-Two", hashid="2")
    three = _raw_routine(ident="3000003", name="ZZ-Three", hashid="3")
    client = account_client(
        {HISTORY: _account(BEFORE, two, three)},
        posts=[{"code": "SUCCESS"}, ApiError("SmartGym answered 'FAIL'.")],
    )
    with pytest.raises(ApiError) as exc:
        _service(client, tmp_path).set_archived(
            ["ZZ-Svc", "ZZ-Two", "ZZ-Three"], archived=True, dry_run=False
        )
    message = str(exc.value)
    assert "Already sent: routine/archive/ (ZZ-Svc)" in message
    assert "Failed: routine/archive/ (ZZ-Two)" in message
    assert "Not sent: routine/archive/ (ZZ-Three)." in message
    assert len(client.sent) == 2


# The three writes share one send → re-read pipeline; these pin its full wording.
def test_edit_with_unknown_outcome_and_failing_reread_says_it_cannot_tell(
    tmp_path: Path,
) -> None:
    client = account_client(
        {HISTORY: _account(BEFORE), SINGLE: [*_single(BEFORE), ApiError("down")]},
        posts=[WriteOutcomeUnknown("timeout")],
    )
    with pytest.raises(WriteOutcomeUnknown) as exc:
        _service(client, tmp_path).edit("ZZ-Svc", _rest(90), dry_run=False)
    message = str(exc.value)
    assert message.startswith(
        "timeout Already sent: nothing. Outcome unknown: routine/update/. Re-reading "
        "failed, so whether the change landed is unknown. Snapshot of the routine before "
        "this edit: "
    )
    assert message.endswith(". Re-read the routine before retrying.")


def test_create_with_unknown_outcome_and_failing_reread_says_it_cannot_tell(
    tmp_path: Path,
) -> None:
    client = account_client(
        {HISTORY: [_account(BEFORE), ApiError("down")]},
        posts=[WriteOutcomeUnknown("timeout")],
    )
    spec = RoutineSpec(name="ZZ-New", goal="G", exercises=[ExerciseSpec(exercise="Plank")])
    with pytest.raises(WriteOutcomeUnknown) as exc:
        _service(client, tmp_path).create([spec], dry_run=False)
    assert str(exc.value) == (
        "timeout Already sent: nothing. Outcome unknown: routine/add/. Re-reading failed, "
        "so whether the change landed is unknown. Re-read the routines before retrying."
    )


def test_archive_with_unknown_outcome_rereads_and_reports_the_state(tmp_path: Path) -> None:
    client = account_client(
        {HISTORY: _account(BEFORE)}, posts=[WriteOutcomeUnknown("timeout")]
    )
    with pytest.raises(WriteOutcomeUnknown) as exc:
        _service(client, tmp_path).set_archived(["ZZ-Svc"], archived=True, dry_run=False)
    assert str(exc.value) == (
        "timeout Already sent: nothing. Outcome unknown: routine/archive/ (ZZ-Svc). "
        "Re-read: now archived: none. Re-read the routines before retrying."
    )
