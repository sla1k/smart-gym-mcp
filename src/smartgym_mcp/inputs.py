"""Tool input specs (API-client spec §6), read by the diff, payloads and service.

`RoutineSpec` describes a routine to create; `DesiredRoutine` the desired state of an
existing one (what `diff.diff_routine` compares against).
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, Field, model_validator

from .model import Section

Weekday = Literal[1, 2, 3, 4, 5, 6, 7]  # 1 = Sunday … 7 = Saturday, as the app numbers them


def _sorted_days(value: list[Weekday] | None) -> list[Weekday] | None:
    return None if value is None else sorted(set(value))


Days = Annotated[
    list[Weekday] | None,
    AfterValidator(_sorted_days),
    Field(
        description="Weekdays, 1 = Sunday, 2 = Monday … 7 = Saturday (e.g. [2, 4, 6]); "
        "[] clears"
    ),
]


def _check_goal(value: str) -> str:
    if value.strip():
        return value
    raise ValueError(
        "goal must not be blank: the SmartGym app can't save a routine without one."
    )


Goal = Annotated[
    str,
    AfterValidator(_check_goal),
    Field(description='Free text, e.g. "Strength"; must not be blank'),
]


class SetSpec(BaseModel):
    reps: float = Field(
        gt=0,
        description="Target reps for this set; for a timed exercise (e.g. Plank, Dead Hang) "
        "the duration in seconds",
    )
    weight_kg: float = Field(default=0.0, ge=0, description="Target weight; 0 = bodyweight")


# What an exercise gets when no sets are given (flagged in the dry run).
DEFAULT_SET = SetSpec(reps=10, weight_kg=0.0)

RestSeconds = Annotated[int, Field(ge=0, description="Rest between sets, in seconds")]

TemplateSets = Annotated[
    list[SetSpec],
    Field(
        min_length=1,
        description="Template sets [{reps, weight_kg}], in order",
    ),
]


SupersetWithNext = Annotated[
    bool,
    Field(
        description="true = do this exercise in a superset with the one after it in the "
        "section, false = don't"
    ),
]


class ExerciseSpec(BaseModel):
    exercise: str = Field(
        description="Catalog exercise name (fuzzy-matched) or a numeric catalog id"
    )
    rest_seconds: RestSeconds | None = None
    note: str | None = None
    sets: TemplateSets | None = Field(
        default=None, description="Omitted = one default set (flagged in the dry run)"
    )
    superset_with_next: SupersetWithNext = False


class RoutineSpec(BaseModel):
    name: str = Field(min_length=1)
    days: Days = None
    goal: Goal
    note: str | None = None
    warmup: list[ExerciseSpec] = Field(
        default_factory=list, description="Warm-up section, in order (optional)"
    )
    exercises: list[ExerciseSpec] = Field(min_length=1)
    cooldown: list[ExerciseSpec] = Field(
        default_factory=list, description="Cool-down section, in order (optional)"
    )


class DesiredExercise(BaseModel):
    exercise_id: int | None = None
    exercise: str | None = None
    rest_seconds: RestSeconds | None = None
    note: str | None = None
    sets: TemplateSets | None = Field(
        default=None,
        description="Omitted = kept (existing exercise) or one default set (new exercise)",
    )
    superset_with_next: SupersetWithNext | None = None

    @model_validator(mode="after")
    def _one_reference(self) -> DesiredExercise:
        if (self.exercise_id is None) == (self.exercise is None):
            raise ValueError(
                "Each exercise needs exactly one of exercise_id (existing) or "
                "exercise (catalog name or id, for a new one)."
            )
        return self


class DesiredRoutine(BaseModel):
    name: str | None = None
    days: Days = None
    goal: Goal | None = None
    note: str | None = None
    warmup: list[DesiredExercise] | None = None
    main: list[DesiredExercise] | None = None
    cooldown: list[DesiredExercise] | None = None

    def section_list(self, section: Section) -> list[DesiredExercise] | None:
        value: list[DesiredExercise] | None = getattr(self, section)
        return value


def routine_entries(spec: RoutineSpec) -> list[tuple[Section, ExerciseSpec]]:
    """The spec's exercises with their sections, in routine order (warm-up, main, cool-down)."""
    groups: tuple[tuple[Section, list[ExerciseSpec]], ...] = (
        ("warmup", spec.warmup),
        ("main", spec.exercises),
        ("cooldown", spec.cooldown),
    )
    return [(section, e) for section, items in groups for e in items]
