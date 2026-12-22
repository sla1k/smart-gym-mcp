"""Desired-vs-current routine diff (API-client spec §5, §10). Pure — no I/O, no wire format.

Tools describe a *desired* routine as three ordered sections (warm-up, main,
cool-down); this module turns it into one ChangeSet that payloads.py encodes.
Exercises are matched by server identifier only, so a routine holding the same
catalog exercise twice stays unambiguous. A section left as None keeps its
current members; a given list defines its section completely, so an existing
exercise listed under another section is a move and one listed nowhere (and
not in a kept section) is removed. Sets are matched by position: overlap →
update, extra desired → add, extra current → remove; kept sets are renumbered
0..n-1. Reps/weights compare at 3 decimals. Validation is all-or-nothing.

A superset is a link on an exercise to whatever follows it in the routine (spec §12), so an
edit that puts something else after a linked exercise is rejected unless it sets
superset_with_next for that exercise: it would silently make a different superset.

A RoutineView is what a write is verified against: view_of(routine) for what the
server holds, ChangeSet.expected for an edit, new_routine_view for a create.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from itertools import pairwise, zip_longest
from typing import Annotated, Literal

from pydantic import BaseModel, Field, model_validator

from .inputs import (
    DEFAULT_SET,
    DesiredExercise,
    DesiredRoutine,
    RoutineSpec,
    SetSpec,
    routine_entries,
)
from .matching import ExerciseCatalog, ExerciseResolution, Resolved, UnresolvedExercise
from .model import SECTIONS, Routine, RoutineExercise, Section, TemplateSet, days_text


class DiffError(ValueError):
    """The desired routine was rejected — nothing should be sent."""


def nameless_problem(routine: Routine) -> str | None:
    """Old routines can have no name, but the app now requires one: a routine must be
    named before it is edited or unarchived."""
    if routine.name.strip():
        return None
    return (
        f"Routine id={routine.identifier} has no name, and SmartGym requires one. Ask the "
        f"user for a name, set it with smartgym_update_routine(routine={routine.identifier}, "
        "name=...), then retry."
    )


class FieldChange(BaseModel):
    field: str
    old: str | None
    new: str | None


class AddedSet(BaseModel):
    index: int
    reps: float
    weight_kg: float


class UpdatedSet(BaseModel):
    identifier: int
    index: int
    reps: float
    weight_kg: float


class ExerciseUpdate(BaseModel):
    identifier: int
    name: str
    new_section: Section | None
    changes: list[FieldChange]
    added_sets: list[AddedSet]
    updated_sets: list[UpdatedSet]
    removed_set_ids: list[int]


class AddedExercise(BaseModel):
    catalog_id: int
    name: str
    section: Section
    position: int
    rest_seconds: int
    note: str | None
    sets: list[SetSpec]
    superset_with_next: bool
    exercise: Resolved


class RemovedExercise(BaseModel):
    identifier: int
    name: str


class ExerciseView(BaseModel):
    catalog_id: int
    section: Section
    rest_seconds: int
    note: str | None
    sets: list[tuple[float, float]]
    superset_with_next: bool
    hiit: bool


class RoutineView(BaseModel):
    name: str
    days: str | None
    goal: str | None
    note: str | None
    exercises: list[ExerciseView]


class KeptInOrder(BaseModel):
    """A kept exercise's place in `ChangeSet.final_order`."""

    kind: Literal["kept"] = "kept"
    exercise_id: int


class AddedInOrder(BaseModel):
    """An added exercise's place in `ChangeSet.final_order`: `ChangeSet.added[index]`."""

    kind: Literal["added"] = "added"
    index: int


OrderEntry = Annotated[KeptInOrder | AddedInOrder, Field(discriminator="kind")]


class ChangeSet(BaseModel):
    routine_changes: list[FieldChange]
    added: list[AddedExercise]
    removed: list[RemovedExercise]
    updated: list[ExerciseUpdate]
    final_order: list[OrderEntry] | None
    warnings: list[str]
    expected: RoutineView

    @model_validator(mode="after")
    def _order_names_each_exercise_once(self) -> ChangeSet:
        if self.final_order is None:
            return self
        kept = [o.exercise_id for o in self.final_order if isinstance(o, KeptInOrder)]
        new = sorted(o.index for o in self.final_order if isinstance(o, AddedInOrder))
        if len(set(kept)) != len(kept) or new != list(range(len(self.added))):
            raise ValueError(
                "final_order must list each kept exercise once and each added one by its "
                "index in `added`."
            )
        return self


@dataclass(frozen=True)
class _Slot:
    """One place in a desired section: a kept exercise or a new one from the catalog."""

    existing: RoutineExercise | None
    want: DesiredExercise | None
    resolution: ExerciseResolution | None

    @property
    def name(self) -> str:
        if self.existing is not None:
            return self.existing.name
        assert self.resolution is not None
        return self.resolution.resolved_name


def _set_view(sets: Iterable[TemplateSet | SetSpec]) -> list[tuple[float, float]]:
    """Sets as compared and shown in a RoutineView: (reps, weight_kg) at 3 decimals."""
    return [(round(float(s.reps), 3), round(float(s.weight_kg), 3)) for s in sets]


def _clean(value: str) -> str | None:
    return value.strip() or None


def resolution_warnings(res: ExerciseResolution, sets: list[SetSpec] | None) -> list[str]:
    """Dry-run warnings for a newly resolved catalog exercise."""
    warnings: list[str] = []
    if res.fuzzy:
        warnings.append(
            f"Fuzzy match: {res.input!r} → {res.resolved_name!r} "
            f"(confidence {res.confidence})."
        )
    if not sets:
        warnings.append(
            f"{res.resolved_name!r}: no sets given — defaulting to 1 set of "
            f"{DEFAULT_SET.reps:g} reps (bodyweight)."
        )
    return warnings


def nothing_to_superset_with(name: str, section: Section) -> str:
    return f"{name!r} is last in {section}: no next exercise there to superset it with."


def view_of(routine: Routine) -> RoutineView:
    return RoutineView(
        name=routine.name,
        days=routine.days,
        goal=routine.goal,
        note=routine.note,
        exercises=[
            ExerciseView(
                catalog_id=e.catalog_id,
                section=e.section,
                rest_seconds=e.rest_seconds,
                note=e.note,
                sets=_set_view(e.template_sets),
                superset_with_next=e.superset_with_next,
                hiit=e.hiit,
            )
            for e in routine.active_exercises()
        ],
    )


def _sent(value: str | None) -> str | None:
    """An optional routine field as created: a blank one is left out of the payload."""
    return value if value and value.strip() else None


def new_routine_view(
    spec: RoutineSpec, resolutions: Sequence[ExerciseResolution]
) -> RoutineView:
    """The view a routine created from `spec` re-reads as (payloads.new_routine_payload);
    `resolutions[i]` resolves `routine_entries(spec)[i]`."""
    return RoutineView(
        name=spec.name,
        days=days_text(spec.days or []) or None,
        goal=_sent(spec.goal),
        note=_sent(spec.note),
        exercises=[
            ExerciseView(
                catalog_id=res.catalog_id,
                section=section,
                rest_seconds=ex.rest_seconds or 0,
                note=ex.note or None,
                sets=_set_view(ex.sets or [DEFAULT_SET]),
                superset_with_next=ex.superset_with_next,
                hiit=False,
            )
            for (section, ex), res in zip(routine_entries(spec), resolutions, strict=True)
        ],
    )


def _routine_changes(
    current: Routine, desired: DesiredRoutine, problems: list[str]
) -> list[FieldChange]:
    changes: list[FieldChange] = []
    days = None if desired.days is None else days_text(desired.days)
    for field, requested in (
        ("name", desired.name),
        ("days", days),
        ("goal", desired.goal),
        ("note", desired.note),
    ):
        if requested is None:
            continue
        new = _clean(requested)
        if field == "name" and new is None:
            problems.append("Routine name must be non-empty.")
            continue
        old = getattr(current, field)
        if new != old:
            changes.append(FieldChange(field=field, old=old, new=new))
    return changes


def _set_edits(
    ex: RoutineExercise, sets: list[SetSpec]
) -> tuple[list[AddedSet], list[UpdatedSet], list[int]]:
    current = ex.template_sets
    have, want = _set_view(current), _set_view(sets)
    added: list[AddedSet] = []
    updated: list[UpdatedSet] = []
    for i, s in enumerate(sets):
        if i >= len(current):
            added.append(AddedSet(index=i, reps=s.reps, weight_kg=s.weight_kg))
            continue
        cur = current[i]
        if cur.index != i or have[i] != want[i]:
            updated.append(
                UpdatedSet(
                    identifier=cur.identifier, index=i, reps=s.reps, weight_kg=s.weight_kg
                )
            )
    return added, updated, [s.identifier for s in current[len(sets) :]]


def _exercise_update(
    ex: RoutineExercise, want: DesiredExercise | None, section: Section
) -> ExerciseUpdate | None:
    changes: list[FieldChange] = []
    new_section = section if section != ex.section else None
    if new_section is not None:
        changes.append(FieldChange(field="section", old=ex.section, new=section))
    added: list[AddedSet] = []
    updated: list[UpdatedSet] = []
    removed: list[int] = []
    if want is not None:
        if want.rest_seconds is not None and want.rest_seconds != ex.rest_seconds:
            changes.append(
                FieldChange(
                    field="rest_seconds", old=str(ex.rest_seconds), new=str(want.rest_seconds)
                )
            )
        if want.note is not None and _clean(want.note) != ex.note:
            changes.append(FieldChange(field="note", old=ex.note, new=_clean(want.note)))
        linked = want.superset_with_next
        if linked is not None and linked != ex.superset_with_next:
            changes.append(
                FieldChange(
                    field="superset_with_next",
                    old=str(ex.superset_with_next).lower(),
                    new=str(linked).lower(),
                )
            )
        if want.sets is not None:
            added, updated, removed = _set_edits(ex, want.sets)
    if not (changes or added or updated or removed):
        return None
    return ExerciseUpdate(
        identifier=ex.identifier,
        name=ex.name,
        new_section=new_section,
        changes=changes,
        added_sets=added,
        updated_sets=updated,
        removed_set_ids=removed,
    )


def _expected_existing(
    ex: RoutineExercise, want: DesiredExercise | None, section: Section
) -> ExerciseView:
    rest = ex.rest_seconds
    note = ex.note
    sets = _set_view(ex.template_sets)
    linked = ex.superset_with_next
    if want is not None:
        if want.rest_seconds is not None:
            rest = want.rest_seconds
        if want.note is not None:
            note = _clean(want.note)
        if want.sets is not None:
            sets = _set_view(want.sets)
        if want.superset_with_next is not None:
            linked = want.superset_with_next
    return ExerciseView(
        catalog_id=ex.catalog_id,
        section=section,
        rest_seconds=rest,
        note=note,
        sets=sets,
        superset_with_next=linked,
        hiit=ex.hiit,
    )


def _claims(
    current: Routine,
    given: dict[Section, list[DesiredExercise] | None],
    by_id: dict[int, RoutineExercise],
    problems: list[str],
) -> dict[int, Section]:
    claimed: dict[int, Section] = {}
    for section in SECTIONS:
        for pos, want in enumerate(given[section] or []):
            if want.exercise_id is None:
                continue
            label = f"{section} #{pos + 1}"
            if want.exercise_id not in by_id:
                problems.append(
                    f"{label}: exercise_id {want.exercise_id} is not an active exercise "
                    f"of {current.name!r}."
                )
            elif want.exercise_id in claimed:
                problems.append(
                    f"{label}: exercise_id {want.exercise_id} appears more than once."
                )
            else:
                claimed[want.exercise_id] = section
    return claimed


def _slots(
    section: Section,
    wanted: list[DesiredExercise] | None,
    current: Routine,
    claimed: dict[int, Section],
    catalog: ExerciseCatalog,
    problems: list[str],
    warnings: list[str],
) -> list[_Slot]:
    if wanted is None:
        return [
            _Slot(e, None, None)
            for e in current.section(section)
            if e.identifier not in claimed
        ]
    by_id = {e.identifier: e for e in current.active_exercises()}
    slots: list[_Slot] = []
    for pos, want in enumerate(wanted):
        label = f"{section} #{pos + 1}"
        if want.exercise_id is not None:
            if claimed.get(want.exercise_id) == section:
                slots.append(_Slot(by_id[want.exercise_id], want, None))
            continue
        assert want.exercise is not None
        try:
            res = catalog.resolve(want.exercise)
        except UnresolvedExercise as exc:
            problems.append(f"{label}: {exc}")
            continue
        warnings.extend(resolution_warnings(res, want.sets))
        slots.append(_Slot(None, want, res))
    return slots


def _superset_problems(
    current: Routine, slots: dict[Section, list[_Slot]], warnings: list[str]
) -> list[str]:
    """Exercises asked to link to nothing, and linked ones that would be followed by
    something else than now with no word on what to do about it (spec §12). A link kept on
    request while its partner changes is a warning."""
    next_now = {e.identifier: after for e, after in pairwise(current.active_exercises())}
    problems: list[str] = []
    planned = [(section, slot) for section in SECTIONS for slot in slots[section]]
    for (section, slot), following in zip_longest(planned, planned[1:]):
        next_section, after = following or (None, None)
        ex = slot.existing
        asked = slot.want.superset_with_next if slot.want else None
        if ex is None or not ex.superset_with_next:
            if asked and next_section != section:
                problems.append(nothing_to_superset_with(slot.name, section))
            continue
        if asked is False:
            continue
        now = next_now.get(ex.identifier)
        if (after.existing if after else None) == now and (after is None) == (now is None):
            continue
        if asked:
            if after is None:
                problems.append(nothing_to_superset_with(slot.name, section))
            else:
                warnings.append(
                    f"{ex.name!r} (exercise_id {ex.identifier}) stays linked: its superset "
                    f"partner changes from {repr(now.name) if now else 'nothing'} to "
                    f"{after.name!r}."
                )
            continue
        problems.append(
            f"{ex.name!r} (exercise_id {ex.identifier}) is in a superset with "
            f"{repr(now.name) if now else 'nothing'} after it; this edit would put "
            f"{repr(after.name) if after else 'nothing'} there. Unlink it first "
            "(smartgym_update_exercise, superset_with_next=false), or list it in "
            "smartgym_apply_routine with superset_with_next true or false."
        )
    return problems


def _final_order(
    order: list[OrderEntry],
    added: list[AddedExercise],
    active: list[RoutineExercise],
    sections: dict[int, Section],
) -> list[OrderEntry] | None:
    """`order` when the server must renumber `idx`, None when every kept exercise keeps it.

    Renumber when the kept exercises' relative order changes, or when any of them changes
    section (`sections` maps each kept exercise_id to its section after the change) while
    their current idx, taken in final order, are not strictly increasing — a move on a
    routine whose idx disagree with its sections would otherwise re-read in a different
    order. An append
    counts as "no renumbering" only when the kept idx are exactly 0..n-1 and every add
    lands after all kept; otherwise the new exercise's idx would collide with an existing one.
    """
    by_id = {e.identifier: e for e in active}
    kept = [o.exercise_id for o in order if isinstance(o, KeptInOrder)]
    if kept != [i for i in by_id if i in sections]:
        return order
    idxs = [by_id[i].index for i in kept]
    moved = any(sections[i] != by_id[i].section for i in kept)
    if moved and any(a >= b for a, b in pairwise(idxs)):
        return order
    if not added:
        return None
    contiguous = idxs == list(range(len(kept)))
    appended = all(a.position >= len(kept) for a in added)
    return None if contiguous and appended else order


def diff_routine(
    current: Routine, desired: DesiredRoutine, catalog: ExerciseCatalog
) -> ChangeSet:
    problems: list[str] = []
    warnings: list[str] = []
    routine_changes = _routine_changes(current, desired, problems)
    nameless = nameless_problem(current)
    if nameless and desired.name is None:
        problems.append(nameless)
    active = current.active_exercises()
    by_id = {e.identifier: e for e in active}
    given = {s: desired.section_list(s) for s in SECTIONS}
    claimed = _claims(current, given, by_id, problems)
    slots = {
        s: _slots(s, given[s], current, claimed, catalog, problems, warnings) for s in SECTIONS
    }
    if any(v is not None for v in given.values()) and not any(slots.values()):
        problems.append("A routine needs at least one exercise.")
    if not problems:  # slots leave out what was rejected above
        problems = _superset_problems(current, slots, warnings)
    if problems:
        raise DiffError("Rejected — nothing was changed:\n- " + "\n- ".join(problems))

    added: list[AddedExercise] = []
    updated: list[ExerciseUpdate] = []
    expected: list[ExerciseView] = []
    order: list[OrderEntry] = []
    new_sections: dict[int, Section] = {}
    for section in SECTIONS:
        for slot in slots[section]:
            if slot.existing is not None:
                upd = _exercise_update(slot.existing, slot.want, section)
                if upd is not None:
                    updated.append(upd)
                order.append(KeptInOrder(exercise_id=slot.existing.identifier))
                new_sections[slot.existing.identifier] = section
                expected.append(_expected_existing(slot.existing, slot.want, section))
                continue
            assert slot.want is not None and slot.resolution is not None
            sets = slot.want.sets or [DEFAULT_SET]
            new = AddedExercise(
                catalog_id=slot.resolution.catalog_id,
                name=slot.resolution.resolved_name,
                section=section,
                position=len(order),
                rest_seconds=slot.want.rest_seconds or 0,
                note=_clean(slot.want.note or ""),
                sets=sets,
                superset_with_next=bool(slot.want.superset_with_next),
                exercise=slot.resolution.exercise,
            )
            order.append(AddedInOrder(index=len(added)))
            added.append(new)
            expected.append(
                ExerciseView(
                    catalog_id=new.catalog_id,
                    section=section,
                    rest_seconds=new.rest_seconds,
                    note=new.note,
                    sets=_set_view(sets),
                    superset_with_next=new.superset_with_next,
                    hiit=False,
                )
            )

    removed = [
        RemovedExercise(identifier=e.identifier, name=e.name)
        for e in active
        if e.identifier not in new_sections
    ]
    fields = {c.field: c.new for c in routine_changes}

    def pick(field: str, old: str | None) -> str | None:
        return fields.get(field, old)

    return ChangeSet(
        routine_changes=routine_changes,
        added=added,
        removed=removed,
        updated=updated,
        final_order=_final_order(order, added, active, new_sections),
        warnings=warnings,
        expected=RoutineView(
            name=pick("name", current.name) or current.name,
            days=pick("days", current.days),
            goal=pick("goal", current.goal),
            note=pick("note", current.note),
            exercises=expected,
        ),
    )
