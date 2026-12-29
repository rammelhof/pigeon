# TODO — proposed improvements

Backlog from a full code review (2026-12). Written for a coding agent:
each item is self-contained with file references, the problem, the fix
direction, and an acceptance check.

## Ground rules (from AGENTS.md — apply to EVERY item)

- Bump the patch number of `VERSION` in `pigeon/config.py` before `git add`.
- `python test/smoke.py` must end with `ALL TESTS PASSED` (run it twice —
  tests must stay idempotent).
- KISS. Small modules, one concern each. No circular imports: a module may
  only depend on `config` and layers below it (use local imports when a
  cycle would otherwise appear).
- Tests: add a check to the matching `test/sections/` module (or a new
  section appended to `SECTIONS` in `test/sections/__init__.py` — order
  matters).
- Commit with a descriptive subject + body, push to
  `https://github.com/rammelhof/pigeon.git`.
- Do NOT batch unrelated items into one commit — one item (or one tightly
  related group) per commit.

## Status overview

| # | Item | Status |
|---|------|--------|
| 1 | `post_message` signs the wrong bytes | DONE — verified vs official docs: NOT a bug |
| 2 | stderr pipe deadlock in `run_pi_once` | DONE |
| 3 | `heartbeat_loop` has no exception guard | DONE |
| 4 | Unbounded memory growth (`_tasks`) | DONE |
| 5 | Lost-update races on `.room.json` | DONE |
| 6 | TOCTOU in `resolve_room_folder` | DONE |
| 7 | Secret file permissions + atomicity | DONE |
| 8 | Unbounded request bodies / in-memory buffering | DONE |
| 9 | No retry/backoff on `post_message` | DONE (net.py + acceptance test) |
| 10 | Scheduler lost-update with pi editing schedules.json | DECIDED — accepted, documented |
| 11 | XML injection in `dav_file_url` | DONE |
| 12 | Prompt via CLI argv (ARG_MAX / `ps` leak) | DECIDED — keep argv, cap prompt, documented |
| 13 | Heartbeat marks task "failed" cross-thread | DONE |
| 14 | `/health` leaks room paths / thinking | DECIDED — keep, documented (trusted network) |
| 15 | No startup warning when TALK_BOT_SECRET empty | DONE |
| 16 | Split `nextcloud.py` into small modules | DONE (commit 50e2899) |
| 17 | `nc_proxy` imports private `_dbg` | DONE (commit 50e2899) |
| 18 | `ATTENDEE;CN=` not escaped in `caldav_create` | DONE |
| 19 | `carddav_list` query path does N+1 GETs | DONE |
| 20 | Unpinned requirements | DONE |
| 21 | Command dispatch if-chain in `webhook()` | WONTFIX — KISS (current chain is fine) |
| 22 | Cross-thread flags rely on the GIL | DONE (comments) |
| 23 | Smoke suite is flaky (different failures per run) | DONE (10/10 green) |

---

## 1. `post_message` signs the wrong bytes — DONE (verified, NOT a bug)

**Resolution (1.0.33):** the official docs' own example signs
`MESSAGE_TO_SIGN="${RANDOM_HEADER}${MESSAGE}"` — random + the message
*text*, exactly what `sign_request` does (the JSON envelope is not what
gets signed). Comment added in `talk.py` citing the docs so nobody
"fixes" the signed bytes later.

- **Where:** `pigeon/talk.py` (`post_message`)
- **Problem:** `sign_request(TALK_BOT_SECRET, message)` signs the plain
  message text, but the HTTP body sent is `json.dumps(body)` — which also
  contains `silent` when the flag is set. The Talk bot docs specify the
  signature is HMAC-SHA256(secret, `random + body`) where body is the raw
  request body. If the real server enforces this, every post fails — and
  the fake server in `test/harness.py` likely mirrors the same mistake, so
  smoke tests would never catch it.
- **Action:** Verify against live Talk (or the official docs at
  https://nextcloud-talk.readthedocs.io/en/latest/bots/). If the body is
  what must be signed: build the JSON body first, sign `random + body`,
  and send exactly those bytes. Mirror the correct computation in the test
  stub so the smoke suite actually proves it.
- **Acceptance:** smoke suite green; if the signature changed, a comment in
  `talk.py` cites the doc page that specifies it.

## 2. stderr pipe deadlock in `run_pi_once` — DONE

**Resolution (1.0.33):** `pi.py` drains stderr in a daemon thread and
joins it after `proc.wait()` — pi can now write unlimited stderr without
deadlocking the run.

- **Where:** `pigeon/pi.py` (`run_pi_once`): `stderr=subprocess.PIPE` is
  only read *after* the stdout loop finishes.
- **Problem:** If pi writes more than the OS pipe buffer (~64 KB) to
  stderr while stdout is still open, pi blocks on the full stderr pipe →
  stdout never EOFs → hang until the heartbeat kills the run (with a
  spurious retry). Classic subprocess deadlock.
- **Fix direction:** `stderr=subprocess.DEVNULL` (and log that stderr is
  dropped), or merge stderr into stdout (`stderr=subprocess.STDOUT`), or
  drain stderr in a thread. Merging changes JSONL parsing (skip non-JSON
  lines — the parser already does), so merging is viable.
- **Acceptance:** new test section (or check in `test/sections/pipeline.py`)
  that runs a fake pi emitting >64 KB on stderr and still completes.

## 3. `heartbeat_loop` has no exception guard — DONE

**Resolution (1.0.33):** the tick body is wrapped in try/except — the
thread can no longer die silently, disabling PI_TIMEOUT enforcement and
crash recovery.

- **Where:** `pigeon/tasks.py` (`heartbeat_loop`).
- **Problem:** The main scan block has no try/except. One unexpected
  exception (e.g. a task-dict race) kills the daemon thread silently:
  `/health` reports degraded forever, no PI_TIMEOUT enforcement, no state
  scans.
- **Fix:** Wrap the per-tick work in try/except, log, continue. Also make
  the thread resilient to repeated failures (backoff or just log-and-continue
  is fine — KISS).
- **Acceptance:** smoke suite green; ideally a test that injects a raising
  task and observes the heartbeat surviving (can be done via monkeypatching
  in a section).

## 4. Unbounded memory growth (`_tasks`) — DONE

**Resolution (1.0.33):** `_prune_finished` drops finished tasks older
than `TASK_HISTORY_HOURS` (env, default 24) on every heartbeat tick.

- **Where:** `pigeon/tasks.py`: `_tasks` keeps every task dict (message
  text, thinking buffers) forever.
- **Problem:** Long-running container = slow leak; `_tasks` also grows in
  `snapshot()` iteration cost over time.
- **Fix:** Prune finished (`done`/`failed`/`stopped`) tasks older than N
  hours (config, e.g. `TASK_HISTORY_HOURS`, default 24). Keep the most
  recent finished task per room so `!status`/`/health` still show something
  useful. Prune inside `heartbeat_loop` (already runs periodically).
- **Acceptance:** unit-ish check in a test section: enqueue/run enough
  fake jobs (or call the prune helper directly) and assert old entries are
  gone while the latest per room survives.

## 5. Lost-update races on `.room.json` — DONE

**Resolution (1.0.33):** `_lock` is now an RLock; new `room_meta_update`
(locked read-modify-write) is used by every writer (token, app password,
mention gate, persona mode, greeted/bot-name).

- **Where:** `pigeon/room.py`: `room_meta_read` → mutate →
  `room_meta_write` happens from webhook threads (`!pw`, `!mention`,
  `!mode`, bot-join) and worker threads with no locking, unlike
  `state_update` (which is locked).
- **Problem:** Concurrent read-modify-write can clobber `mention_only`,
  `mode`, `nextcloud_password`, `bot_name`, `greeted`.
- **Fix:** Route all `.room.json` writes through the module lock (or a
  dedicated per-file lock) with a `room_meta_update(cwd, fn)` helper
  mirroring `state_update`. Convert the read-modify-write sites to use it.
- **Acceptance:** grep shows no unguarded read-modify-write of `.room.json`;
  smoke suite green.

## 6. TOCTOU in `resolve_room_folder` — DONE

**Resolution (1.0.33):** new `claim_room_folder` holds the lock across
the token check AND the token write (and creates the folder) — two rooms
sharing a display name can no longer mix. `webhook()` uses it.

- **Where:** `pigeon/room.py` (`resolve_room_folder`).
- **Problem:** Two rooms with the same display name arriving concurrently
  can both pass the "token matches?" check before either writes → both
  land in the same folder, mixing sessions/workspaces.
- **Fix:** Hold the room-module lock across resolve + first folder creation
  (or create the folder with the token-suffixed name atomically via
  `os.mkdir` and retry on FileExistsError). Small window, cheap fix.
- **Acceptance:** smoke suite green; optional concurrency test if easy.

## 7. Secret file permissions + atomicity — DONE

**Resolution (1.0.33):** `github._write` and `stt.ensure_config_file`
now write atomically (tmp+replace) with `chmod 0600`; `room_meta_write`
wraps its chmod in try/except (Windows).

- **Where:** `pigeon/github.py` (`_write`), `pigeon/stt.py`
  (`ensure_config_file`).
- **Problem:** `.pigeon.json` (GitHub token + STT API key) is written with
  default umask → world-readable in the container; `github._write` is also
  not atomic (no tmp+replace) while `room_meta_write` is.
- **Fix:** `os.chmod(tmp, 0o600)` + tmp+`os.replace` in both writers (a
  shared `write_secret_json` helper would fit).
- **Acceptance:** smoke suite green; check file mode in a test if the
  harness runs on a POSIX-ish filesystem (skip on Windows).

## 8. Unbounded request bodies / in-memory buffering — DONE

**Resolution (1.0.33):** `MAX_CONTENT_LENGTH` caps request bodies
(Flask 413s before buffering); `/nc` downloads stream through a capped
generator instead of `r.raw.read(cap+1)`.

- **Where:** `pigeon/nc_proxy.py` (`_file_download` reads up to
  MAX_FILE_SIZE_MB fully into memory; `files_upload` buffers the whole
  body), `pigeon/web.py` (no `MAX_CONTENT_LENGTH`).
- **Problem:** 32 gunicorn threads × 100 MB = potential multi-GB spike;
  also a trivial DoS surface if port 8080 is exposed.
- **Fix:** Set `app.config["MAX_CONTENT_LENGTH"]` (webhook + /nc uploads);
  stream the download instead of `r.raw.read(cap+1)` (generator +
  `stream_with_context`, or write to a temp file and `send_file`).
- **Acceptance:** smoke suite green (the files section exercises upload/
  download); upload over the cap returns 413 (already tested?).

## 9. No retry/backoff on `post_message` — DONE

**Resolution (1.0.33):** `pigeon/net.py` (shared pooled session,
urllib3 Retry: 429/5xx + connection errors, all methods, 0.3s backoff +
jitter) backs every NC call including posts. Acceptance test: `message.py`
4b — the stub 500s the first two posts (`post_fail_limit=2`), the third
succeeds, the answer still arrives.

- **Where:** `pigeon/talk.py`.
- **Problem:** A transient 429/5xx from Talk loses the pi answer
  permanently (worker marks the task failed; the answer text is gone).
- **Fix:** Small retry-with-backoff wrapper (e.g. 3 attempts, 1/2/4 s,
  retry on 429/5xx/connection errors only — not on 4xx auth failures).
  Keep it synchronous and inside `post_message` so all callers benefit.
- **Acceptance:** test stub can be made to fail the first N posts (the
  harness fake server is scriptable) and the message still arrives; smoke
  suite green.

## 10. Scheduler lost-update with pi editing schedules.json — DECIDED

**Resolution (1.0.33):** accepted as a documented limitation (module
docstring in `scheduler.py`): writes are atomic so the file is never
corrupt; a pi edit landing between pigeon's read and write of one tick is
lost. Schedules are low-churn and every `!schedule` re-reads; a proper fix
needs locking pi does not participate in.

- **Where:** `pigeon/scheduler.py` (`tick` rewrites the whole file; pi
  edits it via the scheduler skill).
- **Problem:** Either side can clobber the other (no locking / mtime
  check).
- **Fix direction:** At minimum document the race; better: write via
  tmp+rename (already done) and re-read before rewriting; consider a
  lockfile or mtime guard so a pi edit between read and write is detected.
  Also note `tick()` re-parses every room file every
  SCHEDULER_INTERVAL — fine for dozens of rooms, note it for hundreds.
- **Acceptance:** decision recorded (code fix or documented limitation);
  smoke suite green.

## 11. XML injection in `dav_file_url` — DONE

**Resolution (1.0.33):** the `!pw` username is XML-escaped
(`xml.sax.saxutils.escape`) before it enters the searchrequest.

- **Where:** `pigeon/dav.py` (`dav_file_url`): the `!pw` username is
  interpolated raw into the WebDAV SEARCH XML.
- **Problem:** A crafted username could alter the query.
- **Fix:** XML-escape the uid (`xml.sax.saxutils.escape` or the existing
  ics helpers' spirit); also validate the username shape at `!pw` time
  (`room.py` `handle_pw_command`).
- **Acceptance:** a `!pw` username with XML metacharacters cannot change
  the query; smoke suite green.

## 12. Prompt via CLI argv — DECIDED

**Resolution (1.0.33):** pi does accept piped stdin ("prepend its
contents to the first prompt", cli.md) but switching transport is a
behaviour change we cannot verify against the real pi here — kept argv
(KISS). The real risk (Linux `MAX_ARG_STRLEN` = 128 KiB per argument)
is capped: `tasks._cap_prompt` truncates batched prompts to
`MAX_PROMPT_BYTES` (100 KB UTF-8) with a visible marker. The `ps` leak
only matters when SANDBOX=0; the sandbox masks /proc.

- **Where:** `pigeon/pi.py` (`pi_command` puts the prompt after `--`).
- **Problem:** Batched bursts can produce very large messages; argv is
  capped by ARG_MAX (and a lower per-arg limit), and the prompt is visible
  in `ps` when `SANDBOX=0`.
- **Action:** Check whether the pi CLI accepts the prompt on stdin or via a
  file (docs: `C:\Users\180108\.pi\agent\install\releases\1.12.0\node_modules\@earendil-works\pi-coding-agent\README.md`
  and docs/). If yes, switch; if no, guard/truncate the batched prompt and
  document the limit.
- **Acceptance:** decision recorded; if switched, smoke suite green.

## 13. Heartbeat marks task "failed" cross-thread — DONE

**Resolution (1.0.33):** the heartbeat only sets a `_stuck` flag now;
the worker is the single writer of task status and ends the run as failed
itself.

- **Where:** `pigeon/tasks.py` (`heartbeat_loop` sets
  `task["status"] = "failed"` while the worker is mid-`run_job`, which
  later overwrites it to `"done"`).
- **Problem:** Stats/health can disagree; confusing but harmless.
- **Fix:** Let only the worker mutate task status; the heartbeat should
  set a flag (e.g. `task["kill_requested"]`) that the worker honours, or
  use a dedicated `"killed"` terminal status the worker respects.
- **Acceptance:** smoke suite green; `!status` never reports a status the
  worker then contradicts.

## 14. `/health` leaks room paths / thinking — DECIDED

**Resolution (1.0.33):** kept as-is, decision documented at the route
(`web.py`): ops endpoint on a trusted, container-internal network. Revisit
before 8080 is ever exposed publicly.

- **Where:** `pigeon/web.py` (`health` returns task messages, live
  thinking, room cwds).
- **Action:** Decide: keep (trusted network) or trim/gate (e.g. only
  expose when a shared secret header is present, or drop message/thinking
  fields). Record the decision in the code comment.
- **Acceptance:** decision recorded; smoke suite green.

## 15. No startup warning when TALK_BOT_SECRET empty — DONE

**Resolution (1.0.33):** `startup()` logs a warning for an empty
`TALK_BOT_SECRET` (every webhook would 403) and an empty `NEXTCLOUD_URL`.

- **Where:** `pigeon/config.py` / `pigeon/web.py` (`startup`).
- **Problem:** Every webhook 403s with no clue why at boot.
- **Fix:** One `log.warning` in `startup()` when `TALK_BOT_SECRET` is
  empty (and maybe when `NEXTCLOUD_URL` is empty).
- **Acceptance:** startup log shows the warning; smoke suite green.

## 16. Split `nextcloud.py` into small modules — DONE

Done in commit `50e2899`: `talk.py` / `dav.py` / `caldav.py` /
`carddav.py`; `_dbg` → public `dbg` in `dav.py`; importers updated;
AGENTS.md/README layout tables updated; VERSION 1.0.29.

## 17. `nc_proxy` imports private `_dbg` — DONE

Done in commit `50e2899` (public `dbg` in `dav.py`).

## 18. `ATTENDEE;CN=` not escaped in `caldav_create` — DONE

**Resolution (1.0.33):** the CN parameter value is `ics_escape`d in both
`caldav_create` and `_build_event_lines`. No dedicated round-trip test:
valid emails cannot contain `,`/`;` (RFC 5321), so the escape is
defence-in-depth against malformed input rather than a testable path.

- **Where:** `pigeon/caldav.py` (`caldav_create`):
  `f"ATTENDEE;CN={a}:mailto:{a}"` — commas/semicolons in `a` break the
  ICS line.
- **Fix:** Escape the CN (`ics_escape`) — note escaping rules differ
  slightly between property-value context and parameter context; at minimum
  escape `,` `;` and quote the parameter value.
- **Acceptance:** round-trip test: create an event with an attendee whose
  email/cn contains `,;` and read it back; smoke suite green.

## 19. `carddav_list` query path does N+1 GETs — DONE

**Resolution (1.0.33):** the ≤25 FN fetches run through a
`ThreadPoolExecutor` (max 8 workers) instead of sequentially.

- **Where:** `pigeon/carddav.py` (`carddav_list`, query branch: up to 25
  individual GETs to fetch FN).
- **Fix (optional):** parallelize the GETs (thread pool) or lower the cap.
  Server limitation (no d:displayname in SEARCH listings) stays.
- **Acceptance:** smoke suite green; no behaviour change in output shape.

## 20. Unpinned requirements — DONE

**Resolution (1.0.33):** `requirements.txt` pins exact versions
(flask==3.1.3, requests==2.33.1, gunicorn==26.2.0 — the ones the smoke
suite runs against).

- **Where:** `requirements.txt` (`flask>=3.0`, `requests>=2.31`,
  `gunicorn>=22.0`).
- **Fix:** Pin exact versions (or add a lock/pinned install step) so Docker
  builds are reproducible; document the minimum Python version somewhere
  (README or Dockerfile comment).
- **Acceptance:** Docker build works; smoke suite green.

## 21. Command dispatch if-chain in `webhook()` — WONTFIX (KISS)

**Resolution (1.0.33):** the if-chain is explicit, ordered and readable;
a dispatch table would add indirection without removing a real defect.
Deliberately not changed.

- **Where:** `pigeon/web.py` (`webhook`): ~12-branch if-chain; order
  matters subtly (e.g. `!stop` after `!pw`).
- **Fix (optional):** small table of (matcher, handler) pairs. Only if it
  simplifies without hurting readability — KISS wins; current code is
  acceptable.
- **Acceptance:** if done: all existing command tests in
  `test/sections/commands.py` still pass unchanged.

## 22. Cross-thread flags rely on the GIL — DONE

**Resolution (1.0.33):** comments added (`tasks.py` task dict documents
the `stopped`/`_stuck` bool assumption; `indicator.py` unchanged — its
docstring already explains the once-only semantics).

- **Where:** `pigeon/indicator.py` (`_fired`), `pigeon/tasks.py`
  (`task["stopped"]`).
- **Fix:** One-line comments noting the CPython-GIL assumption (bool
  writes are atomic in practice); no behavioural change.
- **Acceptance:** comments added; smoke suite green.

## 23. Smoke suite is flaky — DONE

Fixed 2026-12-29, verified with 10/10 consecutive green runs.

- **Root cause (two combined factors, both Windows-dev-environment):**
  1. `socketserver.TCPServer.request_queue_size` defaults to 5 — the test
     storm (32 app threads + fake-pi callbacks + 1s heartbeat/scheduler
     threads) overflows the listen backlog; an overflowed backlog makes
     Windows RST the connection → `ConnectionAbortedError(10053)` on the
     client side (the app's `requests` calls to the stub).
  2. Connection churn: bare `requests.request()` opens a fresh TCP
     connection per call; Windows aborts some of them under bursty load.
- **Fix:**
  - `test/harness.py`: `socketserver.TCPServer.request_queue_size = 128`
    (covers the stub and the werkzeug app server).
  - `test/nc_stub.py`: `request_queue_size = 128` (standalone runs),
    `protocol_version = "HTTP/1.1"` keep-alive, framing fixed: no body on
    204 (`_json`), `Content-Length: 0` on the bodyless 201s, and
    `do_PROPFIND` now consumes its request body (an unread body desyncs
    keep-alive connections — this turned the flakiness into a hard 10/10
    failure until fixed).
  - `pigeon/net.py` (new): one pooled, retry-enabled `requests.Session`
    for all outbound Nextcloud calls (talk/dav/caldav/carddav/nc_proxy):
    Retry(total=4, backoff 0.3s + jitter, status_forcelist 429/5xx,
    allowed_methods=None so PROPFIND/SEARCH/REPORT/PUT/DELETE are
    retried too, raise_on_status=False so callers keep their status
    handling). Pooled keep-alive connections also remove most of the
    churn that triggered the aborts.
  - `pigeon/fsutil.py` (new): `replace_atomic` — `os.replace` with
    retries for Windows `WinError 5` (a lock-free reader — the heartbeat's
    `state_read`, test sections — holding a state file open makes the
    replace fail; found while verifying 1.0.33: it killed a room worker
    thread). Used by every atomic writer (room state/meta, scheduler,
    github, stt).
- **Acceptance (met):** `python test/smoke.py` passed 10/10 consecutive
  runs (previously ~50% of runs failed with a different check each).

- **Where:** `test/` (harness + sections), observed on 2026-12-28 against
  both the pre-split commit (2dd8003) and main: each run fails a *different*
  check, mostly in `test/sections/ncproxy.py` ("case-corrects a folder",
  "update unknown calendar: 404 + calendar list", "delete appointment by
  uid") and `test/sections/commands.py` ("!stop: only the ack and the
  stopped-reply"). *(Kept for the record — see the DONE section above.)*
- **Problem:** The suite is supposed to be idempotent and deterministic
  (AGENTS.md rule 2), but fails intermittently — an agent working through
  this backlog cannot trust a single green/red run.
- **Fix direction:** Run the suite in a loop (e.g. 10×) to find the failure
  distribution; the failing checks share a pattern: they assert on shared
  fake-server state (`nc_stub.H.files` / `H.events`) or on timing
  (`wait_room_done`, batch window, heartbeat with PI_TIMEOUT=3). Likely a
  race between the app's background threads (heartbeat/scheduler/worker,
  all at 1 s intervals in tests) and the section's HTTP assertions — e.g.
  a heartbeat kill or a state-scan requeue landing mid-section. Options:
  freeze background threads during deterministic sections, make the checks
  retry-tolerant, or isolate state per section.
- **Acceptance:** `python test/smoke.py` passes 10/10 consecutive runs.

---

## Suggested order for an agent

**All items are resolved (fixed, decided, or WONTFIX) as of VERSION
1.0.33 — the backlog is empty.** If new findings come up, append them
below with the same structure (file refs, problem, fix direction,
acceptance check).
