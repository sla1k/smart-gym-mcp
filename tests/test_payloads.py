"""payloads.py: routine/add/ JSON in the app's captured shape + archive forms."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest
from pydantic import ValidationError

from fakes import (
    EDIT,
    TZ,
    UPDATE,
    app_form,
    by_id,
    counter_mint,
    exercise_catalog,
    kept,
    routine_exercise,
)
from smartgym_mcp.catalog import CatalogExercise
from smartgym_mcp.diff import ChangeSet, diff_routine
from smartgym_mcp.inputs import (
    DesiredExercise,
    DesiredRoutine,
    ExerciseSpec,
    RoutineSpec,
    SetSpec,
)
from smartgym_mcp.matching import ExerciseCatalog
from smartgym_mcp.model import Routine, RoutineExercise, Section, TemplateSet
from smartgym_mcp.payloads import (
    Mint,
    add_routines_form,
    archive_form,
    encode_change,
    mint_unique_hashid,
    new_routine_payload,
    unarchive_form,
)

MADRID = timezone(timedelta(hours=2))
NOW = datetime(2026, 10, 5, 13, 30, 15, tzinfo=MADRID)
FIRST_HASH = 26100500000001

PUSH_UP = CatalogExercise(
    id=194,
    name="Push Up",
    type=1,
    category=11,
    sub_categories="9,12",
    two_sides=0,
    stretch=0,
    equipment_ids=(),
    images=("0194-1", "0194-2", "", "", "", ""),
)
BAND = CatalogExercise(
    id=363,
    name="Resistance Band Pull Apart",
    type=0,
    category=5,
    sub_categories="101",
    two_sides=0,
    stretch=0,
    equipment_ids=("38",),
    images=("0363-1", "0363-2", "", "", "", ""),
)


def _counter() -> Mint:
    return counter_mint(FIRST_HASH)


def test_new_routine_payload_matches_captured_shape() -> None:
    spec = RoutineSpec(
        name="ZZ-FB — Test",
        goal="G",
        days=[2, 3],
        note="note",
        exercises=[
            ExerciseSpec(
                exercise="Push Up",
                rest_seconds=60,
                sets=[SetSpec(reps=10), SetSpec(reps=8.5, weight_kg=12.5)],
            ),
            ExerciseSpec(exercise="band", note="per arm"),
        ],
    )
    p = new_routine_payload(spec, [PUSH_UP, BAND], number=21, now=NOW, mint=_counter())

    assert {
        k: p[k]
        for k in (
            "name",
            "days",
            "goal",
            "note",
            "number",
            "reference",
            "hasSynced",
            "migratedSets",
            "uniqueHashID",
            "dateCreated",
        )
    } == {
        "name": "ZZ-FB — Test",
        "days": "2,3",
        "goal": "G",
        "note": "note",
        "number": 21,
        "reference": 0,
        "hasSynced": 0,
        "migratedSets": 1,
        "uniqueHashID": 26100500000001,
        "dateCreated": "2026-10-04T22:00:00",  # local midnight, sent as UTC
    }
    assert "identifier" not in p

    push, band = p["exercises"]
    assert {
        k: push[k]
        for k in (
            "id",
            "genericID",
            "name",
            "idx",
            "index",
            "pause",
            "type",
            "category",
            "subCategories",
            "twoSides",
            "stretch",
            "isStretch",
            "isCustom",
            "requiresBands",
            "isSingleWeight",
            "listGroup",
            "mode",
            "totalSets",
            "totalRealSets",
            "firstImage",
            "sixthImage",
            "dateAdded",
        )
    } == {
        "id": 194,
        "genericID": 194,
        "name": "Push Up",
        "idx": 0,
        "index": 0,
        "pause": 60,
        "type": 1,
        "category": 11,
        "subCategories": "9,12",
        "twoSides": 0,
        "stretch": 0,
        "isStretch": False,
        "isCustom": 0,
        "requiresBands": False,
        "isSingleWeight": 0,
        "listGroup": 0,
        "mode": 0,
        "totalSets": 2,
        "totalRealSets": 2,
        "firstImage": "0194-1",
        "sixthImage": "",
        "dateAdded": "2026-10-05T11:30:15",
    }
    assert "note" not in push and "identifier" not in push and "routineID" not in push
    assert push["sets"] == [
        {
            "index": 0,
            "type": 0,
            "firstValue": 1,
            "secondValue": 10,
            "thirdValue": 0,
            "uniqueHashID": 26100500000003,
            "dateAdded": "2026-10-05T11:30:15",
        },
        {
            "index": 1,
            "type": 0,
            "firstValue": 1,
            "secondValue": 8.5,
            "thirdValue": 12.5,
            "uniqueHashID": 26100500000004,
            "dateAdded": "2026-10-05T11:30:15",
        },
    ]
    assert band["requiresBands"] is True
    assert band["note"] == "per arm"
    assert band["pause"] == 0
    assert [(s["secondValue"], s["thirdValue"]) for s in band["sets"]] == [(10, 0)]


def test_add_routines_form_is_utf8_json() -> None:
    form = add_routines_form([{"name": "FB-A — Return W1"}], timezone="Europe/Madrid")
    assert form["timezone"] == "Europe/Madrid"
    assert json.loads(form["routines"]) == [{"name": "FB-A — Return W1"}]
    assert "—" in form["routines"]  # not —-escaped


def test_archive_forms() -> None:
    assert archive_form(3681004) == {"routinesIDs": "3681004"}
    assert unarchive_form(3681004) == {"routineID": "3681004"}


def test_mint_unique_hashid_shape() -> None:
    h = mint_unique_hashid(datetime(2026, 10, 5, tzinfo=UTC))
    assert str(h).startswith("261005") and len(str(h)) == 14


JSON_FIELDS = {"exercises", "updateExercises", "routines"}
ABDOMINAL = CatalogExercise(
    id=22,
    name="Abdominal 4 points Drawing In",
    type=1,
    category=1,
    sub_categories="",
    two_sides=0,
    stretch=0,
    equipment_ids=(),
    images=("0022-1", "0022-2", "", "", "", ""),
)
CATALOG = exercise_catalog(
    (194, "Push Up"), (20, "Plank"), (207, "Cable Chest Press"), (256, "Ab Machine")
).extended([ABDOMINAL])


def _norm(form: dict[str, str]) -> dict[str, Any]:
    return {k: json.loads(v) if k in JSON_FIELDS else v for k, v in form.items()}


def _ex(
    ident: int,
    cat: int,
    name: str,
    idx: int,
    *,
    rest: int = 15,
    sets: tuple[TemplateSet, ...] = (),
) -> RoutineExercise:
    return routine_exercise(
        ident, catalog_id=cat, name=name, index=idx, rest_seconds=rest, template_sets=sets
    )


def _routine(
    *exs: RoutineExercise,
    name: str = "ZZ-SPIKE2",
    days: str | None = "2,4,6",
    goal: str | None = "changed goal",
    note: str | None = None,
) -> Routine:
    return Routine(
        identifier=3681209,
        unique_hashid=26100512239894,
        name=name,
        days=days,
        goal=goal,
        note=note,
        number=17,
        archived=False,
        removed=False,
        exercises=list(exs),
    )


SPIKE = (
    _ex(34048391, 194, "Push Up", 0),
    _ex(34048392, 20, "Plank", 1),
    _ex(34048393, 207, "Cable Chest Press", 2),
)


def _ts(ident: int, hashid: int, idx: int, reps: float, kg: float, added: str) -> TemplateSet:
    return TemplateSet(
        identifier=ident,
        unique_hashid=hashid,
        index=idx,
        reps=reps,
        weight_kg=kg,
        date_added=added,
    )


AB3 = (
    _ts(149091969, 26100557160269, 0, 15, 36, "2026-10-05 15:16:23"),
    _ts(149091970, 26100549229340, 1, 15, 36, "2026-10-05 15:16:23"),
    _ts(149091971, 26100526419289, 2, 15, 36, "2026-10-05 15:16:23"),
)
AB_FOURTH = _ts(149092034, 26100568239109, 3, 10, 32, "2026-10-05 15:17:10")


def _encode(
    current: Routine, desired: DesiredRoutine, mint: Mint | None = None
) -> tuple[ChangeSet, dict[str, dict[str, str]]]:
    change = diff_routine(current, desired, CATALOG)
    requests = dict(
        encode_change(change, current, timezone=TZ, now=NOW, mint=mint or _counter())
    )
    return change, requests


def _main(*items: DesiredExercise | int) -> DesiredRoutine:
    return DesiredRoutine(
        main=[
            i if isinstance(i, DesiredExercise) else DesiredExercise(exercise_id=i)
            for i in items
        ]
    )


def test_update_rest_matches_capture() -> None:
    rest = DesiredExercise(exercise_id=34048393, rest_seconds=30)
    _, requests = _encode(_routine(*SPIKE), _main(34048391, 34048392, rest))
    assert _norm(requests[UPDATE]) == app_form("update_rest")
    assert list(requests) == [UPDATE]


def test_reorder_is_a_structure_form_with_only_the_order_matching_capture() -> None:
    _, requests = _encode(_routine(*SPIKE), _main(34048393, 34048391, 34048392))
    assert list(requests) == [UPDATE]
    assert _norm(requests[UPDATE]) == app_form("update_reorder")


def test_remove_exercise_matches_capture() -> None:
    extra = _ex(34048426, 22, "Abdominal 4 points Drawing In", 3)
    change, requests = _encode(_routine(*SPIKE, extra), _main(34048391, 34048392, 34048393))
    assert _norm(requests[UPDATE]) == app_form("update_remove_exercise")
    assert change.final_order is None


@pytest.mark.parametrize(
    ("fixture", "before", "desired"),
    [
        (
            "update_rename",
            {"name": "ZZ-SPIKE", "days": None, "goal": "asd"},
            DesiredRoutine(name="ZZ-SPIKE2"),
        ),
        ("update_days", {"days": None, "goal": "asd"}, DesiredRoutine(days=[2, 4, 6])),
        (  # the same days in another order, repeated: the same request
            "update_days",
            {"days": None, "goal": "asd"},
            DesiredRoutine.model_validate({"days": [6, 2, 4, 2]}),
        ),
        ("update_goal", {"goal": "asd"}, DesiredRoutine(goal="changed goal")),
        ("update_note", {}, DesiredRoutine(note="changed routine note")),
    ],
)
def test_routine_field_edits_match_capture(
    fixture: str, before: dict[str, str | None], desired: DesiredRoutine
) -> None:
    _, requests = _encode(_routine(*SPIKE, **before), desired)  # type: ignore[arg-type]
    assert _norm(requests[UPDATE]) == app_form(fixture)


def test_days_go_on_the_wire_as_the_apps_comma_list() -> None:
    _, requests = _encode(_routine(*SPIKE, days=None), DesiredRoutine(days=[2, 4, 6]))
    assert requests[UPDATE]["days"] == "2,4,6"
    _, requests = _encode(_routine(*SPIKE), DesiredRoutine(days=[]))
    assert requests[UPDATE]["days"] == ""


def test_exercise_note_goes_to_update_exercise_matching_capture() -> None:
    note = DesiredExercise(exercise_id=34048393, note="cahnge note")
    _, requests = _encode(_routine(*SPIKE), _main(34048391, 34048392, note))
    assert list(requests) == [EDIT]
    assert _norm(requests[EDIT]) == app_form("update_exercise_note")


def test_add_set_matches_capture() -> None:
    current = _routine(_ex(34048425, 256, "Ab Machine", 0, sets=AB3))
    sets = [SetSpec(reps=15, weight_kg=36)] * 3 + [SetSpec(reps=10, weight_kg=32)]
    _, requests = _encode(
        current,
        _main(DesiredExercise(exercise_id=34048425, sets=sets)),
        mint=lambda _now: 26100568239109,
    )
    assert _norm(requests[EDIT]) == app_form("update_add_set")


def test_change_set_matches_capture() -> None:
    current = _routine(_ex(34048425, 256, "Ab Machine", 0, sets=(*AB3, AB_FOURTH)))
    sets = [SetSpec(reps=15, weight_kg=36)] * 2 + [
        SetSpec(reps=5, weight_kg=6),
        SetSpec(reps=10, weight_kg=32),
    ]
    _, requests = _encode(current, _main(DesiredExercise(exercise_id=34048425, sets=sets)))
    assert _norm(requests[EDIT]) == app_form("update_change_set")


def test_remove_set_matches_capture() -> None:
    third = _ts(149091971, 26100526419289, 2, 5, 6, "2026-10-05 15:16:23")
    current = _routine(_ex(34048425, 256, "Ab Machine", 0, sets=(*AB3[:2], third, AB_FOURTH)))
    sets = [SetSpec(reps=15, weight_kg=36)] * 2 + [SetSpec(reps=5, weight_kg=6)]
    _, requests = _encode(current, _main(DesiredExercise(exercise_id=34048425, sets=sets)))
    assert _norm(requests[EDIT]) == app_form("update_remove_set")


def test_add_exercise_matches_capture_shape() -> None:
    new = DesiredExercise(
        exercise="Abdominal 4 points Drawing In", rest_seconds=0, sets=[SetSpec(reps=1)]
    )
    change, requests = _encode(_routine(*SPIKE), _main(34048391, 34048392, 34048393, new))
    app = app_form("update_add_exercise")
    ours = _norm(requests[UPDATE])
    assert {k: v for k, v in ours.items() if k != "exercises"} == {
        k: v for k, v in app.items() if k != "exercises"
    }
    (app_ex,) = app["exercises"]
    (our_ex,) = ours["exercises"]
    assert set(app_ex) - set(our_ex) == {"identifier"}
    assert set(our_ex) - set(app_ex) <= {"subCategories", "mode"}  # both accepted in S6
    for key in (
        "id",
        "genericID",
        "name",
        "idx",
        "index",
        "pause",
        "listGroup",
        "routineID",
        "type",
        "category",
        "isCustom",
        "isSingleWeight",
        "requiresBands",
        "isStretch",
        "stretch",
        "twoSides",
        "firstImage",
        "secondImage",
    ):
        assert our_ex[key] == app_ex[key], key
    assert set(our_ex["sets"][0]) == set(app_ex["sets"][0])
    assert change.final_order is None


def test_mid_routine_add_carries_the_kept_order_in_the_same_request() -> None:
    new = DesiredExercise(exercise="Abdominal 4 points Drawing In")
    _, requests = _encode(_routine(*SPIKE), _main(34048391, new, 34048392, 34048393))
    form = _norm(requests[UPDATE])
    assert form["exercises"][0]["idx"] == 1
    assert form["exercisesOrder"] == "34048391:0,34048392:2,34048393:3"


def test_cleared_routine_note_is_sent_as_empty_string() -> None:
    _, requests = _encode(_routine(*SPIKE, note="old"), DesiredRoutine(note=""))
    assert requests[UPDATE]["note"] == ""


def test_create_payload_sections_set_list_group_and_global_idx() -> None:
    spec = RoutineSpec(
        name="ZZ-Sections",
        goal="G",
        warmup=[ExerciseSpec(exercise="band")],
        exercises=[ExerciseSpec(exercise="Push Up")],
        cooldown=[ExerciseSpec(exercise="band")],
    )
    p = new_routine_payload(spec, [BAND, PUSH_UP, BAND], number=1, now=NOW, mint=_counter())
    assert [(e["name"], e["listGroup"], e["idx"]) for e in p["exercises"]] == [
        ("Resistance Band Pull Apart", 1, 0),
        ("Push Up", 0, 1),
        ("Resistance Band Pull Apart", 2, 2),
    ]


def test_create_payload_omits_unset_days_and_note() -> None:
    spec = RoutineSpec(name="ZZ", goal="G", exercises=[ExerciseSpec(exercise="Push Up")])
    p = new_routine_payload(spec, [PUSH_UP], number=1, now=NOW, mint=_counter())
    assert not {"days", "note"} & p.keys()
    assert "null" not in json.dumps(p)


def test_create_payload_omits_blank_days_and_note() -> None:
    spec = RoutineSpec(
        name="ZZ", days=[], goal="G", note="", exercises=[ExerciseSpec(exercise="Push Up")]
    )
    p = new_routine_payload(spec, [PUSH_UP], number=1, now=NOW, mint=_counter())
    assert not {"days", "note"} & p.keys()


def test_create_payload_carries_days_goal_and_note_when_set() -> None:
    spec = RoutineSpec(
        name="ZZ",
        days=[4, 2],
        goal="strength",
        note="n",
        exercises=[ExerciseSpec(exercise="Push Up")],
    )
    p = new_routine_payload(spec, [PUSH_UP], number=1, now=NOW, mint=_counter())
    assert (p["days"], p["goal"], p["note"]) == ("2,4", "strength", "n")


def test_create_payload_rejects_misaligned_catalog_entries() -> None:
    spec = RoutineSpec(name="ZZ", goal="G", exercises=[ExerciseSpec(exercise="Push Up")])
    with pytest.raises(ValueError, match="catalog entries"):
        new_routine_payload(spec, [PUSH_UP, BAND], number=1, now=NOW)


def test_exercise_spec_rejects_empty_sets() -> None:
    with pytest.raises(ValidationError):
        ExerciseSpec(exercise="Push Up", sets=[])


# S7 probes on ZZ-S7 (spec §10.3): hand-built requests the server accepted, read back after each.
S7_ROUTINE = 3681558
SC, AB, BR, PU, CAS = 34052112, 34052309, 34052411, 34052444, 34052451
S7_EXERCISES = {
    SC: (507, "Shoulder Circling"),
    AB: (256, "Ab Machine"),
    BR: (140, "Bridge"),
    PU: (194, "Push Up"),
    CAS: (533, "Cross Arm Stretch"),
}


def _sx(ident: int, section: Section, idx: int, note: str | None = None) -> RoutineExercise:
    cat, name = S7_EXERCISES.get(ident, (194, f"Ex {ident}"))
    return routine_exercise(
        ident,
        catalog_id=cat,
        name=name,
        section=section,
        index=idx,
        rest_seconds=30,
        note=note,
    )


def _s7(*layout: tuple[int, Section]) -> Routine:
    """ZZ-S7 right before a probe; `idx` runs 0..n-1 in the listed order."""
    return Routine(
        identifier=S7_ROUTINE,
        unique_hashid=1,
        name="ZZ-S7",
        days="2,3",
        goal="S7 capture",
        note=None,
        number=1,
        archived=False,
        removed=False,
        exercises=[_sx(i, sec, idx) for idx, (i, sec) in enumerate(layout)],
    )


def test_move_main_to_warmup_matches_capture() -> None:
    change, requests = _encode(
        _s7((AB, "main"), (SC, "main")), DesiredRoutine(warmup=by_id(SC))
    )
    assert change.final_order == kept(SC, AB)
    assert list(requests) == [UPDATE]
    assert _norm(requests[UPDATE]) == app_form("update_move_to_warmup")


def test_move_main_to_cooldown_matches_capture() -> None:
    change, requests = _encode(
        _s7((SC, "warmup"), (AB, "main")), DesiredRoutine(cooldown=by_id(AB))
    )
    assert change.final_order is None
    assert _norm(requests[UPDATE]) == app_form("update_move_to_cooldown")


def test_reorder_inside_warmup_matches_capture() -> None:
    current = _s7((SC, "warmup"), (BR, "warmup"), (PU, "main"), (AB, "cooldown"))
    _, requests = _encode(current, DesiredRoutine(warmup=by_id(BR, SC)))
    assert list(requests) == [UPDATE]
    assert _norm(requests[UPDATE]) == app_form("update_reorder_warmup")


def test_remove_two_matches_capture() -> None:
    current = _s7(
        (BR, "warmup"), (SC, "warmup"), (PU, "main"), (AB, "cooldown"), (CAS, "cooldown")
    )
    change, requests = _encode(current, DesiredRoutine(warmup=by_id(BR), cooldown=by_id(CAS)))
    assert change.final_order is None  # gaps stay, as the app leaves them
    assert _norm(requests[UPDATE]) == app_form("update_remove_two")


@pytest.mark.parametrize(
    ("fixture", "before", "note"),
    [("update_set_note", None, "x"), ("update_clear_note", "x", "")],
)
def test_exercise_note_set_and_clear_match_capture(
    fixture: str, before: str | None, note: str
) -> None:
    current = _s7((PU, "main")).model_copy(update={"exercises": [_sx(PU, "main", 0, before)]})
    _, requests = _encode(
        current, DesiredRoutine(main=[DesiredExercise(exercise_id=PU, note=note)])
    )
    assert list(requests) == [EDIT]
    assert _norm(requests[EDIT]) == app_form(fixture)


def test_rest_and_move_merge_into_one_entry() -> None:
    current = _s7((SC, "warmup"), (AB, "main"))
    desired = DesiredRoutine(
        warmup=[
            DesiredExercise(exercise_id=SC),
            DesiredExercise(exercise_id=AB, rest_seconds=45),
        ]
    )
    _, requests = _encode(current, desired)
    assert _norm(requests[UPDATE])["updateExercises"] == [
        {"exerciseID": AB, "pause": "45", "listGroup": "1"}
    ]


def _app_added(fixture: str) -> tuple[dict[str, Any], dict[str, Any], CatalogExercise]:
    app = app_form(fixture)
    (app_ex,) = app["exercises"]
    images = ("first", "second", "third", "fourth", "fifth", "sixth")
    cat = CatalogExercise(
        id=int(app_ex["id"]),
        name=str(app_ex["name"]),
        type=int(app_ex["type"]),
        category=int(app_ex["category"]),
        sub_categories=str(app_ex.get("subCategories", "")),
        two_sides=int(app_ex["twoSides"]),
        stretch=int(app_ex["stretch"]),
        equipment_ids=("38",) if app_ex["requiresBands"] else (),
        images=tuple(str(app_ex.get(f"{n}Image", "")) for n in images),  # type: ignore[arg-type]
    )
    return app, app_ex, cat


def _new_like(app_ex: dict[str, Any]) -> DesiredExercise:
    return DesiredExercise(
        exercise=str(app_ex["name"]),
        rest_seconds=int(app_ex["pause"]),
        note=app_ex.get("note"),
        sets=[
            SetSpec(reps=s["secondValue"], weight_kg=s["thirdValue"]) for s in app_ex["sets"]
        ],
    )


@pytest.mark.parametrize(
    ("fixture", "layout", "section", "kept", "ordered"),
    [
        ("update_add_to_warmup", ((SC, "warmup"), (AB, "cooldown")), "warmup", (SC,), True),
        (
            "update_add_main_before_cooldown",
            ((SC, "warmup"), (BR, "warmup"), (AB, "cooldown")),
            "main",
            (),
            True,
        ),
        (
            "update_add_to_cooldown",
            ((BR, "warmup"), (SC, "warmup"), (PU, "main"), (AB, "cooldown")),
            "cooldown",
            (AB,),
            False,
        ),
    ],
)
def test_add_into_section_matches_capture_exactly(
    fixture: str,
    layout: tuple[tuple[int, Section], ...],
    section: Section,
    kept: tuple[int, ...],
    ordered: bool,
) -> None:
    """The probe's minted hashids and timestamp are replayed, so the whole form must match."""
    app, app_ex, cat = _app_added(fixture)
    sets: list[dict[str, Any]] = app_ex["sets"]
    minted = iter([int(app_ex["uniqueHashID"]), *(int(s["uniqueHashID"]) for s in sets)])
    now = datetime.fromisoformat(str(app_ex["dateAdded"])).replace(tzinfo=UTC)
    current = _s7(*layout)
    desired = DesiredRoutine.model_validate({section: [*by_id(*kept), _new_like(app_ex)]})
    change = diff_routine(current, desired, ExerciseCatalog([cat]))
    requests = dict(
        encode_change(
            change,
            current,
            timezone=TZ,
            now=now,
            mint=lambda _now: next(minted),
        )
    )
    assert (change.final_order is not None) == ordered
    assert _norm(requests[UPDATE]) == app


def test_app_add_at_top_of_main_matches_capture() -> None:
    """A real in-app capture: the app's JSON differs in keys we never send (identifier)."""
    app, app_ex, cat = _app_added("update_add_first_app")
    current = _s7((SC, "main"))
    desired = DesiredRoutine(main=[_new_like(app_ex), *by_id(SC)])
    change = diff_routine(current, desired, ExerciseCatalog([cat]))
    requests = dict(encode_change(change, current, timezone=TZ, now=NOW, mint=_counter()))
    ours = _norm(requests[UPDATE])
    assert {k: v for k, v in ours.items() if k != "exercises"} == {
        k: v for k, v in app.items() if k != "exercises"
    }
    (our_ex,) = ours["exercises"]
    assert set(app_ex) - set(our_ex) == {"identifier"}
    assert set(our_ex) - set(app_ex) <= {"subCategories", "mode"}
    minted = {"uniqueHashID", "dateAdded", "sets", "subCategories", "mode", "identifier"}
    for key in set(app_ex) - minted:
        assert our_ex[key] == app_ex[key], key
    strip = ("uniqueHashID", "dateAdded")
    assert [{k: v for k, v in s.items() if k not in strip} for s in our_ex["sets"]] == [
        {k: v for k, v in s.items() if k not in strip} for s in app_ex["sets"]
    ]


# Captured on ZZ-SS (spec §12).
BP, SQ, CF, WC = 34962195, 34962196, 34962197, 34962198


def _ss(*linked: int, hiit: int | None = None) -> Routine:
    names = {BP: "Bench Press", SQ: "Squat Hold Calf Raise", CF: "Cable Fly", WC: "Wrist Curl"}
    exercises = [
        routine_exercise(
            i, name=name, index=idx, superset_with_next=i in linked, hiit=i == hiit
        )
        for idx, (i, name) in enumerate(names.items())
    ]
    routine = _routine(*exercises, name="ZZ-SS", days=None, goal="Strength")
    return routine.model_copy(update={"identifier": 3775651})


def _link(ident: int, linked: bool) -> DesiredExercise:
    return DesiredExercise(exercise_id=ident, superset_with_next=linked)


def test_extending_a_superset_matches_capture() -> None:
    _, requests = _encode(_ss(BP), _main(BP, _link(SQ, True), CF, WC))
    assert list(requests) == [UPDATE]
    assert _norm(requests[UPDATE]) == app_form("update_superset_link")


def test_unlinking_and_linking_a_hiit_exercise_match_capture() -> None:
    current = _ss(BP, SQ, hiit=CF)
    _, requests = _encode(current, _main(_link(BP, False), SQ, _link(CF, True), WC))
    ours, app = _norm(requests[UPDATE]), app_form("update_superset_unlink_circuit")
    for form in (ours, app):
        form["updateExercises"].sort(key=lambda e: e["exerciseID"])
    assert ours == app


def test_unlinking_a_circuit_keeps_it_hiit() -> None:
    _, requests = _encode(_ss(CF, hiit=CF), _main(BP, SQ, _link(CF, False), WC))
    assert _norm(requests[UPDATE])["updateExercises"] == [{"mode": 2, "exerciseID": CF}]


def test_link_and_rest_merge_into_one_entry() -> None:
    want = DesiredExercise(exercise_id=BP, superset_with_next=True, rest_seconds=0)
    _, requests = _encode(_ss(), _main(want, SQ, CF, WC))
    assert _norm(requests[UPDATE])["updateExercises"] == [
        {"pause": "0", "mode": 1, "exerciseID": BP}
    ]


def test_new_exercises_carry_their_superset_link_as_captured() -> None:
    (app_routine,) = app_form("add_routine_superset")["routines"]
    app_modes = [e.get("mode", 0) for e in app_routine["exercises"]]
    spec = RoutineSpec(
        name="ZZ-SS",
        goal="Strength",
        exercises=[
            ExerciseSpec(exercise=e["name"], superset_with_next=mode == 1)
            for e, mode in zip(app_routine["exercises"], app_modes, strict=True)
        ],
    )
    p = new_routine_payload(spec, [PUSH_UP] * 4, number=1, now=NOW, mint=_counter())
    assert [e["mode"] for e in p["exercises"]] == app_modes == [1, 0, 0, 0]

    new = DesiredExercise(exercise="Plank", superset_with_next=True)
    _, requests = _encode(_ss(), _main(new, BP, SQ, CF, WC))
    assert _norm(requests[UPDATE])["exercises"][0]["mode"] == 1
