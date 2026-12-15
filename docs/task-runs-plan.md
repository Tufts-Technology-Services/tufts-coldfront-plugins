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

### Later, separate plans

- **The allocation page panel** (survey section 9): storage's dispatch step becomes a task, named with
  its allocation; the panel finds each request's first task and shows its run, live from the markers.
  Needs phases 1 and 2. Part of the storage history modal work.
- **Nightly sync under its kickoff**: `async_chain(..., group=current_task_id())`, once phase 1 is out.
- **Filtering by user**: a small table in `task_context` written by `post_execute` (survey section 11),
  if showing the user proves not enough.
- **A backlog warning** (idea, not decided): a queue-health rule that turns the task queue button amber
  when the oldest queued marker is more than a few minutes old, so a stuck or slow queue shows on both
  the report and the task summary page without opening the modal.

## Deploy order

1. Phase 0 as soon as it's ready.
2. coldfront-utils `v0.8.0`; bump the fork's `override-dependencies` tag, relock (`uv lock
   --upgrade-package coldfront-utils`), deploy s01, then p01.
3. tufts_local report; relock, deploy.
4. Phase 3 plugin changes, each with its `IgnoredTask` check; relock, deploy.
5. Phase 4 command; add its Schedule on each host.

No ansible changes are needed for any phase.

## Open questions

None left at the planning stage (2026-12-14). Settled while building: the margin on a marker's expiry (60 seconds).
