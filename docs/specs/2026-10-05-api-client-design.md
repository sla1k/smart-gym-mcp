# API client — design

> Status: **implemented**; wire format verified against SmartGym 8.0.3 (Phase 0, 2026-10-05;
> custom exercises 2026-10-18). This doc holds how the MCP talks to the SmartGym server: the
> wire protocol, the verified server behaviour, the modules and the tool surface. The
> project status, the architecture invariants and the decisions live in
> [`DESIGN.md`](../../DESIGN.md); the backlog in [`FEATURES.md`](../../FEATURES.md).

## 1. Scope

The MCP is a client of SmartGym's own backend (`https://api.smartgymapp.com/v1.1/`), like any
SmartGym device (DESIGN: decisions). It reads the account from `history/all` and edits
routines with the requests the app itself sends.

## 2. Goals and non-goals

Goals — from chat, each a single tool call (dry run first):
1. Create, update, archive, unarchive routines.
2. Add, remove, reorder exercises in a routine.
3. Change template reps, weights, rest time.
4. Change routine and exercise notes.
5. Whole-routine rewrites ("week 2 of FB-A") in ONE update.
6. Routine sections — warm-up / main / cool-down — read, created, moved between and reordered
   within (§10).
7. The account's custom exercises usable in routines (§11).

Non-goals: routine delete (archive only, DESIGN: decisions); logging workouts (F4); touching
logged sets; personal-trainer/student features; working offline.

## 3. Wire protocol

- Requests are `multipart/form-data` POSTs or GETs with query params; every one carries
  `appVersion`, `authID` (user id), `requestDate` (ISO, UTC), added by `api/client.py`. Auth:
  the `Authorization` header plus the app's own headers (§4 S1). Responses are JSON with
  `"code": "SUCCESS"` or an error code (`ROUTINE_NOT_FOUND`, `TOO_MANY_ROUTINES`, …).
- `routine/add/` — `routines=[<full routine JSON>]`; the server dedupes by the routine's
  `uniqueHashID`; the response maps `original_id` (client hash) → `server_id` for routines,
  exercises, sets. New objects carry only a client `uniqueHashID`; the server assigns the
  identifiers (§4 S6).
- `routine/update/` and `routine/updateExercise/` — the app's edit requests (§4 S2).
- `routine/archive/` `routinesIDs=<id>[,…]`; `routine/unarchive/` `routineID=<id>` → SUCCESS.
- Reads: `history/all/<authID>/` (every routine, workout and equipment list, §4 S4),
  `exercise/allCustomExercises/` (§11), `routine/single/<id>/` (one routine; its `routines`
  list is empty when the id names none).
- Routine JSON carries routine fields (`identifier`, `uniqueHashID`, `name`, `days`, `goal`,
  `note`, `dateArchived`, `dateRemoved`, …) and `exercises[]` (catalog `id`, `identifier`,
  `uniqueHashID`, `idx`, `pause`, `note`, `mode`, `listGroup`, `dateRemoved`, `superset`,
  `sets[]` with `firstValue` / `secondValue` (reps) / `thirdValue` (kg), `type`, `index`,
  `dateLogged`, `dateRemoved`). Every scalar arrives as a string, and template, logged and
  removed sets share one `sets[]`; `model.py` coerces and filters them once.
- The exercise catalog ships in the app bundle (`Exercises.json`, `Equipments.json`,
  `Categories.json`) — readable without running the app.

## 4. Verified server behaviour (Phase 0, 2026-10-05, app 8.0.3)

Throwaway `ZZ-` routines, mitmproxy capture (§9), iPhone checks by the user. Fixtures in
`tests/fixtures/api/`.

**S1 auth.** `Authorization` is static (same across an app restart) and valid ≥ 48 h (captured
2026-10-05, still SUCCESS on 2026-10-07; no expiry observed). The app recomputes `phrase` for
every `requestDate`, but **the server does not check it**: garbage, stale or absent `phrase`
all returned SUCCESS on reads and writes, so it is never sent. Requests **must carry the app's
`user-agent` / `accept` / `accept-language`** — without them the CDN answers a non-JSON HTTP
403 before the API. On expiry the tools raise `AuthError` → run `smartgym-mcp auth` again.

**Session source (2026-11-09).** The Mac app's URL cache
(`~/Library/Containers/com.smartgymapp.smartgym/Data/Library/Caches/com.smartgymapp.smartgym/Cache.db`,
tables `cfurl_cache_response` + `cfurl_cache_blob_data`) keeps each request the app sends; its
`request_object` (binary plist) holds the header dict with `Authorization`, `Accept` and
`Accept-Language`, and most request URLs carry `authID`. Live check: the newest cached
request's values matched a mitmproxy capture exactly (916 SmartGym requests cached,
2026-09-29 → 2026-11-07). The token is not in the app's preferences or `GymModel.sqlite`.
The `user-agent` is not cached (CFNetwork adds it; captured:
`SmartGym/8.0.3 CFNetwork/3896.100.1.1.1 Darwin/27.0.0`). The CDN only needs the app's name
(2026-11-09, one `history/all` read per value, run by the user): the full value,
`SmartGym/8.0.3` and `SmartGym` → 200, `python-httpx/0.28` → 403. So `auth` sends
`SmartGym/<CFBundleShortVersionString>`. `smartgym-mcp auth`
reads a copy of the cache, checks the session with one `history/all` read and saves the
credentials file. mitmproxy is used only to capture the app's traffic (§9).

**S2 edit wire format.** Every in-app Save sends ONE request; routine-level calls carry only
the changed fields plus `routineID`, `days`, `goal` (always re-sent). Exercise ids in these
calls are server routine-exercise identifiers.

| Edit | Endpoint | Fields (besides common + `timezone`) | Fixture |
|---|---|---|---|
| rename | `routine/update/` | `name` | `update_rename` |
| days | `routine/update/` | `days` (comma list of weekday numbers, e.g. `"2,4,6"`) | `update_days` |
| goal | `routine/update/` | `goal` | `update_goal` |
| routine note | `routine/update/` | `note` | `update_note` |
| exercise rest | `routine/update/` | `updateExercises=[{"exerciseID":<id>,"pause":"30"}]` | `update_rest` |
| exercise note | `routine/updateExercise/` | `exercises=[{"exerciseID":<id>,"note":"…"}]` (no routine fields) | `update_exercise_note` |
| reorder | `routine/update/` | `exercisesOrder="<id>:0,<id>:1,…"` | `update_reorder` |
| add exercise | `routine/update/` | `exercises=[<full exercise JSON as in routine/add, with routineID, idx/index, sets[]>]`; response maps `original_id` → `server_id` for the exercise and its sets | `update_add_exercise` |
| remove exercise | `routine/update/` | `removeExercises=<id>` | `update_remove_exercise` |
| add + remove in one save | `routine/update/` | both of the above | — (captured, not kept: no test used it) |
| add set | `routine/updateExercise/` | `exercises=[{"exerciseID":<id>,"addedSets":[{routineID,index,uniqueHashID,firstValue,secondValue,thirdValue,type,uniqueExerciseID}]}]` | `update_add_set` |
| change set | `routine/updateExercise/` | `…"updatedSets":[{identifier,index,uniqueHashID,firstValue,secondValue,thirdValue,type,dateAdded}]` | `update_change_set` |
| remove set | `routine/updateExercise/` | `…"removedSets":[{identifier, …full set…}]` | `update_remove_set` |

**S3 round trip.** Hand-built `routine/update/` (routine note) and `routine/updateExercise/`
(`updatedSets`: reps/weight of one set), both without `phrase` → SUCCESS; iPhone and Mac both
showed the change.

**S4 read coverage — no gaps.** `history/all/<id>/` returns `{code, lastModified, hasMore,
routines[], histories[], equipmentLists[], customExercises[], goal}`: routines with the full
tree, histories (workout duration / calories / heart rate + logged sets), equipment
lists. The app's exercise and workout history screens make no other calls. Incremental reads
page with `lastModified` / `lastModifiedRoutineDate` + `hasMore`.

**S5 Mac coexistence.** An idle Mac app picked API changes up via the incremental
`history/all` and sent nothing back.

**S6 minimal create.** `routine/add/` in the shape `payloads.new_routine_payload` produces (no
`identifier` / `routineID`, `requiresBands` from equipment 38, `isSingleWeight` 0) → SUCCESS
with server ids; iPhone and Mac show the routine correctly. The app's own create also sends
local placeholder ids; the server doesn't need them.

**S7 section moves** — in place, via `listGroup` (§10.3).

**Found later (live use):**
- A history with `"workout": null` exists in a live account; such histories are skipped.
- `routine/add/` answers HTTP 500 to `"days": null`, so unset fields are omitted, as the app
  does. With no days the server stores its default `"0001"` ("Once per week"), so create
  verification skips days when none were given.
- **The app's editor can't save a routine whose goal is empty** (2026-10-18): `routine/add/`
  accepts a routine without `goal` and stores `""`; opening it in the app and tapping Save
  errors that no goal was found. After a `routine/update/` with a goal the same Save works.
- **Old routines can have no name** (2026-11-05): `history/all/` lists two archived routines
  with `"name": ""`; reads show them as is. The app's editor now requires a name (seen in
  the app by the user, not captured), so an edit that doesn't also set `name`, or an
  unarchive, of a nameless routine is rejected and asks for a name first.

## 5. Modules

Imports point one way: `server` on top, then `runtime` and `auth_command`; `service` over `writes/`; `writes/`,
`builders` and `views` over `diff`, `payloads`, `lookups` and `account`; those over `model`,
`matching`, `catalog` and `inputs`; `api/` and `config` at the bottom. `api/` imports
neither the model nor the catalog. The architecture invariants are in DESIGN.md.

| Module | Holds |
|---|---|
| `server.py` | MCPServer app: thin tools, catalog resources and the lifespan |
| `runtime.py` | `Services` (client, account cache, routine service, bundle equipment) and `AppContext`, which builds them on first use and runs calls one at a time |
| `builders.py` | single-field tool inputs → a `DesiredRoutine` (the same diff path as `apply_routine`) |
| `service.py` | `RoutineService`: the one entry point for writes; resolves the routine(s) a call names and hands the write to `writes/` |
| `writes/common.py` | `WriteContext`: send each request once, the verifying re-read, snapshots; `compare_views`, `WriteVerifyError` |
| `writes/edit.py` | edit a routine: plan, dry run, snapshot, send, re-read, verify |
| `writes/create.py` | create a program: resolve, plan, one `routine/add/`, verify |
| `writes/archive.py` | archive / unarchive, verify |
| `views.py` | read-tool outputs over the parsed account (pure) |
| `diff.py` | (current `Routine`, `DesiredRoutine`) → `ChangeSet` — pure, no I/O, no wire format |
| `payloads.py` | `RoutineSpec` → `routine/add/` JSON; `ChangeSet` → the edit requests; archive forms |
| `lookups.py` | routine by ref / routine of an exercise id over the parsed account (pure) |
| `account.py` | `AccountCache`: parsed `history/all` + custom exercises, kept for one tool call — emptied when the call ends (`runtime.AppContext._call`) and after every send, so a write's verifying re-read sees the server's answer; `routine/single` is never cached |
| `model.py` | `Routine` → `RoutineExercise` → sets, workouts, equipment lists, parsed from server JSON |
| `matching.py` | `ExerciseCatalog.resolve`: deterministic exercise-name resolution |
| `catalog.py` | the app bundle's catalog files and installed version |
| `inputs.py` | tool input specs: `RoutineSpec` / `ExerciseSpec` (create), `DesiredRoutine` / `DesiredExercise` (edit), `SetSpec`, shared validators |
| `config.py` | env overrides with defaults; the verified app version |
| `api/client.py` | HTTP: base URL, multipart, common params, auth headers, error mapping, read retries; never logs header values |
| `api/auth.py` | the credentials file (§4 S1): load and save |
| `api/app_session.py` | the app's session from its URL cache, the rebuilt user-agent (§4 S1) |
| `auth_command.py` | `smartgym-mcp auth`: find the session, check it, save the credentials file |
| `api/reads.py` | read endpoints → raw JSON |

An edit is one `ChangeSet` per call, sent as at most two requests in this order:
`routine/update/` (routine fields, rest, supersets, section moves, added and removed exercises, and
`exercisesOrder` whenever `idx` must be renumbered) and `routine/updateExercise/` (exercise
notes and template sets).

## 6. Tool surface

Exercises are addressed by server `identifier` (`exercise_id`, shown by `get_routine`).
Every write defaults to `dry_run=true`.

Read: `smartgym_health` (credentials, server reachable, installed app version vs the verified
one, `data_as_of` = the server's `lastModified` of `history/all`),
`smartgym_list_routines(include_archived=false)`,
`smartgym_get_routine(routine, history_depth=5)` (warmup / main / cooldown with rest, notes,
`superset_with_next`, template sets, recent sessions), `smartgym_get_workout_history(...)` (date range, routine
filter, paging), `smartgym_get_equipment(owned_only=true)`; resources
`smartgym://catalog/exercises`, `…/equipment`, `…/categories` (the bundle files).

Write:

| Tool | Server call |
|---|---|
| `smartgym_create_program(routines[])` — each routine: `goal` (required, §4), `warmup?`, `exercises` (main), `cooldown?` | `routine/add/` (new hashes; fuzzy matching, all-or-nothing validation) |
| `smartgym_update_routine(routine, name?, days?, goal?, note?)` — `goal` can't be cleared (§4) | `routine/update/` |
| `smartgym_add_exercise(routine, exercise, section="main", position?, rest_seconds?, note?, sets?, superset_with_next?)` — `position` within the section | `routine/update/` |
| `smartgym_move_exercise(exercise_id, section, position?)` — `position` within the target section, default last | `routine/update/` (§10.3) |
| `smartgym_remove_exercise(exercise_id)` | `routine/update/` |
| `smartgym_reorder_routine(routine, warmup?, main?, cooldown?)` — each a list of exercise ids that must equal that section's current members (reorder only; moving = `move_exercise`) | `routine/update/` |
| `smartgym_update_exercise(exercise_id, rest_seconds?, note?, sets?, superset_with_next?)` — `sets` = full template list `[{reps, weight_kg}]` | `routine/update/` (rest, superset §12) and `routine/updateExercise/` (note, template sets) |
| `smartgym_apply_routine(routine, name?, days?, goal?, note?, warmup?, main?, cooldown?)` — three ordered lists (existing by id, new by name) with rest / note / sets / superset | `routine/update/` + `routine/updateExercise/` (§5) |
| `smartgym_archive_routines(routines[])` / `smartgym_unarchive_routine(routine)` | `routine/archive/` / `routine/unarchive/` |

## 7. Safety and errors

- Before every edit of an existing routine, the fetched routine JSON is saved to
  `~/.smartgym-mcp/backups/<ts>/routine-<id>.json`; restore = `apply_routine` from the
  snapshot.
- Re-plan on apply (fresh fetch) — no blind overwrite of edits made elsewhere since the dry run.
- Missing / expired auth → actionable message, nothing sent. Server error code → passed
  through. Network: reads retry (3×, backoff); writes are never auto-resent — on an unknown
  outcome the service re-reads and reports whether the change landed. A failure part-way names
  what was already sent, what failed and what was not sent. Unresolved exercise → rejected with
  candidates.
- After a send, the routine is re-read and compared with the plan's expected view; a mismatch
  is an error naming the differing fields.
- Credentials are never logged and never appear in tool output or exceptions.
- Known limit: concurrent in-app editing of the same routine → last save wins.
- Known limit: a `history/all` answer with `hasMore=true` is refused (`model.parse_history_all`:
  paging is not supported), rather than shown incomplete.

## 8. Automated tests

Never touch the network or the account (`tests/fakes.FakeClient`, `httpx.MockTransport`):
`diff.py` cases (reorder, swap, set add/remove/update, notes, no-op, section move / reorder
within a section / add into a section); payload golden tests against the scrubbed captures in
`tests/fixtures/api/`; model parsing from recorded responses; client tests (auth errors,
server codes, no write re-send, no credential leakage); service and server tests on the fake
client. Every tool is also called through the in-memory MCP client
(`Client(server.mcp, raise_exceptions=True)`), which checks its `structured_content` against
the tool's `outputSchema`; `tests/fixtures/tool_surface.json` snapshots what hosts' models see
of the tools (names, descriptions, schemas, annotations).

## 9. Live checks and captures

**Live check** (manual, `ZZ-` routines, iPhone check by the user): a pass over every tool —
create → fields → add/remove/reorder → sections (add into warm-up / cool-down, move, reorder
within) → reps/weights/rest → notes → `apply_routine` rewrite → archive → unarchive. Run after
every SmartGym update; `smartgym_health` warns when the installed app version differs from the
verified one (`config.VERIFIED_APP_VERSION`).

Last full pass: 2026-10-05, SmartGym 8.0.3, `ZZ-E2E` — every write "Applied … verified" on the
server and confirmed on the iPhone (custom exercises: §11).

**Capturing the app** (before trusting a new kind of write; run by the user, credential values
never reach the agent):

```sh
sudo security add-trusted-cert -d -r trustRoot -k /Library/Keychains/System.keychain <confdir>/mitmproxy-ca-cert.pem
mitmdump --mode local:SmartGym -s scripts/spike/capture.py --set flow_detail=0 --set confdir=<confdir>
```

`confdir` must hold the CA the Mac trusts, or every SmartGym TLS handshake fails and nothing is
logged. Enable the Mitmproxy Redirector network extension if macOS asks, and relaunch SmartGym
on the Mac. The addon appends redacted records to `scripts/spike/spike-flows.jsonl`
(gitignored). To find a record's index, list the POSTs with their form keys and map them to
the edits by order and content:

```sh
python3 -c "
import json
for i, r in enumerate(map(json.loads, open('scripts/spike/spike-flows.jsonl'))):
    if r['method'] == 'POST':
        print(i, r['t'][11:], r['path'], sorted(k for k in r['form'] if k not in ('appVersion','authID','requestDate','timezone')))
"
```

`uv run python scripts/spike/scrub.py <record-index> <fixture-name>` turns one into
`tests/fixtures/api/<fixture-name>.json` with the account id scrubbed. Hand-built probes go
through `scripts/spike/send.py` (`--save=<name>` writes a fixture). Afterwards remove the CA
trust: `sudo security remove-trusted-cert -d <confdir>/mitmproxy-ca-cert.pem`.

## 10. Routine sections (warm-up / main / cool-down)

### 10.1 Verified facts (2026-10-05)

- Each routine exercise carries `listGroup`: **1 = warm-up, 0 = main, 2 = cool-down.**
- `idx` runs **globally** through the sections in display order (e.g. warm-up 0–4, main 5–14,
  cool-down 15–19).
- `routine/add/` and the "add exercise" form of `routine/update/` carry the full exercise JSON
  including `listGroup`. Moving an EXISTING exercise between sections is an in-place
  `listGroup` change (S7, §10.3).

### 10.2 Model and interface (three lists)

- `RoutineExercise.section: Literal["warmup", "main", "cooldown"]`, mapped from `listGroup`;
  any other value → `ApiPayloadError` naming the value (never guessed).
  `Routine.active_exercises()` orders by (section rank warm-up < main < cool-down, `idx`), so a
  routine with inconsistent indexes still reads in section order.
- `DesiredRoutine` takes `warmup`, `main`, `cooldown` (each `list[DesiredExercise] | None`;
  `None` = keep that section's current members and order). A given list defines that section
  completely. An existing exercise listed in a section other than its current one is a
  **move** (it leaves its old section even when that section is kept). An existing exercise
  that is in no given list and whose current section is not kept is **removed**. Listing the
  same exercise twice is an error.

### 10.3 Change calculation and wire

- `ChangeSet` records a section move as a per-exercise `FieldChange("section", old, new)`.
  `final_order` is the global order warm-up → main → cool-down (`KeptInOrder` by exercise id,
  `AddedInOrder` by index into `added`). It is sent as
  `exercisesOrder` (kept exercises, final global index) inside the same `routine/update/`,
  with new exercises carrying their `idx` in their JSON, whenever the kept exercises' relative
  order changes, an exercise is added anywhere but after the last kept one, an exercise is
  added while the kept `idx` are not exactly 0..n-1, or a section move leaves the kept `idx`
  out of order. Pure removals and order-keeping moves on consistent indexes leave gaps, as the
  app itself does (S2/S7).
- Create: `listGroup` from the section, `idx`/`index` global in section order.
- Add into a section: full exercise JSON with `listGroup`.
- Move (S7, verified 2026-10-05, iPhone + Mac): **in place** —
  `updateExercises=[{"listGroup":"<1|0|2>","exerciseID":<id>}]` (string `listGroup`, int id;
  merges with `pause` in the same entry), plus `exercisesOrder` only when the global order
  changes. Fixtures `update_move_to_warmup`, `update_move_to_cooldown`.
- Reorder inside a section: `exercisesOrder` alone (`update_reorder_warmup`).
- Add into a section mid-routine: the new exercise's JSON carries its `listGroup` and global
  `idx`; the app sends `exercisesOrder` for the kept exercises in the **same** request
  (`update_add_to_warmup`, `update_add_main_before_cooldown`). Appending after contiguous
  `idx` 0..n-1 needs no order (`update_add_to_cooldown`).
- `removeExercises` takes a comma list (`"id1,id2"`, `update_remove_two`); kept `idx` are not
  renumbered (gaps stay, as the app leaves them). Removed exercises disappear from
  `routine/single`.
- Clearing an exercise note: `routine/updateExercise/` with `"note": ""` (server stores `""`;
  `update_set_note`, `update_clear_note`).
- Display: the iPhone shows collapsible "Warm Up" / "Cool Down" headers and the Mac separate
  cards **only when the routine has at least one main exercise**; with no main exercise both
  show one flat list (data unchanged). The Mac app has no section editor. Smart Trainer
  routines additionally carry a `smartTrainerWorkout` block — not required for sections.
- Probe method: with no section editor on the Mac, S7 used hand-built requests
  (`scripts/spike/send.py --save=`) on `ZZ-S7`, read back with `routine/single` after each.

## 11. Custom exercises in routines (F8, verified 2026-10-18, app 8.0.3)

The account's own exercises resolve by name next to the bundle catalog and go into create /
add-exercise payloads. Creating or editing the custom exercise definitions themselves is F9
([`FEATURES.md`](../../FEATURES.md)).

| Fact | Evidence (fixture) |
|---|---|
| `exercise/allCustomExercises/` (GET, no params) lists every custom exercise: `id` (≥ 397744, beyond the bundle's ids), `name`, `type`, `category`, `subCategories`, `equipments`, `twoSides`, `isCustom: "1"`, `dateRemoved`, image fields. `history/all/`'s `customExercises[]` has the same shape but **only the ones already used in a routine** (live 2026-10-18: a new, unused one was missing), so it is not used | `all_custom_exercises`, `history_all_custom` |
| A routine exercise of a custom exercise is an ordinary routine exercise: `id` = the custom id, `isCustom: "1"`; edits address it by its routine-exercise `identifier` like any other | `history_all_custom`, `update_custom_*` |
| Create / add: the app sends `id` = `genericID` = custom id, `isCustom: 1`, and **no** `stretch`, `subCategories`, `secondImage`…`sixthImage`; `firstImage` is a local name ("deadhang1") — the server keeps the custom exercise's own empty one, so the MCP sends that | `add_routine_custom`, `update_add_custom_exercise` |
| The Mac editor sends set / note / rest edits inside `routine/update/`'s `updateExercises` (`updatedSets`, `addedSets`, `removedSets`, `note`, `pause`); the per-exercise entries equal what the MCP sends to `routine/updateExercise/` (S2/S3) | `update_custom_sets_rest`, `update_custom_change_set`, `update_custom_note` |
| Removing a custom exercise from a routine = plain `removeExercises` | — (captured, not kept: no test used it) |

Model: `CatalogExercise.is_custom`; `api.reads.custom_exercises()` fetches them,
`model.parse_custom_exercises()` parses them (removed and malformed ones skipped — a malformed
one is logged), `AccountCache.custom_exercises()` keeps them like the account read (§5).
An edit (`writes/edit.py`) reads them only when it adds an exercise by name and extends the
bundle catalog with them, so a custom exercise made in the app is usable from the next tool
call and edits that add nothing don't depend on that read. A name shared by several exercises
(a custom one named like a built-in one, or the bundle's own duplicate "Single Arm Cable
Triceps Pushdown") is rejected with their ids, never picked silently. Custom exercises carry
no `stretch` on the server, so they are sent with `isStretch: false`, as the app does.

Live pass 2026-10-18 (`ZZ-F8-MCP` / `ZZ-F8B` / `ZZ-F8`): create with Dead Hang + Push Up, add
Dead Hang to an existing routine, change Dead Hang's sets and note — each "Applied … verified"
on the server and confirmed on the iPhone (custom image shown). A custom exercise created in
the app and used in no routine (`ZZ-F8 Fresh`, absent from `history/all/`) resolved through
`allCustomExercises` into `ZZ-F8-FRESH`; iPhone confirmed.

## 12. Supersets (captured 2026-12-21, app 8.0.3)

A superset is not a group on the server. Each routine exercise has a "Superset with next
exercise" switch, stored in its `mode`; a superset is a run of exercises linked this way.

| `mode` | HIIT (duration based) | Linked to the next exercise |
|---|---|---|
| 0 | no | no |
| 1 | no | yes (superset) |
| 2 | yes | no |
| 3 | yes | yes (the app calls it a circuit) |

| Fact | Evidence (fixture) |
|---|---|
| A→B→C is `mode` 1 on A and B; the last member carries no link | `update_superset_link` |
| Create: `routine/add/` with `"mode": 1` on the linked exercise; the app leaves `mode` out of the others | `add_routine_superset` |
| Link, unlink and HIIT: `routine/update/` with `updateExercises=[{"mode":<0-3>,"exerciseID":<id>}]` (both ints). One `mode` holds both switches, so changing the link must keep the HIIT half | `update_superset_link`, `update_superset_unlink_circuit` |
| Reads carry `mode` and `superset` with the same value (all 813 exercises of the account, only 0–3); the app never sends `superset` | `routine_single_superset` |
| The link stays with its exercise, not with the pair: after a reorder the app sends only `exercisesOrder`, and the linked exercise is now in a superset with whatever follows it | `update_superset_reorder` |

The last row is what an edit has to watch: removing, moving or inserting an exercise right
after a linked one silently makes a different superset.

The app has no rest between the members of a superset; an optional rest goes on the last one.

A link on the last exercise of a section joins the first exercise of the next one: on `ZZ-SS2`
(2026-12-21) the Mac app labelled the warm-up exercise "Superset, 1 of 2 exercises" and the
first main one "2 of 2", though its routine list draws only half a connector. The tools keep
such a link but don't add one.

Not captured: the app removing the exercise after a linked one.

Model: `RoutineExercise.superset_with_next` and `.hiit`, parsed from `mode` (an unknown value →
`ApiPayloadError`). The tools show and take the link as `superset_with_next`; HIIT is only
preserved. The post-write verification covers both.

`diff_routine` rejects:
- an edit after which something else follows a linked exercise, also across sections, unless
  the call sets `superset_with_next` for that exercise (kept with a new partner = a warning
  in the plan). Moving the linked run as a whole is fine, and so is
  removing its first exercise;
- a new link on the last exercise of a section (create too).

Live pass 2026-12-21 on `ZZ-SS`, each write "Applied … verified" on the server: link, unlink a
circuit (stayed HIIT), unlink + remove + reorder in one `smartgym_apply_routine`, add an
exercise linked to the next one, rest on the last member; the iPhone showed the result.
Removing and moving a superset's partner were refused. Creating a routine with a superset was
not run live, only checked against the capture.
