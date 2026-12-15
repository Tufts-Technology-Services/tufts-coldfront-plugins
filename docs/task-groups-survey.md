# django-q groups: what they hold today, and what a "run" should be

Status: survey, 2026-12-14. Nothing is built. This is the groundwork for folding related tasks into
one row on the task report (`tufts_local/views/task_report.py`), so that a chained or retried task
shows as one run instead of dozens of rows.

Versions read: django-q2 1.11.1 (as the hosts run), the fork at tufts-dev 132ac031, and each plugin's
main branch (user-management at 27efeae, which has the batched nightly sync).

## 1. The django-q2 structures, and what each does with `group`

| Structure | How it's started | What it does with `group` | What it saves |
|---|---|---|---|
| Single task | `async_task(func, ..., q_options={"group": g})` | Whatever the caller gives it, or none | One row (successes skipped when `save=False`) |
| Chain | `async_chain([...], group=None)` or `Chain(...).run()` | Every link shares one group. **If none is given, django-q makes up a random UUID** (`tasks.py:480`) | One row per link. The next link is queued in `save_task`, which returns early for an unsaved success, so **`save=False` on a link stops the chain** |
| Iter (map) | `async_iter(func, args_list)` | One random UUID group for the children | Children go only to the cache. When the last one finishes, they're **collated into one saved row whose id is the group** |
| Schedule | `schedule(...)`, `Schedule.objects.create(...)`, the admin | **The scheduler sets `group = schedule name, or its id`** on every task it starts, unless the schedule's q_options already has a group (`scheduler.py:103`) | One row per firing. `Schedule.task` holds the id of the latest |
| Hook | `hook=` on a task | Not a task | No row |
| Cached result | `cached=` | Groups are kept in the cache | No database row, failures included |

django-q itself also reads `group`:

- `result_group`, `count_group`, `fetch_group` and `delete_group(group, tasks=True)` work on everything
  in a group.
- With `SAVE_LIMIT > 0` and `SAVE_LIMIT_PER = "group"`, successes are pruned **per group**. Tufts has
  `save_limit 0`, so nothing is pruned now, but per-run groups would make per-group pruning useless.
- The `success_index` index is on `(group, name, func)`.

## 2. Every place a task is queued, and its group today

### Tufts plugins

| Plugin | Task | How it's started | Group today | Kind |
|---|---|---|---|---|
| user-management | `sync_all_project_users_from_external` | Schedule | schedule name | schedule |
| | → `sync_project_users_batch` × N, `summarise_project_user_sync` | chain from the task above | `sync_all_project_users_from_external-<time>` | **run** (the kickoff row isn't in it: it has the schedule's group) |
| | ↳ summary retries | `@reschedulable`, q_options group = the run's | same run group | **run** |
| | `add_project_user_to_group` → `add_project_user_to_allocations` | chain from a signal | random UUID (django-q's default) | **run**, unlabelled |
| | `add_/remove_allocation_user_*`, `remove_project_user_from_group`, `remove_all_project_users_from_groups`, `sync_project_users_to_allocations` | signals | none | single |
| | `sync_project_admin_group`, `sync_project_user_admin_group` | signals | `admin_group` | **category** |
| | `remove_disabled_project_users` | Schedule | schedule name | schedule |
| storage | `get_storage_quotas_batch`, `get_storage_usage_batch` | Schedule | schedule name | schedule |
| | → `<backend>.get_quotas_batch` / `get_usage_batch`, one per StorageHandler | fan-out from the task above | none | **children with no link to their parent** |
| | `create_share` → backend create task | signal, then `async_task` | none | single |
| | ↳ create task's waits (`create_share_wait_for_group`, `create_project_share`, `create_course_share`, VAST `create_share`) | `@reschedulable` | **the retry Schedule's id**: a new group for each retry | retry, unlabelled |
| | `set_storage_quota` → backend `set_quota` | signal, then `async_task` | none | single |
| | `create_folders`, `create_member_folder` and their waits | `async_task` with a task_name, then `@reschedulable` | none on the first try, the retry Schedule's id after | retry, unlabelled |
| tufts_local | `index_new_allocation` and its waits | signal, `@reschedulable` | `starfish` | **category** (its retries share it, so they can't join a run) |
| | `update_sf_approver_tags`, `set_sf_owner_tag` | signals, project owner view | `starfish` | **category** |
| | `send_reports`, `send_tier2_quota_report`, `refresh_ncq_eligibility`, ... | Schedules | schedule name | schedule |
| account_signup | `create_home` | `async_task`, and a one-off Schedule an hour later when the UID is new | `account_creation` | **category** (and a retry by hand) |
| | `populate_user_from_ad` | `async_task` | `user_attributes` | **category** |
| | `get_user_context` (~2,100 rows on p01) | `async_task` from a view, the result fetched by the page | `status_check` | **category** |
| ticketing | every `ticketing.tasks.*` | `enqueue_ticket` → `async_task` on commit | none | single |
| allocation-blueprint | `apply_blueprint` | signal | none | single |
| | `check_blueprint_attributes`, `report_blueprint_differences` | by hand / Schedule | schedule name when scheduled | schedule |
| billing | `BILLING_TASK_PATH` | `Schedule.objects.update_or_create(name=BILLING_SCHEDULE_NAME)` | schedule name | schedule |
| | `fix_oversubscribed_no_cost_quotas`, `autoallocate_ncq_allotments`, `remove_empty_ncq_allotments` | Schedules | schedule name | schedule |
| coldfront-utils | `@reschedulable` | one-off `schedule(...)`, no name | caller's q_options group, **else the retry Schedule's id** | retry |
| rest_api | none | | | |

### ColdFront core, and fork plugins Tufts doesn't run

| Where | Task | How it's started | Group |
|---|---|---|---|
| core (`add_scheduled_tasks`) | `update_statuses`, `send_expiry_emails` (daily), `send_eula_reminders` (weekly) | Schedules | schedule name |
| `project_openldap` | `add_project`, `remove_project`, `update_project`, `add_user_project`, `remove_user_project` | signals; the project ones pass the model instance | none |
| `freeipa` | `add_user_group`, `remove_user_group` | signals | none |
| `auto_compute_allocation` | `add_auto_compute_allocation` | signal, passes the model instance | none |

The other fork plugins (slurm, xdmod, iquota, ldap_user_search, mokey_oidc, system_monitor) queue
nothing. ColdFront plugins outside this workspace weren't checked.

## 3. Five kinds of value now share one field

1. **Nothing:** most single tasks.
2. **A category:** `starfish`, `admin_group`, `account_creation`, `user_attributes`, `status_check`.
   Many unrelated tasks over months. `IgnoredTask` "Group id (exact)" rules match these.
3. **A schedule's runs:** every firing of a schedule shares its name (or id). django-q does this, and
   no plugin code can opt out except by giving the schedule a group of its own.
4. **One run:** chains (named or a random UUID). The tasks belong together and run close in time.
5. **One retry each:** `@reschedulable` retries without a group get their retry Schedule's id. Each
   such group holds one row, and none of them links back to the attempt before.

Folding should apply only to kind 4. Kinds 2 and 3 must never fold, and kind 5 should become kind 4.


## 4. The rule (decided 2026-12-14): runs are trees

No prefix and no new field.

- **A task queued inside a running task, with no group of its own, gets the running task's id as its
  group.** It's always the parent's id, never the parent's group, so inheritance never adds anything to
  a group someone else made.
- **A row's parent** is the task whose id equals the row's group. A row whose group isn't any task's
  id is **top level**.
- **A headless run** is a top-level group of 32 lowercase hex characters shared by several rows: a chain
  or iter started outside any task, whose group django-q made up (`uuid4().hex`, `humanhash.py:361`),
  or one a caller made the same way (the nightly sync). It folds into one row with no head.
- **Categories and schedule groups** (`starfish`, a schedule's name or id) aren't task ids and aren't
  hex, so they never fold. Nothing has to be converted first, and `IgnoredTask` group rules keep working.

Checked against django-q2 1.11.1:

- A caller **can't choose a task's id**: `async_task` always makes a fresh one and reads no `id` option
  (`tasks.py:21-78`). So a child points at its parent's id, and nothing else is needed.
- A running task **can learn its own id**: `pre_execute` passes the whole task package (`worker.py:92`).
- `pre_enqueue` passes the package of a task being queued **before it's signed**, in whichever process
  queues it (`tasks.py:69`). `coldfront_utils.task_context.stamp_acting_user` already adds the acting
  user to the package there.
- Chains and iters are told apart reliably if ever needed: every chain link's package has a `chain` key,
  the last link's being `[]`, and iter children have `iter_count` (read in the code, and seen by running
  plain tasks, `async_chain` and `Chain` objects with `sync=True`). The tree model doesn't need this.

Why not one flat group per run: putting a child in its parent's group puts it in chain groups too,
which breaks django-q's own reading of them (section 6, item 1). Giving a chain link's children the
link's id instead avoids that, but then the report has to follow links anyway, so the tree costs no more.

## 5. The mechanism: coldfront_utils.task_context

The running task is kept where the acting user already is, so every plugin gets it by installing
`coldfront_utils.task_context`, which Tufts already does.

- **`pre_execute`** keeps the running task's id in a contextvar, and `post_execute_in_worker` puts the
  previous value back. The per-task bookkeeping already there (`_running_tasks`, kept per task because a
  `sync=True` task runs inline inside another) covers it the same way.
- **`current_task_id()`**, new and public: the running task's id, or None outside a task.
- **`pre_enqueue`**: a task queued inside a running task, with no group and not cached, gets
  `group = current_task_id()`. A group the caller gave is never replaced. Cached tasks are skipped
  (section 6, item 2).
- **`@reschedulable`** gives each retry a group explicitly, unless the caller's q_options give one: the
  scheduler queues retries later, outside any task, and would otherwise use the retry Schedule's id.
  **Decided: the first attempt's id**, so a task's retries are listed beneath its first attempt, two
  levels deep. `@reschedulable` already passes its own hidden keywords to each retry and removes them
  before the function runs (`retries`, `wait`, `_acting_user`: `RETRY_ARGUMENTS`). It gains one more,
  `_first_attempt`: when it isn't given, this is the first attempt, so the retry's group and the
  `_first_attempt` passed on are both `current_task_id()`; when it is, both are the value given. It's
  reserved like the others (a task with a parameter of that name is refused when its module loads) and
  is a plain string, so it passes the literal-arguments check. It's passed along rather than worked out,
  because a task can't reliably tell it's a retry: a caller may pass `retries=` on a first call, and its
  group may be its parent's id.

  Rejected: the previous attempt's id. It's a few lines simpler, but a task's attempts would nest one
  inside the other, up to 9 levels for `create_member_folder` (8 retries, 15 minutes apart;
  `create_folders` and the share tasks retry 5 times). The report's walk would take up to ~10 queries a
  page instead of ~2-3, and the display would have to flatten the line again anyway.

What each way of queuing gets:

| Queued from | Group | Shows as |
|---|---|---|
| A web request, or a signal outside a task | none (unchanged) | its own row |
| A Schedule firing (scheduler process, no task running) | the schedule's name (unchanged) | its own row, heading anything it queues |
| Inside a task, with no group | the running task's id | under that task |
| Inside a task, with a group (a category, a chain's group) | the caller's (unchanged) | its own row, or in its chain |
| `async_chain` / `Chain` outside a task | a uuid (django-q, unchanged) | a headless run |
| `async_chain` inside a task | the caller's choice: a uuid (the default) or `current_task_id()` | a headless run, or under the parent |
| A chain's next link (queued by the monitor) | the chain's group, carried in the package | in its chain |
| An iter's children | the iter's group; only the collated row is saved, with the group as its id | one row |
| A `@reschedulable` retry | the first attempt's id, unless q_options give a group | beneath the first attempt |
| `ticketing.enqueue_ticket` inside a task (`on_commit` runs while the task is still running) | the running task's id | under the task that caused the ticket |

Things to get right in the plan:

- `pre_execute` and `post_execute_in_worker` are sent with `send()`, so a failing receiver stops the
  worker. The new code has to log and carry on, like the acting-user code does.
- `sync=True` tasks run inline in the parent's process, so the contextvar is put back when the inner
  task finishes, as the acting user already is.
- A chain named after its parent (`group=current_task_id()`) shares that group with the parent's other
  group-less children, and a `Chain` object reading the group would count them. Only an author who names
  a chain that way can cause it. Document it next to `current_task_id()`.

### What the report does with it

- **Top-level rows**: those whose group isn't any task's id, one query using the primary-key index:
  `Task.objects.filter(~Exists(Task.objects.filter(id=OuterRef("group"))))`. Headless runs (shared hex
  groups among them) fold into one row each.
- **A run's contents** (count, failures): walked level by level for the whole page at once,
  `filter(group__in=<ids at this level>)`, so one query per level (usually 2-3), not one per run.
- **Failures anywhere in a run** surface on its folded row ("27 tasks, 1 failed") and stay visible.
- Opening a run loads its children on demand (htmx). Pagination counts top-level rows.

## 6. Effects on django-q2's own features

1. **Group functions and `Chain` objects.** `count_group`, `result_group(count=n)` (which waits for
   exactly n saved tasks), `fetch_group`, `delete_group`, and a `Chain` object's `current()`,
   `result()` and `fetch()` all treat a group as "only what was put in it". A flat run group would have
   put a chain link's children into the chain's group: `result()` returning a child's result for a link
   that hadn't finished, or waiting forever if the count jumped past n between its 10 ms checks;
   `current()` past the chain's length; `delete_group` deleting a child's failure before anyone saw it.
   `Chain.append()` after `run()` calls `delete_group` too (a chain can't be extended once running: the
   remaining links travel in each link's package). **The tree model never adds to an existing group, so
   none of this happens**, except for a chain an author names after its parent (section 5). No code in
   this workspace uses `Chain` objects or the group functions today.
2. **Cached tasks** (`cached=`) keep their group as a list in the cache (`save_cached`) and never reach
   the Task table. Giving one a group would make django-q keep that list for nothing, and the report
   can't show them anyway, so `pre_enqueue` skips them. Tufts doesn't use `cached` today.
3. **`SAVE_LIMIT` and `SAVE_LIMIT_PER = "group"`.** With `save_limit` N > 0, each successful save
   deletes the oldest success once N are saved (`monitor.py:99-115`). With `SAVE_LIMIT_PER = "group"`,
   only successes in the saved task's group are counted, so each group keeps its own N (meant for "the
   last N runs of each schedule"). A task with no `group` key is counted against **all** successes, and
   its save deletes the oldest success anywhere. Under the tree model:
   - schedule kickoffs keep their schedule's group, so "last N runs of each schedule" still works;
   - each parent's children are a small group of their own and almost never reach N, so they're never
     pruned, and the table keeps growing;
   - pruning is left to group-less saves, which delete the oldest success anywhere, perhaps the head of
     an old run, leaving its children without a parent (they then show as a headless run, since a task
     id is 32 hex characters, but what started them is lost).

   `SAVE_LIMIT_PER = "name"` or `"func"` ignores groups, but can still delete a parent and keep its
   children. So:
   - **Prune by age, a whole run at a time**, not with `SAVE_LIMIT`: a tufts_local command on a daily
     Schedule deletes top-level rows older than a set age together with everything under them, keeping
     failures nobody has acknowledged. Whole trees go together, so nothing is orphaned. Leave
     `save_limit` at 0 (as Tufts has it).
   - **Warn whenever `save_limit > 0`** (decided: every setting of it can orphan children), visibly:
     - a Django system check in `coldfront_utils.task_context` (a `W` warning, shown by `coldfront check`
       and at every `migrate` and worker start), saying pruning will delete parents and keep their
       children, and suggesting the age-based cleanup instead. With `SAVE_LIMIT_PER = "group"` it adds
       that runs won't be pruned at all, so the table keeps growing;
     - the same warning on the task report page, beside the queue health status, since that's where
       admins look and the check's output only reaches whoever reads the deploy log.
4. **django-q's admin pages** filter by group (`list_filter = ("group", ...)`), listing every distinct
   group. The 621 chain groups on p01 already make it long, and every parent with children adds one.
   Nothing breaks; the filter gets less useful and slower. Use the task report instead.
5. **Admin "Resubmit"** re-queues a task with its group (`admin.py:22`), from a web request, so a
   resubmitted task stays under its parent. Worker process titles show the group (cosmetic).

## 7. What each existing task gets

| Task | Today | Under the rule | Code change |
|---|---|---|---|
| Nightly sync: kickoff, batches, summary, summary retries | kickoff: schedule group; the rest: a uuid (`chain-nightly-sync`, not pushed) | the batches, summary and its retries as one headless run; the kickoff its own row | none. Optional later: `group=current_task_id()` puts the run under the kickoff (safe: the kickoff queues nothing else, nothing reads the group with `Chain` methods) |
| Member folders, tickets, etc. caused by a sync batch | none | under that batch | none |
| Project-user chain from signals (`add_project_user_to_group` → `add_project_user_to_allocations`) | uuid | a headless run; the 621 old ones on p01 fold too | none |
| storage `get_storage_quotas_batch` / `get_storage_usage_batch` → per-resource batches | dispatcher: schedule group; children: none | children under the dispatcher | none |
| storage `create_share` → backend create task, and its waits | create task: none; waits: retry Schedule id | waits under the create task; the create task under whatever task queued it, if any | none (`@reschedulable` does it) |
| storage `create_folders` / `create_member_folder` and their waits | none, then retry Schedule id | as above | none |
| storage `set_storage_quota` → backend `set_quota` | none | its own row, or under the task that queued it | none |
| tufts_local `index_new_allocation` and its waits | `starfish` | waits beneath the first attempt; under the task that queued it, if any | drop the group (decided); the name prefix `add_sf_tags_alloc_activate_` still identifies it |
| tufts_local `update_sf_approver_tags`, `set_sf_owner_tag` | `starfish` | own row, or under the task that queued it | drop the group (decided) |
| user-management `sync_project_admin_group`, `sync_project_user_admin_group` | `admin_group` | as above | drop the group (decided) |
| account_signup `create_home` and its hour-later retry | `account_creation` | the retry under the attempt that scheduled it | drop the group (decided); the retry is a hand-made Schedule, not `@reschedulable`, so it passes `current_task_id()` as its group itself |
| account_signup `populate_user_from_ad` | `user_attributes` | own row, or under the task that queued it | drop the group (decided) |
| account_signup `get_user_context` | `status_check` | not saved | `save=False` or cached only (decided), and look for a way to get this on page view without a task |
| ticketing tasks | none | own row from a request; under the task that caused them | none |
| allocation-blueprint `apply_blueprint` | none | as ticketing | none |
| billing and tufts_local scheduled reports | schedule group | unchanged | none |
| ColdFront core schedules, `project_openldap`, `freeipa`, `auto_compute_allocation` | schedule group / none | unchanged; anything they queue inside a task goes under it | none |

Only coldfront_utils is needed for runs to work. The category groups are dropped (decided) so their
tasks join runs. Before dropping one, check p01's `IgnoredTask` table for group rules naming it and
replace each with a name-prefix rule. The report's display and filtering will be rethought in the plan
anyway.

## 8. Decisions (2026-12-14) and what's still open

1. **Retries go beneath the first attempt**, through a new hidden `_first_attempt` keyword in
   `@reschedulable` (section 5). First chose the previous attempt, then switched: the extra work is about
   a dozen lines, and it keeps a task's attempts two levels deep instead of up to 9.
2. **Tasks caused across plugins stay together**: a ticket caused by a storage task, member folders
   caused by a sync batch, go under the task that caused them. No opt-out.
3. **Drop the category groups** (`starfish`, `admin_group`, `account_creation`, `user_attributes`,
   `status_check`). The report's display and filtering get rethought in the plan.
4. **`get_user_context`**: `save=False` or cached only, and look for a better way to get that
   information on page view. To check: how the page reads the task's result (with `cached`, it would
   read it with `result_cached`).
5. **coldfront-utils 0.8.0** carries the mechanism; the report change in tufts_local follows it.
6. **Warn whenever `save_limit > 0`**, as a system check and on the task report page (section 6, item 3).
7. **Allocation-page monitoring** finds each request's first task and shows its tree, with no group per
   allocation (section 9).
8. **Queued and running tasks** are shown through short-lived markers in django-q's broker Redis (section 10), kept by
   `task_context` (section 10).

Still open: the cleanup schedule's age (90 days for successes?).

## 9. Monitoring a request on the allocation page

An earlier idea (2026-12-11, not built) was to queue every per-allocation storage task with
`group="storage:allocation:<pk>"` and list that group on the allocation page, for admins, polled with
htmx until done. A task has only one group, so that can't sit alongside the tree model. The tree model
serves it at least as well (agreed 2026-12-14):

- The page finds **the first task of each request** for the allocation, and shows everything beneath it:
  retries, the backend storage task, ticketing's ticket, Starfish tags, member folders, from any plugin
  and with no plugin changes. A group per allocation would get those only if every plugin adopted it.
- The dispatch step (`set_storage_quota`, `create_share`) becomes a task, so a failure inside the request
  ("no quota", "no task configured") leaves a row too.
- Finding a request's first task, options for the plan:
  1. **A task-name convention**: the dispatch task is named with its allocation, such as
     `set_storage_quota_allocation_<pk>`, and the page looks it up by name. Match with care, so `_12`
     doesn't find `_112`. `IgnoredTask` name-prefix rules keep working if names start with what the task
     does.
  2. The existing `share_creation_task_id` / `quota_update_task_id` attributes (not new state, but only the
     latest request, and only those two tasks).
- Still wanted alongside it: the status worked out when the page loads (the quota asked for compared with
  the quota storage reports), and history from simple_history instead of storage's stamp attributes.
- Queued and running tasks show too, through the cache markers in section 10, so a request appears the
  moment it's queued and the page polls until nothing in it is queued or running. That settles the
  earlier open choice (a time limit, or watching the `*_task_id` attributes).

## 10. Queued and running tasks (decided 2026-12-14): short-lived markers

**Superseded in part (2026-12-14):** the markers live in **django-q's broker Redis**, through
`get_broker().connection`, with an atomic set of the ids in flight, not in Django's cache. See phase 1,
item 4 of [task-runs-plan.md](task-runs-plan.md). The rest of this section still holds, with "the cache"
read as the broker's Redis.

What can be seen without anything new:

| State | Where it lives | Visible? |
|---|---|---|
| Waiting retry or one-off schedule | a `Schedule` row | Yes (the report lists them). A retry's schedule has the first attempt's id as its group, so it can show beneath that attempt ("retry at 10:15") |
| Queued, in Redis | the broker's list in Redis db 0, one signed package per task | Readable (list it and unsign each), but the report's queued table reads only the ORM broker's table, which is empty on Redis |
| Queued, buffered in the cluster | the cluster's in-memory queue: the pusher takes up to `queue_limit` (default workers², `conf.py:153`) tasks out of Redis ahead of the workers | No: only a count, `Stat.task_q_size` |
| Running | the worker's memory | No: `Stat` records worker process ids and queue sizes, not tasks |
| Finished | a `Task` row | Yes |

The decision: `coldfront_utils.task_context` keeps a short-lived marker per task in **Django's cache**,
which on the hosts is Redis db 1, shared by the web and worker processes
(`coldfront-ansible/group_vars/all/main.yml:30-35`):

- **`pre_enqueue`** writes `task:<id>`: queued, with name, func, group, acting user and time.
- **`pre_execute`** changes it to running, with the start time.
- **`post_execute_in_worker`** deletes it; the `Task` row takes over.
- Each marker expires after the task's timeout plus a margin, so nothing is left behind.
- **A `Task` row always wins over a marker.** A task killed for running too long never reaches
  `post_execute_in_worker`, so its marker lingers until it expires, but the cluster saves a failure row
  for it ("Task exceeded maximum timeout").
- Cached tasks (`cached=`) are skipped, as in `pre_enqueue`'s group stamping: they never reach the table.
- The receivers log and carry on if the cache fails: `pre_execute` and `post_execute_in_worker` are sent
  with `send()`, so an exception would stop the worker.

This replaces reading the Redis list, and covers the buffered tasks the list misses.

- **No new state in the database:** nothing to migrate, prune or keep consistent. Clearing the cache only
  hides what's in flight for a moment.
- Caveats: Redis runs `volatile-lru` at 256 MB, so under memory pressure it evicts keys with a time limit
  first, markers included (they're tiny, and a lost one only affects the display). The markers need
  `task_context` in both the web and worker processes, as Tufts already has it. A site whose cache isn't
  shared between processes (local memory) would see nothing; the plan should add a system check for that.
- For the plan: how the report finds markers (a key prefix and a scan, or one index key holding the ids
  in flight), and the margin on the time limit.

## 11. The acting user on the task report (decided 2026-12-14)

**Shown, not filtered, for now.** `task_context` puts `acting_user` in a task's result only when the
task succeeded and returned a dict; a failure's result is its traceback, so who queued a failed task
isn't recorded. `Task.result` is pickled, so the database can't filter on it.

- **Show it:** the report already decodes each row's result for the page (`_unpickled`), so it reads
  `result.get("acting_user")`. Queued and running rows take it from their cache markers (section 10). A
  run's first task shows it; its children inherit the same user. Failed rows and non-dict results show
  nothing.
- **Later, if filtering is wanted:** a small model in `coldfront_utils.task_context` (`task_id` one-to-one
  to django-q's `Task`, deleted with it, and an indexed `username`), written by a `post_execute` receiver
  (sent by the monitor right after it saves the row, `monitor.py:45-55`, with the acting user still in
  the package, failures included). It would also close the failure gap. Backfill old rows from their
  results. Not built: a new table, which the user wants to avoid unless filtering proves necessary.
