# Plan: runs on the task report

Status: planned 2026-12-14. Nothing is built.

The background task report lists every django-q task as its own row, so one piece of work (a nightly
sync's ~30 batches, a share creation's retries, the ticket it filed) is scattered across many rows.
This plan groups each piece of work into one **run**: a task and everything it started, shown as one
row that opens to show the rest. It also shows tasks that are queued or running, which the report
can't do on Redis today.

- Background, the inventory of every task, and the reasons for each decision:
  [task-groups-survey.md](task-groups-survey.md).
- What the page looks like: [mockups/task-report-runs.html](mockups/task-report-runs.html) (open it in a
  browser; the yellow notes are the design notes).

## The model, in short

- A task queued **inside** a running task, without a group of its own, gets the running task's id as its
  `group`. So a row's parent is the task whose id equals its group, and a run is a tree.
- A `@reschedulable` retry's group is the **first attempt's** id, so retries sit beneath it.
- A top-level row is one whose group isn't any task's id. A shared top-level group of 32 hex characters
  (a chain or iter started outside a task) folds into one run with no head. Category and schedule groups
  never fold.
- Queued and running tasks are shown from short-lived markers in django-q's broker Redis.

## Phases

Each phase is its own branch and PR, test-first (tests and stubs, watch them fail, then the code).

### Phase 0: the nightly sync fix (in progress, separate)

user-management `chain-nightly-sync`: the batched chain (27efeae) plus the random task-id-shaped group,
uncommitted. Push, PR, merge, relock coldfront-tufts, deploy. Urgent: every nightly sync on p01 since
12-11 has timed out. It doesn't depend on anything below, and already fits the model (a headless run).

### Phase 1: coldfront-utils 0.8.0 (`coldfront_utils.task_context`)

Built 2026-12-14 on coldfront-utils branch `task-runs`, uncommitted. Where the build differs from
the plan below, the note in that item says so.

The mechanism, in the app every plugin already installs. No settings changes at Tufts:
`coldfront_utils.task_context` and its middleware are in `group_vars/tufts/main.yml`, and django-q's
broker is Redis.

1. **The running task.** `pre_execute` keeps the task's id in a contextvar; `post_execute_in_worker` puts
   the previous value back. Use the existing per-task bookkeeping (`_running_tasks`), which already copes
   with `sync=True` tasks run inline inside another. New public `current_task_id()`: the id, or None
   outside a task.
2. **Group stamping.** In `pre_enqueue`: a task queued while a task is running, with no `group` and no
   `cached`, gets `group = current_task_id()`. A caller's group is never replaced.
3. **Retries beneath the first attempt.** `@reschedulable` gains a hidden `_first_attempt` keyword,
   reserved like `retries`, `wait` and `_acting_user`, and removed before the function runs. Not given:
   this is the first attempt, so the retry gets `group = current_task_id()` and `_first_attempt` = the
   same. Given: both are the value given. A group in the caller's `q_options` still wins.
4. **Queued and running markers**, kept in **django-q's broker Redis** through its own client,
   `get_broker().connection` (decided 2026-12-14; the public attribute django-q's Redis broker itself
   uses, `redis_broker.py:19-37`):
   - a marker key per task, `django_q:task_context:marker:<id>`, set with an expiry (`SET ... EX`):
     written as queued by `pre_enqueue` (name, func, group, acting user, time), rewritten as running by
     `pre_execute` (start time), deleted by `post_execute`. That's sent by the monitor once it has
     saved the Task row, timeouts included, so a task is never in neither place. (Planned:
     `post_execute_in_worker`, which comes before the save.);
   - a set of the ids in flight, `<prefix>:in_flight`: `SADD` when queued, `SREM` when done. Both are
     atomic, so the web process and the workers can't lose each other's updates;
   - `tasks_in_flight()`, new and public: `SMEMBERS` on the set, `MGET` on the markers, and `SREM` for
     ids whose marker has expired (a worker killed mid-task), so the set prunes itself on read;
   - expiries: a queued marker lasts a day, so a backed-up queue stays visible. A running one lasts the
     task's timeout (its own, else `Q_CLUSTER["timeout"]`) plus 60 seconds, or a day with no timeout
     at all. The worker pops `timeout` from the package before `pre_execute`, so `pre_enqueue` copies
     it to a package key of its own, `task_context_timeout`;
   - one namespace per Redis database, `django_q:task_context:`, shared by every cluster, so the
     process that queues a task and the cluster that runs it agree on its marker, and the report sees
     every cluster. It can't clash with django-q's queues (`django_q:<cluster>:q`) or stats
     (`django_q:<prefix>:cluster:*`). (Planned: under the list key; the code review found a task
     sent to another cluster left its queued marker behind.) A task whose arguments can't be pickled
     gets no marker, since django-q will refuse to queue it;
   
   Cached tasks and `sync=True` tasks are skipped. A sync task never waits in the broker (it runs
   inline in a test, or in a task already in flight). Without the skip, every plugin's test suite
   would try to reach Redis, at about 10 seconds a task while redis-py gives up. With any other broker (ORM, SQS, ...) there are no markers and
   `tasks_in_flight()` returns nothing. Rejected: scanning keys or using Django's cache client (private
   APIs), and one index key in Django's cache (lost updates between processes without a lock).
5. **System checks.**
   - `W`: `save_limit` other than 0. Below 0 django-q saves no successes at all. Above 0 it deletes old successes one at a time and can delete a parent and keep its
     children. With `save_limit_per = "group"`, add that runs won't be pruned at all. Suggest
     `save_limit: 0` and the age-based cleanup (phase 4). The text comes from one function, so the task
     report can show the same words.
   - `W`: django-q's broker isn't Redis, so queued and running tasks can't be shown.
6. **Failure handling.** `pre_execute` and `post_execute_in_worker` are sent with `send()`, so an
   exception would stop the worker. Every new receiver logs and carries on, as the acting-user ones do.
7. **Docs.** README: `current_task_id()`, the group rule, that a run's group can hold more than a chain's
   links (read groups with a `func` filter), that a chain named after its parent shares that group with
   the parent's other children, and the `save_limit` advice.
8. **Release.** Tag `v0.8.0`. The fork pins coldfront-utils by tag in `override-dependencies`, so bump the
   tag there and relock.

Tests: tasks run with `sync=True` (as django-q's tests do), except the marker tests, which queue to
a broker that keeps the packages and run them through django-q's own worker and monitor. They check the group each queued task gets,
nesting, a caller's group kept, cached tasks skipped, retry groups across three attempts, markers through
queued → running → gone, a receiver error not stopping the task, and the checks.

### Phase 2: the task report (tufts_local)

Needs phase 1 deployed for new runs and markers; it can be built and tested before, against rows made
in tests.

1. **Runs.** A module (`tufts_local/task_runs.py`) with:
   - top-level rows: `Task` rows whose group isn't any task's id
     (`~Exists(Task.objects.filter(id=OuterRef("group")))`), plus one entry per shared 32-hex top-level
     group (a headless run);
   - walking down: `filter(group__in=<ids at this level>)`, level by level for the whole page, so one
     query per level (usually 2-3);
   - walking up, for filters: from matching tasks to their top-level task, also level by level;
   - a run's summary: status (failed if any failure, else running / queued / waiting to retry / success),
     task count, unacknowledged failures, first task's message (the last link's for a headless run),
     start, duration.
   - "Waited": a successful task whose result is `@reschedulable`'s (`message` starting `scheduled:`,
     with `retries_left` and `next_run`). Display only; `success` stays True.
2. **Page** (per the mockup):
   - **In flight**: markers whose task has no `Task` row yet and no parent (children appear inside their
     run). A `Task` row always wins over a marker.
   - **Schedules**: today's Pending table, recurring schedules only. A one-off schedule whose group is a
     task id is a waiting retry, shown in its run ("Waiting to retry · 16:15").
   - **Runs**: one row per run, children rendered beneath it, closed by default. The page has the
     children from the walk anyway, so render them rather than load them with htmx. Revisit if big runs
     make pages slow. Pagination counts runs.
   - **Started by**: `result["acting_user"]`; a dash for failures (not recorded), with a tooltip.
   - The `save_limit` warning banner when phase 1's check would fire.
   - The task queue button and modal unchanged. (An "In flight: N running, N queued" line in the modal
     was dropped: the In flight section already shows that on the report.)
   - The detail modal gains "Started by" and, for a task in a run, a "Part of" line naming the run's
     first task.
3. **Filters**: Search (name or function, `icontains`), Plugin (first part of `func`), Started (24 hours
   by default, 7 days, 30 days, any time), State (all, running or queued, waiting to retry, has a
   failure, unacknowledged failure, success), Show (runs folded, or one task per row as today). Every
   filter matches runs: a run is listed whole if any task in it matches.
4. **Counts by period**: unchanged, counting tasks, with a Waited column. As built, ignored
   failures count, as they're listed.
5. **Unchanged**: acknowledgements, "Acknowledge all shown" (the unacknowledged failures in the runs
   shown), the failure alerts and the task summary page, which all work on tasks. (As built: see
   below.)
6. **`IgnoredTask`, for now** (decided 2026-12-14): the alerts apply the rules to tasks, as today. On the
   report, a rule hides a run when its **top-level task** matches; children are never hidden one by one,
   so a run shown is always whole. Whether `IgnoredTask` is still needed once runs fold the noise is
   decided later, after runs have been in use (it also keeps ignored failures out of the alerts).

Tests: the run queries against hand-made rows (nesting, retries, headless chains, orphans whose parent
was deleted, categories and schedule groups never folding), filters matching runs, Waited, markers vs
rows, the banner, and the existing report tests updated first where behaviour changes.

**As built** (2026-12-14, branch `task-report-runs`), where it differs from the above:

- **No Waited column in the counts.** The counts are unchanged; Waited shows only in the runs table,
  and the Success filter includes waited tasks, since they are successes.
- **The counts ignore the Started filter.** They split time themselves (recent window, earlier), so
  with the 24-hour default "Earlier" would always be empty. Search, plugin and state still apply.
- **ORM-broker queued rows are gone.** Tufts runs Redis, so the old Queued rows never showed; markers
  replace them on any broker.
- **"Acknowledge all shown" became "Acknowledge all", plus an Ack per run.** Matching the filters
  made the button cover failures nobody could see (inside runs still going, or in runs hidden by an
  ignore rule) and depend on live state at click time. Now "Acknowledge all" covers every
  unacknowledged failure as of page load, whatever the filters, as an alert's button does, and the
  bulk endpoint takes only since/before (anything else is a 400, so a stale page asking for less
  acknowledges nothing). Each run with failures folded beneath it has its own Ack
  (`task-acknowledge-run/<run key>/?before=<when the row was drawn>`). The server builds the run
  again, with what's in flight then, and acknowledges its failures up to `before`, ignored ones
  included, so it acknowledges what the row counted. It doesn't post the ids, since a run with
  1000 or more failures would hit Django's limit on fields in a form. Selecting tasks with
  checkboxes was skipped: the table re-renders every 5 seconds.
- **Which runs a filter shows is decided on the runs themselves**, on the rows the page draws, so a
  filter always agrees with what a row shows. The database only narrows to candidates: runs with a
  task started in the window, holding a task the search and plugin find, and, for a failure state,
  holding such a failure. A run still going (a task queued, running or waiting to retry) is always a
  candidate, whatever the window. Then: some task in the run matches the search and plugin (running
  and queued ones included), and the run is in the state. Nine review rounds of patching the filters
  in SQL kept finding cases where the two disagreed; this replaced them.
- **States**: Has a failure, Unacknowledged failure, Acknowledged failure (restored, for reviewing
  or undoing sign-offs), Success (no failure and nothing still going), Running or queued, Waiting
  to retry. **A failure is a failure on the report, ignored or not**; only the alerts (and
  "Acknowledge all") leave ignored ones out.
- **An ignore rule hides a run when its top task matches, unless the run holds a failure the alerts
  count** (unacknowledged, not ignored itself), so every failure an alert counts can be found. The
  failure alerts link to `?started=any&state=unacknowledged`, the disabled-account alert to
  `started=any`.
- **Running and queued tasks are nodes in the tree** (their markers): a finished task queued by one
  still running sits beneath it, in its run or In flight, never as a run of its own. A chain none of
  whose links has finished is one run in In flight.
- **In flight shows each run's tasks beneath it**, with their Acks, and follows the search, plugin
  and state, but not the Started window.
- **The flat list** (show=tasks) keeps waiting retries in Schedules (they're all "Waiting to retry"
  lists there) and lists every running or queued task in In flight, one per row.
- **Schedules follow search and plugin, and are left out when filtering by state** (a schedule hasn't
  run).
- **Runs sort by when they started**, as the mockup has it, not by their latest activity.
- **No backwards compatibility**: `?name=` is gone (the disabled-account alert links with `search=`).
- An invalid filter value is shown with its error and left out; the other filters still apply.
- **Cost**: p01 had ~9,200 task rows on 2026-12-11 (100-150 a day). Against 9,700 synthetic tasks of
  that shape (SQLite, locally), every filter renders in 0.31 s or less, page or poll; a state filter
  over any time loads every candidate run without its pickled columns. `Task.group` has no index, so
  each level of a walk scans the table: add one if the table grows by an order of magnitude.
- **Found on the way, for coldfront-utils**: `tasks_in_flight()` sleeps ~4 s in redis-py's
  connection retries when Redis can't be reached, so the report would hang that long on each poll.
  Marker reads want short timeouts and no retries.

### Phase 3: drop the category groups

After phase 1 is deployed. **First check p01's `IgnoredTask` table** for group rules naming these, and
replace each with a name-prefix rule, or those tasks reappear on the report.

- tufts_local: `starfish` (`index_new_allocation`, `update_sf_approver_tags`, `set_sf_owner_tag`).
  Built 2026-12-14, branch `drop-starfish-group`: the group is gone from all three; the task names, which
  ignore rules match on, are unchanged. A Starfish task queued in a request heads a run of its own, and
  `index_new_allocation`'s retries go beneath its first attempt. Read-only check for the ignore rules:
  `coldfront-ansible/shell-scripts/category_group_check.py`.
- user-management: `admin_group`. Built 2026-12-14, branch `drop-admin-group-group`.
- account_signup: `account_creation`, `user_attributes`, `status_check`. The hour-later `create_home`
  retry is a hand-made Schedule, so it passes `current_task_id()` as its group itself. Built
  2026-12-14, branch `drop-category-groups`, with coldfront-utils relocked from 0.6.0 to 0.8.0 (the
  hosts already have it through the fork's lock). As built, the hand-made Schedule is gone instead:
  `create_home` is `@reschedulable` (every 60 minutes, up to 6 times, then it fails and sends
  `hpc_account_provisioning_failed`), so its retries go beneath the first attempt. `status_check` is
  dropped too, so the status lookups need name-prefix ignore rules (`user_context_`,
  `su_user_context_`) if they're ignored by group now.
- account_signup `get_user_context` (~2,100 rows on p01): `save=False` or cached only (check how the page
  reads the result: a cached task needs `result_cached`), and look for a way to get the information on
  page view without a task. Its own small piece of work.

### Phase 4: cleanup by age

A tufts_local management command on a daily Schedule: delete top-level runs older than the age, with
everything beneath them, keeping any run that holds an unacknowledged failure. The age is a setting,
`TASK_RETENTION_DAYS`, default **90** (decided 2026-12-14), named like tufts_local's
`TASK_RECENT_WINDOW_HOURS` and `TASK_FAILURE_ALERT_DAYS` and read the same way. It must be a whole number
of at least 1, or the command refuses with `ImproperlyConfigured` (fail closed: a bad value never deletes
anything). A run's age is its newest task's `stopped`, so a run still getting retries isn't cut short.
The command takes `--dry-run`, reporting what it would delete. Whole runs go together,
so nothing is orphaned. `save_limit` stays 0. The existing `dump_tasks` command can archive rows first,
if wanted.

Built 2026-12-15, branch `task-cleanup-by-age`, in `tufts_local/task_cleanup.py`:

- `prune_task_runs(dry_run=False)` is the task for the Schedule; its result counts the runs and tasks
  deleted and the old runs kept for failures (counts only: task names can hold usernames). The
  `prune_task_runs` management command runs it by hand, with `--dry-run`.
- Runs are found in Python from every row's id, group and stopped time, grouped as `task_runs` groups
  them (top = first task up with no parent row; key = its group if headless, else its id). Tasks in a
  loop of groups belong to no run and are kept. Deletes go 500 ids at a time; acknowledgements go with
  their tasks (CASCADE).
- "Unacknowledged failure" is `task_failures.unacknowledged_failures()`, the alerts' rule: a failure an
  ignore rule covers doesn't keep its run.
- `TASK_RETENTION_DAYS` is checked at deploy too: system check `tufts_local.E005`, which calls the same
  function, so the two can't disagree.
- Not handled: a retry Schedule still waiting beneath a run whose newest task is older than the age. A
  retry waits minutes or hours, not 90 days.
- **Not merged into tufts_local** (decided 2026-12-15): the branch was never pushed, and it moves with
  the rest of the task pages to their own plugin in phase 5. There, `TASK_RETENTION_DAYS`'s check
  becomes the plugin's, and the Schedule's func is the plugin's.

Schedule on each host, once phase 5 is deployed (Django admin, Django Q, Scheduled tasks, or in
`coldfront shell`): func `task_monitor.cleanup.prune_task_runs`, schedule type Daily, at a quiet hour
away from the 06:00 UTC nightly sync. Run `coldfront prune_task_runs --dry-run` first to see what the
first run deletes.

### Phase 5: the task pages in their own plugin

Decided 2026-12-15. The task report, its data and its cleanup leave tufts_local for a plugin of their
own: **`coldfront-task-monitor`, package `task_monitor`** (repo created 2026-12-15:
`Tufts-Technology-Services/coldfront-task-monitor`). It's named for more than the report, since the action records (later plan below)
go in it too.

**Why its own plugin, not coldfront_utils or tufts_local.**

- coldfront_utils is a library every plugin depends on. Pages, models and URLs in it would tie each
  report fix to a coldfront_utils release and the fork's `override-dependencies` tag.
- Nothing in the task pages is Tufts-specific, and as a plugin of its own another ColdFront site could
  install it.
- Dependencies run one way: tufts_local → task_monitor → coldfront_utils.

**Where the line goes.**

| Stays in coldfront_utils (`task_context`) | Moves to task_monitor |
|---|---|
| Group stamping, `current_task_id()`, `@reschedulable`'s retry groups | `task_runs`, `task_results` |
| Queued and running markers, `tasks_in_flight()` | The report and acknowledgement views, the `_task_*.html` templates and `task_report.html`, `TaskFilterForm` |
| Acting user, `acting_as()`, the middleware | `IgnoredTask`, `TaskAcknowledgement` and their admin |
| The `save_limit` and broker checks (W001, W002) | `queue_health`, the failure rules of `task_failures`, `dump_tasks`, phase 4's `prune_task_runs` |
| | Settings `TASK_RECENT_WINDOW_HOURS`, `TASK_FAILURE_ALERT_DAYS`, `TASK_RETENTION_DAYS`, with their checks (tufts_local E001, E002 and the unmerged E005 become `task_monitor.E001` to `E003`) |

The left column is what every plugin's tasks need when they're queued; the right is what people look at.
None of the three settings is set in coldfront-ansible (checked 2026-12-15), so renaming the checks
changes no host configuration.

**What stays in tufts_local, and how it connects.**

- **The alerts system** (`alerts.py`, the alert indicator and list). It stays for now: it's generic and
  could move later, but its other sources (allocation reviews, billing, disabled accounts) are Tufts'.
  - task_monitor provides plain functions: the failure counts the "background tasks" alert uses, and
    queue health. tufts_local keeps two small alert sources that call them.
  - The acknowledgement views now call `forget_current_alerts()` so the indicator updates at once.
    Instead, task_monitor sends `task_monitor.signals.acknowledgements_changed` when acknowledgements
    are added or removed, and tufts_local's receiver calls `forget_current_alerts()`. As built
    (2026-12-15), the signal is task_monitor's own, not in `coldfront_utils.signals`: tufts_local is
    Tufts' integration layer, which already imports other plugins (storage, billing) and imports
    task_monitor's failure functions for its alert sources anyway, so no coldfront-utils release is
    needed.
- **Links into the report.** `disabled_account_alerts` links to `reverse("task-report")` with
  `search=` and `started=any`; branding's navbar reverses `task-report` and `alert-indicator`. Keep
  the URL names, the `plugins/` prefix and the query parameters, and neither changes.
- **`HtmxLoginRefreshMiddleware`** stays in tufts_local. The report's polling relies on it when a
  session expires, but doesn't import it; the plugin's README should recommend it, or it moves too.
- **Permissions.** The pages are for superusers and staff, the same as today. As built, the check is
  public, `task_monitor.views.may_view_task_pages`, so tufts_local's alert views can share it.

**Moving the two models.** p01 has rows in both: ignore rules and acknowledgements. Copy them, rather
than move the tables in place:

1. task_monitor `0001_initial` creates its own tables, as on any site.
2. task_monitor `0002` copies the rows from `tufts_local_ignoredtask` and
   `tufts_local_taskacknowledgement` **if those tables exist** (checked by introspection, so a site
   without tufts_local migrates cleanly). New primary keys: nothing refers to the old ones (the
   unacknowledge URL takes the task id), so the database sequences need no resetting.
   `TaskAcknowledgement` keeps `related_name="acknowledgement"` on `Task`, which the run queries use.
3. tufts_local `0003` deletes both models, and depends on task_monitor `0002`, so the copy always comes
   first in one `migrate`.

Rejected: moving in place with `SeparateDatabaseAndState`. It keeps tables named `tufts_local_*`, and a
site without tufts_local would need conditional table creation. The copy is plain and the data is
small. Before deploying, check whether any user or group holds the `tufts_local` permissions on the two
models (a read-only script in `coldfront-ansible/shell-scripts/`); the copies get `task_monitor`
permissions. Test the whole migration on cf-s01sim, which has production's data.

**The new repo.** The user creates it on GitHub (Claude can't); then the usual plugin set-up:
hatchling, uv with a committed `uv.lock`, `task_monitor/tests/` with in-memory SQLite and MD5 hashing,
the shared ruff block, CI on 3.12 and 3.13, pre-commit. `requires-python >=3.10`, matching ColdFront.
Depends on `coldfront` and `coldfront-utils` (by tag).

**The move itself.** Test-first, as everywhere: the tests move with the code (adjusted to the new package
and URLs) and pass in the new repo before anything is removed from tufts_local. The phase 4 branch
(`task-cleanup-by-age`, unpushed) moves with the rest; its doc changes to `alert-queue-info.md` go to
the plugin's README instead. In tufts_local, one PR removes the moved code and adds the alert sources,
the signal receiver and migration `0003`, with task_monitor as a dependency.

As built (2026-12-15), coldfront-task-monitor branch `move-task-pages`, unpushed: modules lose their
`task_` prefix (`runs`, `results`, `failures`, `cleanup`, `queue_health`, `views/report.py`,
`views/acknowledgement.py`); templates keep their names under `task_monitor/`. `test_failures.py` and
the queue-alert tests stay in tufts_local, as the alert sources' tests. The copy migration also keeps
each row's original `created` / `acknowledged_at` (both `auto_now_add`), drops acknowledgements whose
task is gone, and nulls an acknowledger who no longer exists. 372 tests pass.

**Deploy wiring.**

- The fork: task_monitor in the `tufts` extra, relock.
- coldfront-ansible `group_vars/tufts/main.yml`: `{app: task_monitor, urls: plugins/}` in
  `coldfront_plugin_apps`, before `tufts_local` (several apps under `plugins/` is fine:
  `local_urls.py.j2` includes each). Deploy it with the fork's relock, since tufts_local's migration
  `0003` needs task_monitor installed.
- Then add phase 4's Schedule (above).

### Later, separate plans

- **Action records and admin visibility**: see [Later plan: action records](#later-plan-action-records)
  below. It replaces two earlier items: the allocation page panel (survey section 9) and filtering by
  user (survey section 11).
- **Nightly sync under its kickoff**: `async_chain(..., group=current_task_id())`, once phase 1 is out.
- **A backlog warning** (idea, not decided): a queue-health rule that turns the task queue button amber
  when the oldest queued marker is more than a few minutes old, so a stuck or slow queue shows on both
  the report and the task summary page without opening the modal.
- **A run's summary on its parent row** (idea, not decided; asked 2026-12-15): when a run ends in a
  task that sums it up, show that task's message on the run's own row, not only on its last child. The
  nightly Grouper sync is the case in point: its full summary ("Added N and brought back N ...") comes
  from the last task in the run, `summarise_project_user_sync`, so today you expand the run and open that
  task's detail modal to read it. Open points: how the report knows which task is the summary (a marker
  in the result, such as a `run_summary` key, or a list of summary task names in settings), and whether
  the parent row shows the summary in place of its own message or beside it. Pairs with "Nightly sync
  under its kickoff" above, which gives the run a real parent row.

## Deploy order

1. Phase 0 as soon as it's ready.
2. coldfront-utils `v0.8.0`; bump the fork's `override-dependencies` tag, relock (`uv lock
   --upgrade-package coldfront-utils`), deploy s01, then p01.
3. tufts_local report; relock, deploy.
4. Phase 3 plugin changes, each with its `IgnoredTask` check; relock, deploy.
5. Phase 5, which carries phase 4: task_monitor released; tufts_local's removal PR merged; the fork's
   `tufts` extra gains task_monitor and is relocked (`uv lock --upgrade-package coldfront-task-monitor
   --upgrade-package tufts-coldfront-plugins`); the ansible `coldfront_plugin_apps` entry deployed with
   it, s01 then p01. Then add the cleanup Schedule on each host (see phase 4).

Phases 0 to 4 need no ansible changes; phase 5 adds one entry to `coldfront_plugin_apps`.

## Open questions

None left at the planning stage (2026-12-14). Settled while building: the margin on a marker's expiry (60 seconds).

## Later plan: action records

Status: shaped 2026-12-15, not decided in detail, nothing built. Needs phase 5 (it lives in
task_monitor). Its own branches and PRs, test-first.

### The goal

Admins need to see the background work their actions start: assurance that something is happening, and
a clear, specific signal when something fails. Seeing other background work (scheduled runs, other
people's actions) matters too, but less.

Where to show it can't depend on the page the admin lands on, because that varies with where they
clicked Approve (checked 2026-12-15 in the fork's `allocation/views.py`):

| Approved from | Lands on |
|---|---|
| Allocation requests list (`auto-approve`) | the requests list |
| Allocation page (`approve`) | the allocation page |
| Change requests list, or a change request's page | the change request's page |

No plugin changes these: storage replaces only `AllocationAttributeEditView`, billing only
`AllocationChangeView`.

### The action record (task_monitor)

A table in task_monitor (decided 2026-12-15: first coldfront_utils over tufts_local, then the task
pages' own plugin once phase 5 was decided). Kept with `prune_task_runs`, so whatever prunes tasks
also records their outcomes.

One row per **top-level task queued by a person**, written by task_monitor's own `pre_enqueue` receiver
in the process that queues it, reading the acting user from `coldfront_utils.task_context`. Tasks queued inside it and its retries are already tied to it by the group tree, so they get no
rows. An action that queues three tasks gets three rows that share an action id.

It must serve as an **audit trail**: years later, with the task rows pruned and the user, allocation or
project perhaps deleted or renamed, a row alone must say who did what, to what, from where, when, what
background work it started, and how that work ended.

**What a row records.** Every "who" and "what" is copied into the row as text when it's written, not
looked up later:

- **When**: the time the task was queued.
- **Who**:
  - the acting username, from `get_acting_username()`, plus a nullable link to the user
    (`SET_NULL`) for convenience;
  - the impersonated username, from `get_impersonated_username()`. With django-su, the acting user is
    the administrator and the impersonated user is the account they're signed in as, so the row says
    both.
- **From where**:
  - for a request: method, path, URL name and URL arguments (e.g. `allocation-detail`, `pk=1234`);
  - the POST fields named in an allowlist in settings, e.g. `action`, which is what tells approve from
    deny. Never the whole POST, which can hold secrets and personal data. A field not in the list is
    left out (fail closed). The list can be extended;
  - for a command or shell script: its name, and that it ran under `acting_as()`.
- **On what**: the object the action was about, as app label, model and pk, plus a readable label (e.g.
  `proj-x / Tier 2 storage`), copied when the row is written. It is resolved from the URL name through a
  mapping in settings (`allocation-change-detail` → the change request's allocation, and so on). An
  unmapped URL records no object; its path is still there.
- **What it started**: task id, name, function, and the arguments, as JSON, without reserved keywords
  (`_acting_user`, `_first_attempt`, `retries`, `wait`). By convention, tasks take pks and literals, so
  they fit in JSON. Anything that doesn't is stored as its `repr`.
- **How it ended**, filled in once, later (see "Outcomes and pruning" below): the final state; the task
  count; for each failed task, its name and the first line of its error; when the run finished; and how
  the outcome was recorded.

**Keeping the record intact.**

- **Append-only.** Rows are created only by `pre_enqueue`. The only later write fills the outcome, and
  only once: `save()` refuses any other change. The Django admin is read-only for everyone, with no
  add, change or delete.
- **Nothing outside the table can delete its rows.** Tasks are linked by their id string, not a foreign
  key, the user by `SET_NULL`, the object by type, pk and label. Deleting a task, user or allocation
  never cascades into the record.
- **Not pruned with tasks.** If the table ever needs a limit, it gets its own retention setting, separate
  from `TASK_RETENTION_DAYS`, defaulting to keeping everything. Expected volume is a few rows per admin
  action, tens a day.
- **A gap is visible, never silent.** If the tasks of a run whose record has no outcome yet are deleted
  some other way (the Django admin, `dump_tasks`, a `save_limit` other than 0), a `pre_delete`
  receiver on `Task` records the outcome as "unknown: tasks deleted <date> before the outcome was
  recorded". A gap then shows in the trail instead of disappearing.
- **A failed write is loud.** As in phase 1, a receiver error must not stop the task, so a failed write
  logs at ERROR with the task id, function and acting user. Open: whether that's enough, or whether a
  failed write should also raise an alert.
- **Transactions.** The row is written on the request's database connection. ColdFront doesn't set
  `ATOMIC_REQUESTS`, and the approve views don't use `transaction.atomic` (checked 2026-12-15), so
  today nothing rolls a row back. But a task queued inside an atomic block that rolls back still runs
  from Redis, while its row would be lost. Test this case. If it matters, write the row on a separate
  connection or after the block.

**What's in scope, so nobody mistakes it for a full audit log.**

- **Recorded:** background work started by a person, meaning tasks queued from a non-GET request or
  inside `acting_as()`.
- **Not recorded:**
  - a GET request that queues something. This keeps page-view lookups like account_signup's
    `get_user_context` out;
  - scheduled runs with nobody acting;
  - changes made without a task. simple_history already records those.
- Together, simple_history (what changed) and action records (what was attempted, and whether it
  worked) cover both. A failed share creation changes nothing, so it leaves no history row; the action
  record is the only trace of it.

### Outcomes and pruning

- **When the outcome is recorded.** Copy it when the run's tasks are pruned, not when the run finishes.
  Telling "finished" from the worker is hard (waiting retries, children still queued), while pruning
  already has the whole run in hand. `prune_task_runs` (phase 4, in task_monitor from phase 5)
  records the outcomes of the runs it's about to delete, then deletes them. The `pre_delete` receiver
  above catches any other way tasks get deleted.
- **What the record shows.** While the task rows exist, a record shows the live run from `task_runs`,
  down to each task. After pruning, it shows the stored outcome, e.g. "Failed: create share (TrueNAS
  returned 422) · 2026-09-14 · details removed after 90 days".

### Display (task_monitor)

1. **Confirmation where the admin lands.** A middleware adds a message after any request that queued
   recorded work, e.g. "Started 3 background tasks: create share, set quota, file ticket. [Watch]". No
   code is needed in each view, so all three approve paths behave the same, and the `auto-approve`
   redirect needn't change. The middleware must sit after `MessageMiddleware` in `MIDDLEWARE`, so its
   message is stored.
2. **"My background work" in the navbar, for admins, on every page:**
   - a spinner while any of your runs is going, a tick when they're all done, and red when something
     failed, until the failure is acknowledged (`TaskAcknowledgement`);
   - it opens a list of your recent records. Each shows its origin ("Approve, allocation 1234"), its
     tasks and states, and for a failure, the failed task and the first line of its error, with links
     to the detail modal and the run on the report;
   - it polls with htmx only while something of yours is in flight.
3. **A panel on the object's page:** the allocation page and the change request page list the records
   about them. This is the lasting record, and it ties in with the storage history modal.
4. **Everything else, as a secondary signal:** a quieter count or amber dot on the same navbar item for
   other people's or scheduled work that failed or is backed up (the backlog warning above), linking to
   the task report.

### Open points

- **Task names people can read**, e.g. "Create share for proj-x" rather than the function's name. Once
  the task rows are pruned, the name in the record is all that's left, so this needs a convention
  across the plugins.
- **Who sees what:** admins only for now (as decided for the storage history modal), or requesters see
  their own records?
- **The URL → object mapping and the POST field allowlist:** their first entries, and whether they're
  settings or code with settings to extend them.
- **Alerts:** whether a failed record write also raises an alert.
- **Mockups** of the navbar item, its list and the panel, before placing any UI.
