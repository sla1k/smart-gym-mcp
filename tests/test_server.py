"""server.py and runtime.py: tool wiring with injected services — no credentials file, no network."""

from __future__ import annotations

import asyncio
import copy
import inspect
import json
import os
import plistlib
import threading
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, override

import anyio
import anyio.to_thread
import pytest
from anyio.abc import TaskStatus
from mcp import Client
from mcp.server.mcpserver.exceptions import (
    ResourceError,
    ToolError,
    UnexpectedResourceError,
    UnexpectedToolError,
)

from fakes import (
    ACCOUNT,
    APP,
    FIX,
    HISTORY,
    SECRET,
    SINGLE,
    TZ,
    FakeClient,
    account_client,
    catalog_exercise,
)
from smartgym_mcp import runtime, server
from smartgym_mcp.account import AccountCache
from smartgym_mcp.api.auth import Credentials, CredentialsError
from smartgym_mcp.api.client import ApiClient, AuthError, WriteOutcomeUnknown
from smartgym_mcp.config import Config, load_config
from smartgym_mcp.inputs import DesiredExercise, ExerciseSpec, RoutineSpec, SetSpec
from smartgym_mcp.matching import ExerciseCatalog
from smartgym_mcp.service import RoutineService
from smartgym_mcp.writes.archive import ArchiveResult

EXPECTED_TOOLS = {
    "smartgym_health", "smartgym_list_routines", "smartgym_get_routine",
    "smartgym_get_workout_history", "smartgym_get_equipment", "smartgym_create_program",
    "smartgym_update_routine", "smartgym_add_exercise", "smartgym_move_exercise",
    "smartgym_remove_exercise", "smartgym_reorder_routine", "smartgym_update_exercise",
    "smartgym_apply_routine", "smartgym_archive_routines", "smartgym_unarchive_routine",
}  # fmt: skip


BUNDLE = {207: catalog_exercise(207, "Cable Chest Press"), 20: catalog_exercise(20, "Plank")}


def _ctx(app: runtime.AppContext) -> Any:
    return SimpleNamespace(request_context=SimpleNamespace(lifespan_context=app))


def _cfg(tmp_path: Path, **overrides: Any) -> Config:
    """Config that never points at the real app bundle, credentials or backups."""
    base = replace(
        load_config(),
        app_bundle=tmp_path / "SmartGym.app",
        backup_dir=tmp_path / "backups",
        credentials_path=tmp_path / "credentials.json",
    )
    return replace(base, **overrides)


def _fake_app(tmp_path: Path, client: FakeClient) -> runtime.AppContext:
    def factory(cfg: Config) -> runtime.Services:
        cache = AccountCache(client)
        service = RoutineService(
            client,
            cache,
            ExerciseCatalog(BUNDLE.values()),
            backup_dir=cfg.backup_dir,
            timezone=TZ,
        )
        return runtime.Services(client=client, cache=cache, service=service, equipment=[])  # type: ignore[arg-type]

    return runtime.AppContext(cfg=_cfg(tmp_path), factory=factory)


def _write_credentials(path: Path, data: object, mode: int = 0o600) -> Path:
    path.write_text(json.dumps(data), encoding="utf-8")
    path.chmod(mode)
    return path


def _write_bundle(cfg: Config) -> None:
    """A minimal app bundle under the test's tmp dir, so build_services runs offline."""
    resources = cfg.app_bundle / "Contents" / "Resources"
    resources.mkdir(parents=True)
    exercise = {"id": "207", "name": "Cable Chest Press", "type": "0", "category": "1"}
    (resources / "Exercises.json").write_text(json.dumps({"exercises": [exercise]}), "utf-8")
    equipment = {"identifier": "1", "category": "1", "name": {"en": "Barbell"}}
    (resources / "Equipments.json").write_text(
        json.dumps({"equipments": [equipment]}), "utf-8"
    )


def _single() -> dict[str, Any]:
    return {"code": "SUCCESS", "routines": [copy.deepcopy(ACCOUNT["routines"][0])]}


def test_local_timezone_name_is_iana_or_utc() -> None:
    name = runtime.local_timezone_name()
    assert name == "UTC" or "/" in name


# ---------------------------------------------------------------- registration
def test_all_tools_registered() -> None:
    tools = asyncio.run(server.mcp.list_tools())
    assert {t.name for t in tools} == EXPECTED_TOOLS


def test_every_write_tool_defaults_to_dry_run() -> None:
    tools = asyncio.run(server.mcp.list_tools())
    writes = [t for t in tools if t.annotations and not t.annotations.read_only_hint]
    assert len(writes) == 10
    for tool in writes:
        assert tool.input_schema["properties"]["dry_run"]["default"] is True, tool.name


IDEMPOTENT_WRITES = {
    "smartgym_update_routine", "smartgym_update_exercise", "smartgym_move_exercise",
    "smartgym_reorder_routine",
    "smartgym_archive_routines", "smartgym_unarchive_routine",
}  # fmt: skip
READ_ONLY = {
    "smartgym_health", "smartgym_list_routines", "smartgym_get_routine",
    "smartgym_get_workout_history", "smartgym_get_equipment",
}  # fmt: skip


def test_annotations_tell_reads_from_retry_safe_and_unsafe_writes() -> None:
    for tool in asyncio.run(server.mcp.list_tools()):
        hints = tool.annotations
        assert hints is not None and hints.title and hints.open_world_hint, tool.name
        if tool.name in READ_ONLY:
            assert hints.read_only_hint is True, tool.name
            continue
        # every write may overwrite or remove the user's data
        assert hints.read_only_hint is False and hints.destructive_hint is True, tool.name
        assert hints.idempotent_hint is (tool.name in IDEMPOTENT_WRITES), tool.name


def test_server_sends_its_instructions_and_identity_at_initialize() -> None:
    async def connect() -> Any:
        async with Client(server.mcp, raise_exceptions=True) as client:
            return client.instructions, client.server_info

    instructions, info = asyncio.run(connect())
    assert instructions == server.INSTRUCTIONS
    for rule in (
        "defaults to dry_run=true",
        "show the user the plan",
        "comes from smartgym_get_routine",
        "name (case-insensitive, partial allowed) or its id",
    ):
        assert rule in instructions
    assert (info.name, info.title) == ("smartgym_mcp", "SmartGym")
    assert info.website_url == "https://github.com/sla1k/smart-gym-mcp"


def test_server_wide_rules_live_in_the_instructions_not_in_each_tool() -> None:
    for tool in asyncio.run(server.mcp.list_tools()):
        assert "sends NOTHING" not in (tool.description or ""), tool.name


# ----------------------------------------------------------------- credentials
@pytest.mark.parametrize(
    ("content", "mode", "fix"),
    [
        (None, 0o600, "smartgym-mcp auth"),
        ({"authorization": SECRET, "authID": "42", "app_headers": APP}, 0o644, "chmod 600"),
        ({"authID": "42", "app_headers": APP}, 0o600, "smartgym-mcp auth"),
    ],
    ids=["missing", "world-readable", "incomplete"],
)
@pytest.mark.anyio
async def test_health_reports_credentials_problem(
    tmp_path: Path, content: object, mode: int, fix: str
) -> None:
    cfg = _cfg(tmp_path)
    if content is not None:
        _write_credentials(cfg.credentials_path, content, mode)
    status = await server.smartgym_health(_ctx(runtime.AppContext(cfg=cfg)))
    assert not status.ok and status.data_as_of is None
    assert status.problem is not None
    assert str(cfg.credentials_path) in status.problem
    assert fix in status.problem
    assert SECRET not in status.problem


@pytest.mark.anyio
async def test_tools_answer_with_credentials_path_and_fix(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    app = runtime.AppContext(cfg=cfg)
    with pytest.raises(ToolError, match=r"smartgym-mcp auth") as exc:
        await server.smartgym_list_routines(_ctx(app))
    assert isinstance(exc.value.__cause__, CredentialsError)
    assert str(cfg.credentials_path) in str(exc.value)

    _write_credentials(
        cfg.credentials_path,
        {"authorization": SECRET, "authID": "42", "app_headers": APP},
        0o644,
    )
    with pytest.raises(ToolError, match="chmod 600"):
        await server.smartgym_update_routine(_ctx(app), routine="ZZ", note="x")


@pytest.mark.anyio
async def test_services_are_retried_after_a_failed_build(tmp_path: Path) -> None:
    attempts: list[int] = []
    good = _fake_app(tmp_path, account_client({HISTORY: ACCOUNT}))

    def flaky(cfg: Config) -> runtime.Services:
        attempts.append(1)
        if len(attempts) == 1:
            raise CredentialsError("not yet")
        return good.factory(cfg)

    app = runtime.AppContext(cfg=_cfg(tmp_path), factory=flaky)
    assert not (await server.smartgym_health(_ctx(app))).ok
    assert (await server.smartgym_health(_ctx(app))).ok
    await server.smartgym_list_routines(_ctx(app))
    assert len(attempts) == 2


class _SessionClient(FakeClient):
    """Rejects every read when built from the expired session, like the server does."""

    def __init__(self, authorization: str) -> None:
        super().__init__({HISTORY: ACCOUNT})
        self.expired = authorization == "Bearer expired"

    def get(self, path: str) -> dict[str, Any]:
        if self.expired:
            raise AuthError("SmartGym rejected the credentials (HTTP 401).")
        return super().get(path)


@pytest.mark.anyio
async def test_recaptured_credentials_take_effect_after_an_auth_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real build_services re-reads the file once an AuthError dropped the services."""
    built: list[_SessionClient] = []

    def client_from(credentials: Credentials, **_kw: object) -> _SessionClient:
        built.append(_SessionClient(credentials.authorization))
        return built[-1]

    monkeypatch.setattr(runtime, "ApiClient", client_from)
    app = runtime.AppContext(cfg=_cfg(tmp_path))
    _write_bundle(app.cfg)
    creds = {"authID": "1", "app_headers": APP}
    _write_credentials(app.cfg.credentials_path, {**creds, "authorization": "Bearer expired"})
    with pytest.raises(ToolError, match="rejected the credentials") as exc:
        await server.smartgym_list_routines(_ctx(app))
    assert isinstance(exc.value.__cause__, AuthError)
    assert built[0].closed

    _write_credentials(app.cfg.credentials_path, {**creds, "authorization": "Bearer fresh"})
    result = await server.smartgym_list_routines(_ctx(app))
    assert [r.name for r in result.routines] == ["ZZ-FB — Test"]
    assert len(built) == 2 and not built[1].closed
    assert (await server.smartgym_health(_ctx(app))).ok
    assert len(built) == 2


@pytest.mark.anyio
async def test_health_drops_services_on_an_auth_error(tmp_path: Path) -> None:
    built: list[_SessionClient] = []

    def factory(cfg: Config) -> runtime.Services:
        client = _SessionClient("Bearer expired" if not built else "Bearer fresh")
        built.append(client)
        return _fake_app(tmp_path, client).factory(cfg)

    app = runtime.AppContext(cfg=_cfg(tmp_path), factory=factory)
    status = await server.smartgym_health(_ctx(app))
    assert not status.ok and status.problem is not None and "rejected" in status.problem
    assert (await server.smartgym_health(_ctx(app))).ok
    assert len(built) == 2 and built[0].closed


# ---------------------------------------------------------------- tool errors
class _UnknownOutcomeClient(FakeClient):
    @override
    def post(self, path: str, form: Any) -> dict[str, Any]:
        raise WriteOutcomeUnknown(
            f"SmartGym did not answer {path} — the change may or may not have landed — "
            "re-fetch before retrying."
        )


@pytest.mark.anyio
async def test_anticipated_errors_reach_the_model_with_their_message(tmp_path: Path) -> None:
    client = account_client({HISTORY: ACCOUNT, SINGLE: _single()})
    app = _fake_app(tmp_path, client)
    with pytest.raises(ToolError, match="No routine matching 'nope'") as exc:
        await server.mcp.call_tool(
            "smartgym_get_routine", {"routine": "nope"}, context=_ctx(app)
        )
    assert not isinstance(exc.value, UnexpectedToolError)

    app = _fake_app(tmp_path, _UnknownOutcomeClient({HISTORY: ACCOUNT, SINGLE: _single()}))
    arguments = {"exercise_id": 40000012, "rest_seconds": 120, "dry_run": False}
    with pytest.raises(ToolError) as exc:
        await server.mcp.call_tool("smartgym_update_exercise", arguments, context=_ctx(app))
    assert "re-fetch before retrying" in str(exc.value)
    assert "Snapshot of the routine before this edit" in str(exc.value)


def test_missing_credentials_reach_an_mcp_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path)
    monkeypatch.setenv("SMARTGYM_APP_BUNDLE", str(cfg.app_bundle))
    monkeypatch.setenv("SMARTGYM_BACKUP_DIR", str(cfg.backup_dir))
    monkeypatch.setenv("SMARTGYM_CREDENTIALS", str(cfg.credentials_path))

    async def call() -> Any:
        async with Client(server.mcp, raise_exceptions=True) as client:
            return await client.call_tool("smartgym_list_routines", {})

    result = asyncio.run(call())
    assert result.is_error
    text = result.content[0].text
    assert "smartgym-mcp auth" in text and str(cfg.credentials_path) in text


def test_build_services_wires_bundle_and_credentials_offline(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    _write_bundle(cfg)
    _write_credentials(
        cfg.credentials_path, {"authorization": SECRET, "authID": "42", "app_headers": APP}
    )
    services = runtime.build_services(cfg)
    try:
        assert services.client.user_id == "42"
        assert [e.name for e in services.equipment] == ["Barbell"]
    finally:
        services.client.close()


def test_build_services_closes_the_client_when_a_later_step_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    built: list[Any] = []

    class _RecordingClient(ApiClient):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.closed = False
            built.append(self)

        def close(self) -> None:
            self.closed = True
            super().close()

    monkeypatch.setattr(runtime, "ApiClient", _RecordingClient)
    cfg = _cfg(tmp_path)  # no app bundle → loading Exercises.json fails
    _write_credentials(
        cfg.credentials_path, {"authorization": SECRET, "authID": "42", "app_headers": APP}
    )
    with pytest.raises(FileNotFoundError):
        runtime.build_services(cfg)
    assert len(built) == 1 and built[0].closed


# ---------------------------------------------------------------------- health
@pytest.mark.anyio
async def test_health_ok_counts_active_routines_and_warns_on_other_app_version(
    tmp_path: Path,
) -> None:
    app = _fake_app(tmp_path, account_client({HISTORY: ACCOUNT}))
    contents = app.cfg.app_bundle / "Contents"
    contents.mkdir(parents=True)
    with (contents / "Info.plist").open("wb") as f:
        plistlib.dump({"CFBundleShortVersionString": "9.0.0"}, f)
    status = await server.smartgym_health(_ctx(app))
    assert status.ok and status.problem is None
    assert status.routines == 1
    # history/all's lastModified (UTC), shown in local time with its offset
    assert status.data_as_of is not None
    assert datetime.fromisoformat(status.data_as_of) == datetime(
        2026, 10, 5, 15, 56, 48, tzinfo=UTC
    )
    assert status.app_version == "9.0.0"
    assert status.warning is not None and "9.0.0" in status.warning


@pytest.mark.anyio
async def test_each_call_reads_the_account_once_and_afresh(tmp_path: Path) -> None:
    """A sync check right after another call must see the server, not that call's read."""
    synced = {**copy.deepcopy(ACCOUNT), "lastModified": "2026-10-05 16:10:00"}
    client = account_client({HISTORY: [ACCOUNT, synced]})
    app = _fake_app(tmp_path, client)
    await server.smartgym_get_workout_history(_ctx(app), routine="zz-fb")
    assert client.get_calls == [HISTORY]
    status = await server.smartgym_health(_ctx(app))
    assert client.get_calls == [HISTORY, HISTORY]
    assert status.data_as_of is not None
    assert datetime.fromisoformat(status.data_as_of) == datetime(
        2026, 10, 5, 16, 10, tzinfo=UTC
    )


# ----------------------------------------------------------------------- reads
@pytest.mark.anyio
async def test_list_routines_through_injected_services(tmp_path: Path) -> None:
    app = _fake_app(tmp_path, account_client({HISTORY: ACCOUNT}))
    result = await server.smartgym_list_routines(_ctx(app))
    assert [r.name for r in result.routines] == ["ZZ-FB — Test"]


@pytest.mark.anyio
async def test_get_routine_splits_sections(tmp_path: Path) -> None:
    app = _fake_app(tmp_path, account_client({HISTORY: ACCOUNT}))
    detail = await server.smartgym_get_routine(_ctx(app), routine="zz-fb")
    assert [e.exercise_id for e in detail.warmup] == [40000010]
    assert [e.exercise_id for e in detail.main] == [40000012]
    assert [e.exercise_id for e in detail.cooldown] == [40000014]


@pytest.mark.parametrize(
    "arguments", [{"limit": 0}, {"limit": -1}, {"offset": -1}], ids=["zero", "neg", "offset"]
)
def test_workout_history_rejects_bad_paging(arguments: dict[str, int]) -> None:
    with pytest.raises(ToolError, match=r"limit|offset"):
        asyncio.run(server.mcp.call_tool("smartgym_get_workout_history", arguments))


# ---------------------------------------------------------------------- writes
@pytest.mark.parametrize(
    ("tool", "arguments", "pattern"),
    [
        (
            "smartgym_add_exercise",
            {"routine": "ZZ", "exercise": "Plank", "position": -1},
            "position",
        ),
        ("smartgym_move_exercise", {"exercise_id": 1, "section": "main", "position": -1}, "position"),
        ("smartgym_create_program", {"routines": []}, "routines"),
        ("smartgym_update_routine", {"routine": "ZZ", "days": "2,4,6"}, "days"),
        ("smartgym_apply_routine", {"routine": "ZZ", "days": [2, 8]}, "days"),
        ("smartgym_get_workout_history", {"date_from": "05.10.2026"}, "date_from"),
        (
            "smartgym_create_program",
            {"routines": [{"name": "ZZ", "exercises": [{"exercise": "Plank"}]}]},
            r"goal\s+Field required",
        ),
        ("smartgym_update_routine", {"routine": "ZZ", "goal": ""}, "goal must not be blank"),
        ("smartgym_apply_routine", {"routine": "ZZ", "goal": " "}, "goal must not be blank"),
        (
            "smartgym_add_exercise",
            {"routine": "ZZ", "exercise": "Plank", "rest_seconds": -5},
            "rest_seconds",
        ),
        ("smartgym_update_exercise", {"exercise_id": 1, "sets": []}, "sets"),
    ],
    ids=["add-negative-position", "move-negative-position", "empty-program", "update-days",
         "apply-days", "history-date", "create-no-goal", "update-blank-goal",
         "apply-blank-goal", "add-negative-rest", "update-empty-sets"],
)  # fmt: skip
def test_write_tools_reject_bad_arguments(
    tool: str, arguments: dict[str, Any], pattern: str
) -> None:
    with pytest.raises(ToolError, match=pattern):
        asyncio.run(server.mcp.call_tool(tool, arguments))


def test_exercise_tools_advertise_rest_and_set_limits() -> None:
    tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
    for name in ("smartgym_add_exercise", "smartgym_update_exercise"):
        props = tools[name].input_schema["properties"]
        rest = next(o for o in props["rest_seconds"]["anyOf"] if o["type"] == "integer")
        sets = next(o for o in props["sets"]["anyOf"] if o["type"] == "array")
        assert rest["minimum"] == 0 and sets["minItems"] == 1, name


def test_days_are_weekday_numbers_in_the_tool_schemas() -> None:
    tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
    create = tools["smartgym_create_program"].input_schema
    schemas = {
        "smartgym_update_routine": tools["smartgym_update_routine"].input_schema,
        "smartgym_apply_routine": tools["smartgym_apply_routine"].input_schema,
        "smartgym_create_program": create["$defs"]["RoutineSpec"],
    }
    for name, schema in schemas.items():
        days = schema["properties"]["days"]
        assert "1 = Sunday, 2 = Monday" in days["description"], name
        weekdays = {
            "type": "array",
            "items": {"enum": [1, 2, 3, 4, 5, 6, 7], "type": "integer"},
        }
        assert weekdays in days["anyOf"], name


@pytest.mark.anyio
async def test_update_exercise_dry_run_sends_nothing(tmp_path: Path) -> None:
    client = account_client({HISTORY: ACCOUNT, SINGLE: _single()})
    result = await server.smartgym_update_exercise(
        _ctx(_fake_app(tmp_path, client)), exercise_id=40000012, rest_seconds=120
    )
    assert result.dry_run and result.requests == ["routine/update/"]
    assert client.sent == []


@pytest.mark.anyio
async def test_add_exercise_builds_on_the_fresh_routine(tmp_path: Path) -> None:
    client = account_client({HISTORY: ACCOUNT, SINGLE: _single()})
    result = await server.smartgym_add_exercise(
        _ctx(_fake_app(tmp_path, client)),
        routine="ZZ-FB",
        exercise="plank",
        section="warmup",
        position=0,
    )
    assert result.dry_run
    assert [(a.section, a.position) for a in result.changes.added] == [("warmup", 0)]
    assert [e.section for e in result.changes.expected.exercises] == [
        "warmup",
        "warmup",
        "main",
        "cooldown",
    ]
    assert SINGLE in client.get_calls
    assert client.sent == []


WriteCall = Callable[[Any], Any]
DRY_RUN_CALLS: dict[str, WriteCall] = {
    "update_routine": lambda c: server.smartgym_update_routine(c, routine="ZZ-FB", note="n"),
    "move_exercise": lambda c: server.smartgym_move_exercise(
        c, exercise_id=40000012, section="cooldown"
    ),
    "remove_exercise": lambda c: server.smartgym_remove_exercise(c, exercise_id=40000012),
    "reorder_routine": lambda c: server.smartgym_reorder_routine(
        c, routine="3000001", main=[40000012]
    ),
    "update_exercise_sets": lambda c: server.smartgym_update_exercise(
        c, exercise_id=40000012, sets=[SetSpec(reps=8, weight_kg=20)]
    ),
    "apply_routine": lambda c: server.smartgym_apply_routine(
        c,
        routine="ZZ-FB",
        main=[DesiredExercise(exercise_id=40000012), DesiredExercise(exercise="Plank")],
    ),
    "create_program": lambda c: server.smartgym_create_program(
        c,
        routines=[
            RoutineSpec(name="ZZ-New", goal="G", exercises=[ExerciseSpec(exercise="Plank")])
        ],
    ),
    "archive_routines": lambda c: server.smartgym_archive_routines(c, routines=["ZZ-FB"]),
    "unarchive_routine": lambda c: server.smartgym_unarchive_routine(c, routine="ZZ-Old"),
}


@pytest.mark.parametrize("call", DRY_RUN_CALLS.values(), ids=DRY_RUN_CALLS.keys())
@pytest.mark.anyio
async def test_write_tools_dry_run_by_default_and_send_nothing(
    tmp_path: Path, call: WriteCall
) -> None:
    client = account_client({HISTORY: ACCOUNT, SINGLE: _single()})
    result = await call(_ctx(_fake_app(tmp_path, client)))
    assert result.dry_run
    assert client.sent == []
    assert not (tmp_path / "backups").exists()


@pytest.mark.anyio
async def test_archive_applies_when_dry_run_is_false(tmp_path: Path) -> None:
    archived = copy.deepcopy(ACCOUNT)
    archived["routines"][0]["dateArchived"] = "2026-10-06 10:00:00"
    client = account_client({HISTORY: [ACCOUNT, archived]})
    result = await server.smartgym_archive_routines(
        _ctx(_fake_app(tmp_path, client)), routines=["ZZ-FB"], dry_run=False
    )
    assert not result.dry_run
    assert [r.identifier for r in result.routines] == [3000001]
    assert [path for path, _ in client.sent] == ["routine/archive/"]


# ----------------------------------------------------------- one call at a time
READ_CALLS: dict[str, WriteCall] = {
    "list_routines": server.smartgym_list_routines,
    "get_routine": lambda c: server.smartgym_get_routine(c, routine="ZZ-FB"),
    "workout_history": server.smartgym_get_workout_history,
    "equipment": server.smartgym_get_equipment,
}


ALL_CALLS = {**READ_CALLS, **DRY_RUN_CALLS}
SHORT_WAIT_S = 0.05  # how long a test call waits for the one in flight


async def _hold(
    app: runtime.AppContext, *, task_status: TaskStatus[None] = anyio.TASK_STATUS_IGNORED
) -> None:
    async with app._calls:
        task_status.started()
        await anyio.sleep_forever()


@asynccontextmanager
async def _call_in_flight(app: runtime.AppContext) -> AsyncIterator[None]:
    """Another call holds the lock, from its own task as each MCP request has."""
    async with anyio.create_task_group() as tg:
        await tg.start(_hold, app)
        try:
            yield
        finally:
            tg.cancel_scope.cancel()


@pytest.mark.anyio
@pytest.mark.parametrize("call", ALL_CALLS.values(), ids=ALL_CALLS.keys())
async def test_every_tool_waits_for_the_call_in_flight(
    tmp_path: Path, call: WriteCall
) -> None:
    client = account_client({HISTORY: ACCOUNT, SINGLE: _single()})
    app = replace(_fake_app(tmp_path, client), call_wait_s=SHORT_WAIT_S)
    async with _call_in_flight(app):
        with pytest.raises(ToolError, match="nothing was sent") as exc:
            await call(_ctx(app))
    assert isinstance(exc.value.__cause__, runtime.ServerBusy)
    assert client.get_calls == [] and client.sent == []
    assert await call(_ctx(app))  # free again once the other call is done


@pytest.mark.anyio
async def test_health_reports_a_busy_server(tmp_path: Path) -> None:
    app = replace(
        _fake_app(tmp_path, account_client({HISTORY: ACCOUNT})), call_wait_s=SHORT_WAIT_S
    )
    async with _call_in_flight(app):
        status = await server.smartgym_health(_ctx(app))
    assert (
        not status.ok and status.problem is not None and "nothing was sent" in status.problem
    )


class _GatedClient(FakeClient):
    """Holds every post until `release` is set."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.posting = threading.Event()
        self.release = threading.Event()

    def post(self, path: str, form: Any) -> dict[str, Any]:
        self.posting.set()
        assert self.release.wait(5), "the test never released the post"
        return super().post(path, form)


def _archived_after_one_post() -> _GatedClient:
    archived = copy.deepcopy(ACCOUNT)
    archived["routines"][0]["dateArchived"] = "2026-10-06 10:00:00"
    return _GatedClient({HISTORY: [ACCOUNT, archived, archived]})


async def _archive(app: runtime.AppContext) -> ArchiveResult:
    return await server.smartgym_archive_routines(_ctx(app), ["ZZ-FB"], dry_run=False)


@pytest.mark.anyio
async def test_a_read_cannot_overlap_a_write_in_flight(tmp_path: Path) -> None:
    client = _archived_after_one_post()
    app = replace(_fake_app(tmp_path, client), call_wait_s=SHORT_WAIT_S)
    results: list[ArchiveResult] = []

    async def write() -> None:
        results.append(await _archive(app))

    async with anyio.create_task_group() as tg:
        tg.start_soon(write)
        assert await anyio.to_thread.run_sync(client.posting.wait, 5)
        reads_before = len(client.get_calls)
        with pytest.raises(ToolError, match="nothing was sent"):
            await server.smartgym_list_routines(_ctx(app))
        assert len(client.get_calls) == reads_before
        client.release.set()
    assert [r.dry_run for r in results] == [False]
    assert [path for path, _ in client.sent] == ["routine/archive/"]
    assert (await server.smartgym_list_routines(_ctx(app))).routines == []  # FB archived


@pytest.mark.anyio
async def test_a_call_cancelled_mid_write_keeps_the_lock_until_its_thread_is_done(
    tmp_path: Path,
) -> None:
    """A thread can't be stopped: the cancelled call's post and re-read still run, and no
    other call may start meanwhile."""
    client = _archived_after_one_post()
    app = replace(_fake_app(tmp_path, client), call_wait_s=SHORT_WAIT_S)
    write_scope = anyio.CancelScope()

    async def write() -> None:
        with write_scope:
            await _archive(app)

    async with anyio.create_task_group() as tg:
        tg.start_soon(write)
        assert await anyio.to_thread.run_sync(client.posting.wait, 5)
        write_scope.cancel()  # the client gave up on the call
        with pytest.raises(ToolError, match="nothing was sent"):
            await server.smartgym_list_routines(_ctx(app))
        client.release.set()
    assert [path for path, _ in client.sent] == ["routine/archive/"]
    assert (await server.smartgym_list_routines(_ctx(app))).routines == []  # FB archived


@pytest.mark.anyio
async def test_close_waits_for_the_call_in_flight(tmp_path: Path) -> None:
    client = _archived_after_one_post()
    app = _fake_app(tmp_path, client)
    async with anyio.create_task_group() as tg:
        tg.start_soon(_archive, app)
        assert await anyio.to_thread.run_sync(client.posting.wait, 5)
        tg.start_soon(app.close)
        await anyio.sleep(SHORT_WAIT_S)
        assert not client.closed
        client.release.set()
    assert client.closed


@pytest.mark.anyio
async def test_close_leaves_the_client_open_while_a_call_overruns_the_wait(
    tmp_path: Path,
) -> None:
    client = account_client({HISTORY: ACCOUNT})
    app = replace(_fake_app(tmp_path, client), call_wait_s=SHORT_WAIT_S)
    await server.smartgym_list_routines(_ctx(app))  # builds the services
    async with _call_in_flight(app):
        await app.close()
        assert not client.closed
    await app.close()
    assert client.closed


@pytest.mark.anyio
async def test_a_cancelled_call_stops_waiting_and_sends_nothing(tmp_path: Path) -> None:
    client = account_client({HISTORY: ACCOUNT, SINGLE: _single()})
    app = replace(_fake_app(tmp_path, client), call_wait_s=3)  # far past the cancellation
    started = anyio.current_time()
    async with _call_in_flight(app):
        with anyio.move_on_after(0.5):
            await _archive(app)
    assert anyio.current_time() - started < 2
    assert client.get_calls == [] and client.sent == []


@pytest.mark.anyio
async def test_no_call_starts_after_close(tmp_path: Path) -> None:
    client = account_client({HISTORY: ACCOUNT})
    built: list[Config] = []
    app = _fake_app(tmp_path, client)
    factory = app.factory

    def recording(cfg: Config) -> runtime.Services:
        built.append(cfg)
        return factory(cfg)

    app.factory = recording
    await app.close()
    with pytest.raises(ToolError, match="shutting down"):
        await server.smartgym_list_routines(_ctx(app))
    status = await server.smartgym_health(_ctx(app))
    assert not status.ok and status.problem is not None and "shutting down" in status.problem
    assert built == [] and client.get_calls == []


@pytest.mark.anyio
async def test_input_errors_need_no_services_and_never_wait(tmp_path: Path) -> None:
    app = runtime.AppContext(cfg=_cfg(tmp_path))  # no credentials file, full wait
    calls: dict[str, WriteCall] = {
        "update_routine": lambda c: server.smartgym_update_routine(c, routine="ZZ-FB"),
        "apply_routine": lambda c: server.smartgym_apply_routine(
            c,
            routine="ZZ-FB",
            main=[{"exercise_id": 1, "exercise": "Plank"}],  # type: ignore[list-item]
        ),
    }
    for call in calls.values():
        with pytest.raises(ToolError, match=r"Pass at least one of|exactly one of"):
            await call(_ctx(app))  # the input problem, not the missing credentials
    async with _call_in_flight(app):
        with anyio.fail_after(5):
            for call in calls.values():
                with pytest.raises(ToolError, match=r"Pass at least one of|exactly one of"):
                    await call(_ctx(app))


CATALOGS = {
    "smartgym://catalog/exercises": "Exercises.json",
    "smartgym://catalog/equipment": "Equipments.json",
    "smartgym://catalog/categories": "Categories.json",
}


@pytest.mark.parametrize(("uri", "filename"), CATALOGS.items(), ids=list(CATALOGS))
def test_catalog_resource_serves_the_bundle_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, uri: str, filename: str
) -> None:
    resources = tmp_path / "SmartGym.app" / "Contents" / "Resources"
    resources.mkdir(parents=True)
    text = json.dumps({filename: [{"id": "1", "name": "Bench"}]})
    (resources / filename).write_text(text, encoding="utf-8")
    monkeypatch.setenv("SMARTGYM_APP_BUNDLE", str(tmp_path / "SmartGym.app"))
    monkeypatch.setenv("SMARTGYM_BACKUP_DIR", str(tmp_path / "backups"))
    monkeypatch.setenv("SMARTGYM_CREDENTIALS", str(tmp_path / "credentials.json"))

    async def read() -> Any:
        async with Client(server.mcp, raise_exceptions=True) as client:
            listed = {str(r.uri): r for r in (await client.list_resources()).resources}
            return listed, await client.read_resource(uri)

    listed, result = asyncio.run(read())
    assert set(listed) == set(CATALOGS)
    assert listed[uri].mime_type == "application/json"
    (content,) = result.contents
    assert content.text == text and content.mime_type == "application/json"


@pytest.mark.parametrize("uri", CATALOGS)
def test_missing_catalog_resource_keeps_its_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, uri: str
) -> None:
    monkeypatch.setenv("SMARTGYM_APP_BUNDLE", str(tmp_path / "nowhere.app"))
    with pytest.raises(ResourceError, match="SMARTGYM_APP_BUNDLE") as exc:
        asyncio.run(server.mcp.read_resource(uri))
    assert not isinstance(exc.value, UnexpectedResourceError)


def test_undecodable_catalog_resource_keeps_its_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = tmp_path / "SmartGym.app"
    resources = bundle / "Contents" / "Resources"
    resources.mkdir(parents=True)
    (resources / "Exercises.json").write_bytes(b"\xff\xfe not utf-8")
    monkeypatch.setenv("SMARTGYM_APP_BUNDLE", str(bundle))
    with pytest.raises(ResourceError, match=r"Exercises\.json") as exc:
        asyncio.run(server.mcp.read_resource("smartgym://catalog/exercises"))
    assert not isinstance(exc.value, UnexpectedResourceError)
    assert "not valid UTF-8" in str(exc.value)


# ------------------------------------------------------------ over the protocol
# The SDK's own testing pattern (mcp 2.3, docs/get-started/testing.md): the in-memory
# Client, raise_exceptions=True so a crash outside a tool shows its real message, and
# assertions on the CallToolResult a host gets. The client also checks each
# structured_content against the tool's outputSchema.
PROTOCOL_CALLS: dict[str, tuple[str, dict[str, Any]]] = {
    "health": ("smartgym_health", {}),
    "list_routines": ("smartgym_list_routines", {"include_archived": True}),
    "get_routine": ("smartgym_get_routine", {"routine": "3000001"}),
    "workout_history": ("smartgym_get_workout_history", {"date_from": "2026-01-01"}),
    "equipment": ("smartgym_get_equipment", {"owned_only": False}),
    "create_program": (
        "smartgym_create_program",
        {"routines": [{"name": "ZZ-New", "goal": "G", "exercises": [{"exercise": "Plank"}]}]},
    ),
    "update_routine": ("smartgym_update_routine", {"routine": "ZZ-FB", "days": [2, 4]}),
    "add_exercise": (
        "smartgym_add_exercise",
        {"routine": "ZZ-FB", "exercise": "Plank", "sets": [{"reps": 1, "weight_kg": 0}]},
    ),
    "move_exercise": (
        "smartgym_move_exercise",
        {"exercise_id": 40000012, "section": "warmup"},
    ),
    "remove_exercise": ("smartgym_remove_exercise", {"exercise_id": 40000012}),
    "reorder_routine": ("smartgym_reorder_routine", {"routine": "ZZ-FB", "main": [40000012]}),
    "update_exercise": ("smartgym_update_exercise", {"exercise_id": 40000012, "note": "n"}),
    "apply_routine": (
        "smartgym_apply_routine",
        {"routine": "ZZ-FB", "main": [{"exercise_id": 40000012}, {"exercise": "Plank"}]},
    ),
    "archive_routines": ("smartgym_archive_routines", {"routines": ["ZZ-FB"]}),
    "unarchive_routine": ("smartgym_unarchive_routine", {"routine": "ZZ-Old"}),
}


@asynccontextmanager
async def _connected(
    monkeypatch: pytest.MonkeyPatch, app: runtime.AppContext
) -> AsyncIterator[Client]:
    """An in-memory MCP client on `server.mcp`, whose lifespan serves `app`."""
    monkeypatch.setattr(server, "AppContext", lambda **_: app)
    async with Client(server.mcp, raise_exceptions=True) as client:
        yield client


def test_protocol_calls_cover_every_tool() -> None:
    assert {tool for tool, _ in PROTOCOL_CALLS.values()} == EXPECTED_TOOLS


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("tool", "arguments"), PROTOCOL_CALLS.values(), ids=PROTOCOL_CALLS.keys()
)
async def test_every_tool_answers_a_client_with_structured_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str, arguments: dict[str, Any]
) -> None:
    client = account_client({HISTORY: ACCOUNT, SINGLE: _single()})
    async with _connected(monkeypatch, _fake_app(tmp_path, client)) as mcp_client:
        result = await mcp_client.call_tool(tool, arguments)
    assert not result.is_error, result.content
    assert result.structured_content is not None
    # hosts without structured output read the same answer as text
    (text,) = result.content
    assert json.loads(text.text) == result.structured_content  # type: ignore[union-attr]
    if tool not in READ_ONLY:
        assert result.structured_content["dry_run"] is True
    assert client.get_calls  # the fake account answered, not a real one
    assert client.sent == []


def _superset_client() -> FakeClient:
    """An account holding the captured ZZ-SS: 34962196 linked to 34962195, 34962197 to ..198."""
    single = json.loads((FIX / "routine_single_superset.json").read_text(encoding="utf-8"))
    routine = single["response"]["routines"][0]
    return account_client(
        {
            HISTORY: {**ACCOUNT, "routines": [routine]},
            f"routine/single/{routine['identifier']}/": single["response"],
        }
    )


@pytest.mark.anyio
async def test_get_routine_shows_a_client_the_supersets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _connected(monkeypatch, _fake_app(tmp_path, _superset_client())) as mcp_client:
        result = await mcp_client.call_tool("smartgym_get_routine", {"routine": "ZZ-SS"})
    assert not result.is_error, result.content
    assert result.structured_content is not None
    assert [
        (e["exercise_id"], e["superset_with_next"]) for e in result.structured_content["main"]
    ] == [(34962196, True), (34962195, False), (34962197, True), (34962198, False)]


@pytest.mark.anyio
async def test_removing_a_superset_partner_is_an_error_a_client_can_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _superset_client()
    async with _connected(monkeypatch, _fake_app(tmp_path, client)) as mcp_client:
        result = await mcp_client.call_tool(
            "smartgym_remove_exercise", {"exercise_id": 34962195, "dry_run": False}
        )
    assert result.is_error and result.structured_content is None
    text = result.content[0].text  # type: ignore[union-attr]
    assert "'Squat Hold Calf Raise' (exercise_id 34962196)" in text and "superset" in text
    assert client.sent == []


@pytest.mark.anyio
async def test_a_client_links_and_unlinks_a_superset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ZZ-SS as captured: 34962195 stands alone before 34962197, 34962196 is linked."""
    for exercise_id, linked, mode in ((34962195, True, 1), (34962196, False, 0)):
        client = _superset_client()
        single = "routine/single/3775651/"
        before = client.get(single)
        after = copy.deepcopy(before)
        for e in after["routines"][0]["exercises"]:
            if e["identifier"] == str(exercise_id):
                e["mode"] = str(mode)
        client = account_client(
            {HISTORY: {**ACCOUNT, "routines": before["routines"]}, single: [before, after]}
        )
        async with _connected(monkeypatch, _fake_app(tmp_path, client)) as mcp_client:
            result = await mcp_client.call_tool(
                "smartgym_update_exercise",
                {"exercise_id": exercise_id, "superset_with_next": linked, "dry_run": False},
            )
        assert not result.is_error, result.content
        assert result.structured_content is not None
        (update,) = result.structured_content["changes"]["updated"]
        assert [(c["field"], c["new"]) for c in update["changes"]] == [
            ("superset_with_next", str(linked).lower())
        ]
        ((path, form),) = client.sent
        assert path == "routine/update/"
        assert json.loads(form["updateExercises"]) == [
            {"mode": mode, "exerciseID": exercise_id}
        ]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("tool", "arguments", "linked"),
    [
        (
            "smartgym_add_exercise",
            {
                "routine": "ZZ-SS",
                "exercise": "Plank",
                "position": 0,
                "superset_with_next": True,
            },
            [True, True, False, True, False],
        ),
        (
            "smartgym_apply_routine",
            {
                "routine": "ZZ-SS",
                "main": [
                    {"exercise_id": 34962196, "superset_with_next": False},
                    {"exercise_id": 34962197},
                    {"exercise_id": 34962198},
                ],
            },
            [False, True, False],
        ),
    ],
    ids=["add", "apply"],
)
async def test_tools_take_superset_with_next_from_a_client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    arguments: dict[str, Any],
    linked: list[bool],
) -> None:
    async with _connected(monkeypatch, _fake_app(tmp_path, _superset_client())) as mcp_client:
        result = await mcp_client.call_tool(tool, arguments)
    assert not result.is_error, result.content
    assert result.structured_content is not None
    planned = result.structured_content["changes"]["expected"]["exercises"]
    assert [e["superset_with_next"] for e in planned] == linked


@pytest.mark.anyio
async def test_create_tells_a_client_a_superset_needs_a_next_exercise(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exercises = [{"exercise": "Plank", "superset_with_next": True}]
    async with _connected(monkeypatch, _fake_app(tmp_path, _superset_client())) as mcp_client:
        result = await mcp_client.call_tool(
            "smartgym_create_program",
            {"routines": [{"name": "ZZ-New", "goal": "G", "exercises": exercises}]},
        )
    assert result.is_error
    assert "last in main" in result.content[0].text  # type: ignore[union-attr]


@pytest.mark.anyio
async def test_a_wrong_argument_type_is_a_tool_error_the_model_can_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = account_client({HISTORY: ACCOUNT, SINGLE: _single()})
    async with _connected(monkeypatch, _fake_app(tmp_path, client)) as mcp_client:
        result = await mcp_client.call_tool("smartgym_get_routine", {"routine": 3000001})
    assert result.is_error and result.structured_content is None
    text = result.content[0].text  # type: ignore[union-attr]
    assert "routine" in text and "valid string" in text
    assert client.get_calls == []  # rejected against the input schema, before the tool ran


@pytest.mark.anyio
async def test_an_applied_write_answers_a_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archived = copy.deepcopy(ACCOUNT)
    archived["routines"][0]["dateArchived"] = "2026-10-06 10:00:00"
    client = account_client({HISTORY: [ACCOUNT, archived]})
    async with _connected(monkeypatch, _fake_app(tmp_path, client)) as mcp_client:
        result = await mcp_client.call_tool(
            "smartgym_archive_routines", {"routines": ["ZZ-FB"], "dry_run": False}
        )
    assert not result.is_error, result.content
    assert result.structured_content is not None
    assert result.structured_content["dry_run"] is False
    assert client.get_calls and [path for path, _ in client.sent] == ["routine/archive/"]


# What the model sees of each tool. A change here changes every host's prompt, so review
# the diff, then rewrite the file: UPDATE_TOOL_SURFACE=1 uv run pytest -k tool_surface
TOOL_SURFACE = Path(__file__).parent / "fixtures" / "tool_surface.json"


def _surface_entry(tool: Any) -> dict[str, Any]:
    """One tool as a host lists it. Python 3.13+ strips docstring indentation at compile time
    and 3.12 doesn't, so the tool's docstring description is compared without it; schema
    descriptions are compared as they are (pydantic already cleans model docstrings)."""
    entry: dict[str, Any] = tool.model_dump(
        mode="json", by_alias=True, exclude_none=True, exclude={"meta"}
    )
    if "description" in entry:
        entry["description"] = inspect.cleandoc(entry["description"])
    return entry


def test_tool_surface_matches_the_reviewed_snapshot() -> None:
    async def listed() -> list[dict[str, Any]]:
        async with Client(server.mcp, raise_exceptions=True) as client:
            tools = (await client.list_tools()).tools
        return [_surface_entry(t) for t in tools]

    surface = json.dumps(asyncio.run(listed()), ensure_ascii=False, indent=2) + "\n"
    if os.environ.get("UPDATE_TOOL_SURFACE") == "1":
        assert not os.environ.get("CI"), "UPDATE_TOOL_SURFACE is for a reviewed local change"
        TOOL_SURFACE.write_text(surface, encoding="utf-8")
        pytest.skip(f"rewrote {TOOL_SURFACE.name}; review its diff")  # never a silent pass
    assert surface == TOOL_SURFACE.read_text(encoding="utf-8"), (
        "the tool surface changed; review it, then UPDATE_TOOL_SURFACE=1 to accept"
    )
