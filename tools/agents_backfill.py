"""One-shot, user-run backfills of what a newer Claude adapter derives differently (A6 review S3, A3b). Counts only.

    python tools/agents_backfill.py --cache-split [--dry-run] [--store PATH] [--claude-dir DIR]
    python tools/agents_backfill.py --refold [--dry-run] [--store PATH] [--claude-dir DIR] [--antigravity-dir DIR]
    python tools/agents_backfill.py --images [--dry-run] [--store PATH] [--antigravity-dir DIR]

--refold (A3b): runs stored before adapter 1.3.0 have the project hash of their raw cwd, so a side session in
<project>/.claude/worktrees/<name> has its own project, and a cwd written in another case or with other separators too.
The collector's cursors are past those lines, so nothing re-reads them. This re-reads the transcripts that still exist,
through the adapter (read scope, sanitizing, the fold), and REWRITES the project_label of each Claude run.started the store
already holds whose hash differs, in place (same seq), in ONE transaction that also bumps the store's rewrite_gen (readers
rebuild). Nothing is inserted, no cursor moves, no other field or event type is touched. Runs whose transcripts Claude has
already deleted keep their old hash (the stale-session rule hides most of them from the live board anyway).

--refold, launch worktrees (wi-p): a session in one of MissionControl's own worktrees
(%LOCALAPPDATA%/MissionControl/worktrees/h-<repo id>/<mc-... or loop-...>) was stored with that worktree's own project
hash, one project per loop proposer. The same re-read folds it into its launch repo's project (the repos of
agents-launch.json next to the store, the root from LOCALAPPDATA as the launcher reads it); an id no launch repo has
keeps its hash. Run it from a shell that sees the real LOCALAPPDATA, as the collector does.

--refold, loop work folders (wi-q): a loop's eval or grader session runs in
<store folder>/launch/loops/<run id>/work (or below it), and was stored with that folder's own project hash, one project
per loop run. The same re-read folds it into the loop repo's project, the loop row's own: the run's repo folder from the
launcher's state file next to the store (launch/launches.json, the loop runs it still keeps), else, for a run pruned from
it since, the project_label of the loop's own stored run.started (a hash: no path is involved). An unknown run keeps its
hash.

--refold, Antigravity (A3d): a conversation whose workspace is inside Antigravity's own worktrees folder
(~/.gemini/antigravity/worktrees/<id>/<name>) was stored with that folder's own project hash. This reads the summaries DB
once, through the adapter (a private copy, named columns only, the same worktree fold: the one real project its
project_id maps to, else none), and for every stored Antigravity run.started of such a conversation REWRITES its
project_label to the folded hash, or REMOVES it when the mapping is not unique (never a wrong project, never the worktree's
own hash). Same transaction rules as above; nothing else is touched. Conversations not in the DB any more keep theirs.

--images (A8): Antigravity adapter 1.2.0 stores one zero-token usage event of imagen-3.0-generate-002 per generate_image
call in a DONE step (priced $0.04 each at read time). The collector's cursors are past the steps it read before, so this
re-reads the Antigravity transcripts that still exist, through the adapter (its read scope, the tool NAME and the step
status only), and INSERTS only those image events, with no cursor:
  - only for runs the store already holds (a stored run.started): wiped history stays gone; a pruned event id is refused
    by the store as always;
  - an image already stored is not inserted again (same event id), so running it twice adds nothing;
  - no cursor moves, and no other event type is written.

--cache-split (A6 review S3):

Usage events stored by Claude adapter 1.0.0 have no cache_write_1h (so all their cache writes price at the 5-minute rate)
and no speed / service_tier / inference_geo. The store fills those into an already stored usage event when the same event
comes again (Store._reconcile, once each, never changing a value), but the collector's cursors are past those lines, so
nothing re-reads them. This tool re-reads the Claude transcripts that still exist, through the adapter (its read scope and
sanitizing), and re-appends ONLY usage events the store already holds, with no cursor:
  - nothing is inserted: wiped or pruned history stays gone (an id not in the store is skipped);
  - no cursor moves, and no other event type is touched;
  - an existing value never changes (the store fills absent or null fields only).
Transcripts Claude has already deleted (older than about 3 days) cannot be re-read: their usage keeps the 5-minute rate.

The collector must be stopped: the tool takes the collector's own instance mutex and lock file, and refuses if either is
held. It never creates a store or a salt: both must exist.
"""

import argparse
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.agents import agents_settings, collector, launcher, paths, projects, schema  # noqa: E402
from core.agents.adapters import antigravity  # noqa: E402
from core.agents.adapters.claude_transcript import ClaudeTranscriptAdapter  # noqa: E402
from core.agents.salt import SALT_FILE, Salt  # noqa: E402
from core.agents.store import Store, _bump_rewrite_gen  # noqa: E402

EXIT_OK, EXIT_ERROR, EXIT_RUNNING, EXIT_USAGE = 0, 1, 3, 2


def backfill(store: Store, home: Path, salt: Salt, *, dry_run: bool) -> dict:
    """Re-read the transcripts under home; fill the new usage fields into stored usage events. Returns counts."""
    stored = {e["event_id"]: e["data"] for e in store.iter_events() if e["type"] == "usage"
              and e["agent"]["kind"] == "claude-code"}
    counts = {"stored_usage": len(stored), "reread_usage": 0, "repeats": 0, "not_in_store": 0, "nothing_to_fill": 0,
              "to_fill": 0, "filled": 0, "reassigned": 0, "inserted": 0}
    seen: set[str] = set()  # a message's usage repeats on each of its stream records: one event id, counted once
    adapter = ClaudeTranscriptAdapter(home, salt)
    for batch in adapter.poll(lambda cursor_id: None, force_flush=True):  # from the start of every file; no cursor kept
        todo = []
        for event in batch.events:
            if event["type"] != "usage":
                continue
            if event["event_id"] in seen:
                counts["repeats"] += 1
                continue
            seen.add(event["event_id"])
            counts["reread_usage"] += 1
            old = stored.get(event["event_id"])
            if old is None:
                counts["not_in_store"] += 1  # wiped, pruned, or never stored: never inserted here
                continue
            if not any(event["data"].get(k) is not None and old.get(k) is None for k in schema.USAGE_FILL_FIELDS):
                counts["nothing_to_fill"] += 1
                continue
            counts["to_fill"] += 1
            todo.append(event)
        if todo and not dry_run:
            result = store.append(todo)  # no cursor: the collector's cursors stay where they are
            counts["filled"] += result.filled
            counts["reassigned"] += result.reassigned  # the usual A1 claim rule, as on any re-read
            counts["inserted"] += result.inserted
    return counts


def images(store: Store, root: Path, salt: Salt, *, dry_run: bool) -> dict:
    """A8: re-read the Antigravity transcripts under root; insert the image usage events of runs the store holds. Counts."""
    runs, ids = set(), set()
    for event in store.iter_events():
        if event["agent"]["kind"] != antigravity.AGENT_KIND:
            continue
        if event["type"] == "run.started":
            runs.add(event["run_id"])
        elif event["type"] == "usage" and event["data"].get("images"):
            ids.add(event["event_id"])
    counts = {"stored_runs": len(runs), "stored_images": len(ids), "reread_images": 0, "repeats": 0, "run_not_in_store": 0,
              "already_stored": 0, "to_insert": 0, "inserted": 0}
    seen: set[str] = set()
    adapter = antigravity.AntigravityTranscriptAdapter(root, salt)
    for batch in adapter.poll(lambda cursor_id: None, force_flush=True):  # from the start of every file; no cursor kept
        todo = []
        for event in batch.events:
            if event["type"] != "usage" or not event["data"].get("images"):
                continue
            if event["event_id"] in seen:
                counts["repeats"] += 1
                continue
            seen.add(event["event_id"])
            counts["reread_images"] += 1
            if event["run_id"] not in runs:
                counts["run_not_in_store"] += 1  # wiped, pruned, or never stored: never inserted here
            elif event["event_id"] in ids:
                counts["already_stored"] += 1
            else:
                counts["to_insert"] += 1
                todo.append(event)
        if todo and not dry_run:
            counts["inserted"] += store.append(todo).inserted  # no cursor: the collector's cursors stay where they are
    return counts


class _RawFoldAdapter(ClaudeTranscriptAdapter):
    """Hand checks: the adapter, also noting for each cwd it folds the hash an adapter before 1.3.0 stored for it (the
    salted hash of the raw cwd, exactly Sanitizer.hashed) next to the folded one. Hashes only, in memory only: the cwd
    itself is never kept. It lets a refold carry a project name from a key that no stored run has any more (a refold
    run before this fix moved its runs) to the folded key."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.raw_folds: dict[str, set] = {}  # raw cwd hash -> {folded hash (None: no project)}
        self.loop_hashes: dict = {}  # wi-q: loop run id -> its stored project hash (loop_hashes), for pruned runs
        self.loop_stored_folds = 0  # second review R-Q-4: cwds folded by a stored hash (counted runs only)

    def _stored_loop_hash(self, cwd) -> str | None:
        """wi-q: the stored loop project hash for a cwd in the work folder of a loop run the launcher's state file no
        longer holds (pruned: MAX_RUNS_KEPT). A run the state file still maps folds through the path as live. The hash
        is a launch repo's already, so nothing is suggested (this adapter has no suggestion book anyway)."""
        run = projects.loop_run_of(cwd, self.launch_fold)
        if run is None or run not in self.loop_hashes or projects.launch_repo_path(cwd, self.launch_fold) is not cwd:
            return None
        return self.loop_hashes[run]

    def _project(self, cwd, *, count: bool = True, root=None):
        stored = self._stored_loop_hash(cwd)
        folded = stored if stored is not None else super()._project(cwd, count=count, root=root)
        self.loop_stored_folds += stored is not None and count
        raw = self.sanitizer.hashed(cwd)
        if raw is not None and raw != folded:
            self.raw_folds.setdefault(raw, set()).add(folded)
        return folded


def launch_keep(store: Store, folder: Path, salt: Salt) -> frozenset:
    """wi-p: the project hashes of every launch repo, for refold's `keep`: the current repos of agents-launch.json next to
    the store (salt.hash of each folder's project key) and every repo ever launched (each stored run.launched's
    `project`, so a repo removed since keeps its folded rows too), plus (second review R-P-1) the project_label of every
    launcher-sourced run.started: a loop run emits no run.launched, only that (loop_wiring), so a repo used only for loops
    is kept too. Hashes only."""
    repos = launcher.load_settings(folder / launcher.SETTINGS_FILE).repos
    keep = {projects.project_hash_of(r.path, salt.hash) for r in repos}
    for e in store.iter_events():
        if e["type"] == "run.launched":
            keep.add(e["data"].get("project"))
        elif e["type"] == "run.started" and e["source"]["kind"] == launcher.SOURCE_KIND:
            keep.add(e["data"].get("project_label"))  # R-P-1: a loop run's repo
    return frozenset(h for h in keep if agents_settings.valid_project_hash(h))


def loop_hashes(store: Store) -> dict:
    """wi-q: {loop run id: the loop repo's project hash} from the store's own loop run.started events (loop_wiring emits
    one per loop run, launcher-sourced, on the run id that names its `loops/<run id>` folder, with project_label =
    _project_label). Only events the launcher made (source kind, script agent, the loop's own native key) with a valid
    hash count; the schema already makes every run id a UUID. Hashes only: no path is involved."""
    found = {}
    for e in store.iter_events():
        run_id = e["run_id"]
        if e["type"] == "run.started" and e["source"]["kind"] == launcher.SOURCE_KIND \
                and e["agent"]["kind"] == schema.AGENT_KIND_SCRIPT \
                and e["source"]["native_id"] == f"loop:{run_id}:run.started" \
                and agents_settings.valid_project_hash(e["data"].get("project_label")):
            found[run_id] = e["data"]["project_label"]
    return found


def refold(store: Store, home: Path, salt: Salt, *, dry_run: bool, moves: dict | None = None,
           raw_folds: dict | None = None, launch=None, keep=frozenset(), loops: dict | None = None) -> dict:
    """A3b: re-read the transcripts under home; rewrite the project_label of stored Claude run.started events whose folded
    project hash differs. Returns counts. Hand checks: `moves` (when given) gets event id -> (old hash, new hash) for every
    rewrite (also in a dry run), and `raw_folds` the pre-1.3.0 raw cwd hash -> folded hashes seen, for carry_labels().
    wi-p: `launch` (projects.LaunchFold, main() builds the collector's) also folds a cwd in one of MissionControl's
    worktrees into its launch repo's project, as the adapter does live since 1.6.0. `keep` (launch_keep): the launch
    repos' project hashes. A stored label in it is never moved to another hash (`kept_launch`): a session in the repo's
    own folder re-reads to that same hash anyway, so only a run without the right fold (a shell with another LOCALAPPDATA,
    a repo removed since) could move a folded worktree row back to the worktree's own project. The limit: a later fold
    change that moves rows OFF a launch repo's hash would be held back too (counted as kept_launch).
    wi-q: `launch.loops` (the collector's LoopFold) folds a cwd in a loop's work folder into the loop repo's project, as
    the adapter does live since 1.7.0; `loops` (loop_hashes) maps a run pruned from the state file to its stored hash.
    Those hashes are launcher-sourced run.started labels, so they are in `keep` too: never un-folded."""
    stored = {e["event_id"]: e for e in store.iter_events() if e["type"] == "run.started"
              and e["agent"]["kind"] == "claude-code"}
    counts = {"stored_started": len(stored), "reread_started": 0, "not_in_store": 0, "no_project": 0, "unchanged": 0,
              "kept_launch": 0, "to_refold": 0, "refolded": 0}
    todo: dict[str, str] = {}  # event id -> the new project hash
    adapter = _RawFoldAdapter(home, salt)
    adapter.launch_fold = launch
    adapter.loop_hashes = dict(loops or {})  # wi-q
    for batch in adapter.poll(lambda cursor_id: None, force_flush=True):  # from the start of every file; no cursor kept
        for event in batch.events:
            if event["type"] != "run.started" or event["event_id"] in todo:
                continue
            counts["reread_started"] += 1
            old = stored.get(event["event_id"])
            new = event["data"].get("project_label")
            if old is None:
                counts["not_in_store"] += 1  # wiped, pruned, or never stored: never inserted here
            elif new is None:
                counts["no_project"] += 1
            elif old["data"].get("project_label") == new:
                counts["unchanged"] += 1
            elif old["data"].get("project_label") in keep:
                counts["kept_launch"] += 1  # wi-p: never unfolded by a run that lacks the fold
            else:
                todo[event["event_id"]] = new
    counts["to_refold"] = len(todo)
    counts["loop_from_store"] = adapter.loop_stored_folds  # wi-q R-Q-4: sessions of pruned loop runs (stored hash)
    if moves is not None:
        moves.update({eid: (stored[eid]["data"].get("project_label"), new) for eid, new in todo.items()})
    if raw_folds is not None:
        for raw, folded in adapter.raw_folds.items():
            raw_folds.setdefault(raw, set()).update(folded)
    if todo and not dry_run:
        conn = store._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            for event_id, new in todo.items():
                event = stored[event_id]
                event["data"]["project_label"] = new
                schema.validate_event(event)  # a hash, never anything else
                counts["refolded"] += conn.execute(
                    "UPDATE events SET body = json_set(body, '$.data.project_label', ?) WHERE event_id = ? "
                    "AND type = 'run.started'", (new, event_id)).rowcount
            _bump_rewrite_gen(conn)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    return counts


def refold_antigravity(store: Store, root: Path, salt: Salt, copy_dir: Path, *, dry_run: bool,
                       moves: dict | None = None) -> dict:
    """A3d: rewrite (or remove) the project_label of stored Antigravity run.started events of worktree conversations,
    by the adapter's fold over one read of the summaries DB. Returns counts. Hand checks: `moves` as in refold() (a
    removed label moves to None)."""
    counts = {"ag_rows": 0, "ag_worktree_runs": 0, "ag_stored_started": 0, "ag_unchanged": 0, "ag_to_refold": 0,
              "ag_refolded": 0, "ag_removed": 0}
    adapter = antigravity.AntigravitySummariesAdapter(root, salt, copy_dir=copy_dir)
    rows = adapter._rows() if adapter._present() else None
    if not rows:
        return counts
    rows = [row for row in rows if isinstance(row.get("conversation_id"), str)
            and antigravity.ID_RX.fullmatch(row["conversation_id"])]  # the rows the live poll folds over
    counts["ag_rows"] = len(rows)
    flagged = [(row.get("conversation_id"), bool(row.get("_worktree"))) for row in rows]
    antigravity.fold_worktrees(rows)
    target = {antigravity.run_id_of(conv): row.get("project") for (conv, worktree), row in zip(flagged, rows)
              if worktree and isinstance(conv, str) and antigravity.ID_RX.fullmatch(conv)}
    counts["ag_worktree_runs"] = len(target)
    todo: dict[str, str | None] = {}
    for event in store.iter_events():
        if event["type"] != "run.started" or event["agent"]["kind"] != antigravity.AGENT_KIND \
                or event["run_id"] not in target:
            continue
        counts["ag_stored_started"] += 1
        new = target[event["run_id"]]
        if event["data"].get("project_label") == new:
            counts["ag_unchanged"] += 1
        else:
            todo[event["event_id"]] = new
            if moves is not None:
                moves[event["event_id"]] = (event["data"].get("project_label"), new)
    counts["ag_to_refold"] = len(todo)
    if todo and not dry_run:
        conn = store._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            for event_id, new in todo.items():
                if new is None:
                    counts["ag_removed"] += conn.execute(
                        "UPDATE events SET body = json_remove(body, '$.data.project_label') WHERE event_id = ? "
                        "AND type = 'run.started'", (event_id,)).rowcount
                else:
                    if not re.fullmatch(r"h:[0-9a-f]{16}", new):  # a salted hash, never anything else
                        raise ValueError("not a hash")
                    counts["ag_refolded"] += conn.execute(
                        "UPDATE events SET body = json_set(body, '$.data.project_label', ?) WHERE event_id = ? "
                        "AND type = 'run.started'", (new, event_id)).rowcount
            _bump_rewrite_gen(conn)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    return counts


CARRY_PREFIX = "label_carried:"  # second review: store meta key of a carry made: label_carried:<old hash>><new hash>


def carry_labels(store: Store, settings_path: Path, moves: dict, raw_folds: dict, *, dry_run: bool) -> dict:
    """Hand checks: after a refold, give each project name (a label on an old project hash) to the key its runs moved to.
    A label moves from key K to key D only when:
      * every stored run of K moved, and all to D (none stayed on K, none went elsewhere or lost its project), or K has no
        stored run left but every transcript cwd that hashed to K before 1.3.0 folds to D (a refold before this fix);
      * D has no label of its own (an existing label is NEVER overwritten), and no other moving label competes for D.
    Everything else is a conflict, counted (never named). The old label stays where it was (nothing is ever lost). The
    settings file is written like the collector writes it (agents_settings.save: atomic, private), only while the
    collector is stopped (main() holds its lock), and never over a file that could not be read. Returns counts.
    Second review: each carry (old key -> new key) is recorded in the store's meta table (hashes only) and never made
    again, so a name the user later removed from the new key is not brought back by the next --refold
    (`labels_carried_before` counts the ones skipped for that, in the dry run too)."""
    counts = {"labels_to_carry": 0, "labels_carried": 0, "label_conflicts": 0, "labels_unreadable": 0,
              "labels_carried_before": 0}
    settings = agents_settings.load(settings_path)
    if settings.status == "invalid":
        counts["labels_unreadable"] = 1  # never written over (the collector's own rule, fix round 2)
        return counts
    if not settings.labels:
        return counts
    stay: dict[str, int] = {}  # project hash -> stored run.started still on it (any agent kind: labels are per hash)
    for event in store.iter_events():
        label = event["data"].get("project_label") if event["type"] == "run.started" else None
        if isinstance(label, str) and event["event_id"] not in moves:
            stay[label] = stay.get(label, 0) + 1
    dest: dict[str, set] = {}  # old key -> the keys its runs move to (None: no project)
    for old, new in moves.values():
        if isinstance(old, str):
            dest.setdefault(old, set()).add(new)
    for raw, folded in raw_folds.items():
        dest.setdefault(raw, set()).update(folded)
    done = {row[0][len(CARRY_PREFIX):] for row in
            store._conn.execute("SELECT key FROM meta WHERE substr(key, 1, ?) = ?", (len(CARRY_PREFIX), CARRY_PREFIX))}
    wanted: dict[str, set] = {}  # new key -> the label texts that would move to it
    sources: dict[str, list] = {}  # new key -> the old keys carrying to it
    for key, text in settings.labels.items():
        targets = dest.get(key)
        if not targets:
            continue  # nothing moved away from this key
        target = next(iter(targets))
        if len(targets) == 1 and f"{key}>{target}" in done:
            counts["labels_carried_before"] += 1  # carried by an earlier refold: never again
        elif stay.get(key) or len(targets) != 1 or target is None:
            counts["label_conflicts"] += 1  # split, partly moved, or moved to no project
        elif target in settings.labels:
            counts["label_conflicts"] += settings.labels[target] != text  # the same name already there: nothing to do
        else:
            wanted.setdefault(target, set()).add(text)
            sources.setdefault(target, []).append(key)
    new, carried = settings, []
    for target, texts in sorted(wanted.items()):
        if len(texts) != 1:
            counts["label_conflicts"] += len(texts)  # two names for one project: the user picks
            continue
        try:
            new = agents_settings.with_label(new, target, next(iter(texts)))
        except agents_settings.SettingsError:  # the label limit
            counts["label_conflicts"] += 1
            continue
        counts["labels_to_carry"] += 1
        carried += [f"{CARRY_PREFIX}{key}>{target}" for key in sources[target]]
    if counts["labels_to_carry"] and not dry_run:
        agents_settings.save(settings_path, new)
        conn = store._conn  # autocommit (isolation_level None): one explicit transaction, like the refold's
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.executemany("INSERT OR IGNORE INTO meta(key, value) VALUES (?, '1')", [(k,) for k in carried])
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        counts["labels_carried"] = counts["labels_to_carry"]
    return counts


def main(argv=None, env=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--cache-split", action="store_true",
                      help="fill cache_write_1h (and the request-type fields) into stored Claude usage")
    mode.add_argument("--refold", action="store_true",
                      help="A3b: rewrite stored Claude project hashes with the side-session fold")
    mode.add_argument("--images", action="store_true",
                      help="A8: insert the billed Antigravity images (generate_image) of runs the store already holds")
    parser.add_argument("--dry-run", action="store_true", help="count what would be filled; write nothing")
    parser.add_argument("--store", help="the event store (default: %%LOCALAPPDATA%%\\MissionControl\\agents\\events.sqlite3)")
    parser.add_argument("--claude-dir", help="the Claude folder (default: ~/.claude)")
    parser.add_argument("--antigravity-dir", help="--refold (A3d), --images (A8): the Antigravity folder "
                        "(default: ~/.gemini/antigravity)")
    args = parser.parse_args(argv)
    try:
        default = paths.default_path(env)
    except paths.StorePathError:
        default = None
    store_path = Path(args.store) if args.store else default
    if store_path is None or not store_path.is_file():
        print("no store found: nothing to fill")
        return EXIT_USAGE
    folder = store_path.parent
    if not (folder / SALT_FILE).is_file():
        print("no salt next to the store: refusing (the ids could not match)")
        return EXIT_USAGE
    mutex = collector.NamedMutex(collector.mutex_name(store_path, default))
    if not mutex.acquire():
        print("the collector is running: stop it first")
        return EXIT_RUNNING
    lock = collector.FileLock(folder / collector.LOCK_FILE)
    try:
        if not lock.acquire():
            print("the collector is running: stop it first")
            return EXIT_RUNNING
        try:
            salt = Salt.load_or_create(folder)  # the salt file exists (checked above): this only loads it
            home = Path(args.claude_dir) if args.claude_dir else Path.home() / ".claude"
            gemini = Path(args.antigravity_dir) if args.antigravity_dir else Path.home() / ".gemini" / "antigravity"
            with Store(store_path, salt, require_private=True, checkpoint_every=0) as store:
                moves: dict = {}  # hand checks: what the refold moved, for carry_labels
                raw_folds: dict = {}
                if args.images:
                    counts = images(store, gemini, salt, dry_run=args.dry_run)
                elif args.refold:
                    keep = launch_keep(store, folder, salt)  # wi-p
                    counts = refold(store, home, salt, dry_run=args.dry_run, moves=moves, raw_folds=raw_folds,
                                    loops=loop_hashes(store),  # wi-q: runs pruned from the state file
                                    launch=collector.launch_fold(folder, env), keep=keep)
                else:
                    counts = backfill(store, home, salt, dry_run=args.dry_run)
                if args.refold:  # A3d: the Antigravity worktree fold, from a private copy in the store's tmp folder
                    copy_dir = folder / "tmp"
                    collector.ensure_private_dir(copy_dir, name="antigravity copy folder")
                    counts.update(refold_antigravity(store, gemini, salt, copy_dir, dry_run=args.dry_run, moves=moves))
                    # hand checks: the project names follow their runs (the settings file next to the store)
                    counts.update(carry_labels(store, folder / agents_settings.SETTINGS_FILE, moves, raw_folds,
                                               dry_run=args.dry_run))
        finally:
            lock.release()
    except Exception as error:  # counts only, never a path or a value
        print(f"backfill stopped by an error ({type(error).__name__})")
        return EXIT_ERROR
    finally:
        mutex.release()
    print(("dry run: " if args.dry_run else "") + ", ".join(f"{k}={v}" for k, v in counts.items()))
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
