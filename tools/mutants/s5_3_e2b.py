"""Planted bugs of 5.3 E2b (docs/briefs/s5-3-e2b.md: fewer false pings, plus the small-fix batch items 1-9). Prefix
"e2b:". Run only against tests/test_s5_3_e2b.py tests/test_bg_subagent_wait.py tests/test_agents_cs.py
tests/test_turn_label.py tests/test_side_session_turn_sy.py tests/test_background_work.py
tests/test_wi_n_status_matches_page.py. Items 4 (the row's words) and 5/7 (the buttons) have their UI side in Vitest,
per the frontend plan; only their backend decisions are planted here."""

Y, PJ, S, A, AL = ("core/agents/your_turn.py", "core/agents/projections.py", "core/agents/stuck.py", "core/agents/api.py",
                   "core/agents/alerts.py")
SR, Q, ST, C, W = ("core/agents/status_route.py", "core/agents/quiet.py", "core/agents/agents_settings.py",
                   "core/agents/collector.py", "core/agents/loop_wiring.py")

MUTANTS = [
    # 1. a helper finishing is not the user's turn while the session it reports to still works
    (Y, "        if held:\n            continue  # 5.3 E2b item 1", "        if False:\n            continue  # 5.3 E2b item 1",
     "e2b: a helper's close never holds the parent's turn (the wake hold is gone)"),
    (Y, "-FOCUS_SKEW_S <= now.timestamp() - pj._parse_ts(at) < HELPER_WAKE_S",
     "-FOCUS_SKEW_S <= now.timestamp() - pj._parse_ts(at)", "e2b: the wake hold never ends (a session never woken is never listed)"),
    (Y, '        held = (row.turn_label == "continuing" or woke) and helper_wake(', '        held = (row.turn_label != "your_turn") and helper_wake(',
     'e2b: an unlabelled turn is held by the wake hold too (a 2 min delay on every turn after background work)'),
    (Y, "        if row.status != \"idle\" and row.turn_label != \"your_turn\" and row.own_work is not None:\n            continue",
     "        if False:\n            continue", "e2b: a transcript end before the idle is listed while its own work runs"),
    (Y, "        return True  # 5.3 E2b item 1: held while the session it reports to still works",
     "        return False  # 5.3 E2b item 1: held while the session it reports to still works",
     "e2b: a side session is listed while its starter still works"),
    (Y, "    if row.wake_parent is False:\n        return False  # fix round M1",
     "    if False:\n        return False  # fix round M1",
     "e2b: a side session started without waking its starter is held too (M1 lost)"),
    (Y, "row.turn.machine_prompt > end  # the wake itself", "row.turn.machine_prompt < end  # the wake itself",
     "e2b: a turn whose wake was read before its work is listed in that gap"),
    (PJ, '            if node.link != "subagent" or not parent', '            if not parent',
     "e2b: a side session's own work covers its starter (a hung starter is never stuck)"),
    (Y, "    if parent.status in WORKING_LIKE or parent.open_call is not None:\n        return True",
     "    if parent.open_call is not None:\n        return True", "e2b: a working starter is not busy"),
    # 2. a run waiting on its own background work is never "may be stuck"
    (S, "        if run_id in waiting:\n            continue", "        if False:\n            continue",
     "e2b: a run waiting on its own test run is stuck"),
    (PJ, "            own_work = background  # 5.3 E2b item 2", "            own_work = None  # 5.3 E2b item 2",
     "e2b: a working run's own open work is never seen"),
    # 3. the label lapses on the staleness anchor
    (PJ, "now.timestamp() - _parse_ts(last_active_of(state)) > STALE_IDLE_S:\n        return None\n    if pending:",
     "now.timestamp() - _parse_ts(end) > STALE_IDLE_S:\n        return None\n    if pending:",
     "e2b: the label lapses at the turn end's six hours (a done row falls back to Idle)"),
    (PJ, '    last_active = max(state.last_activity, state.obs[-1][0] if state.obs else "", state.info[0])\n    return last_active',
     '    last_active = max(state.last_activity, state.info[0])\n    return last_active',
     "e2b: the staleness anchor drops the newest observation"),
    # 4. a saved job's row reads its own limit
    (A, '"limit_s": value.get("limit_s") if type(value.get("limit_s")) is int and 0 < value["limit_s"] <= 86_400\n            else None',
     '"limit_s": None', "e2b: a job's own limit is never served"),
    (A, 'type(value.get("limit_s")) is int and 0 < value["limit_s"] <= 86_400',
     'type(value.get("limit_s")) in (int, float, bool, str) and 0 < int(float(value["limit_s"])) <= 86_400',
     "e2b: a planted limit is served unchecked"),
    # 5. Seen on a failure
    (PJ, "            if row.failure_seen:\n                continue  # 5.3 E2b item 5", "            if False:\n                continue  # 5.3 E2b item 5",
     "e2b: a failed row marked seen stays on Needs you"),
    (AL, '        return None if row.failure_seen else "failed"', '        return "failed"',
     "e2b: a failed row marked seen still raises its alert"),
    (PJ, '        failed = row.outcome == "fail" and isinstance(marked, str) and marked >= failure_at(row)',
     '        failed = row.outcome == "fail" and isinstance(marked, str)', "e2b: a seen mark from before clears a new failure"),
    (PJ, '        failed = row.outcome == "fail" and isinstance(marked, str) and marked >= failure_at(row)',
     '        failed = row.outcome == "fail" and isinstance(marked, str) and marked >= row.since',
     "e2b: a seen failure comes back when the resumed run changes status"),
    # 6. the snooze reaches the status answer
    (SR, "        attention = [i for i in attention if i[\"run_id\"] not in held]", "        attention = list(attention)",
     "e2b: status: a snoozed row stays in the status answer's counts and rows"),
    (SR, "                   *((a.run_id, a.raised_at, None) for a in alerts.open_alerts(counted, now))]",
     "                   ]", "e2b: status: the alerts' times are not part of a row's anchor (a split unlike the app's)"),
    (Q, "        if isinstance(run_id, str) and isinstance(ts, str):\n            anchors[run_id] = max(anchors.get(run_id, \"\"), ts)",
     "        if isinstance(run_id, str) and isinstance(ts, str):\n            anchors.setdefault(run_id, ts)",
     "e2b: split: a row's anchor is its first entry, not its newest (a new failure never wakes it)"),
    # 7. Mark finished
    (PJ, "        return True  # 5.3 E2b item 7: Mark finished (apply_marks)", "        return False  # 5.3 E2b item 7: Mark finished (apply_marks)",
     "e2b: a marked run stays in Running now"),
    (PJ, "    if row.turn_begun > marked_at:\n        return False", "    if False:\n        return False",
     "e2b: a new turn start never ends a Mark finished"),
    (C, "    if not projections.finishable(row):\n        return 400, {\"error\": \"run busy\"}",
     "    if row.status == \"ended\":\n        return 400, {\"error\": \"run busy\"}", "e2b: collector: a working run can be marked finished"),
    (ST, "    if new.finished_runs != settings.finished_runs:  # 5.3 E2b item 7",
     "    if False:  # 5.3 E2b item 7", "e2b: settings: another change drops the finished marks"),
    (Y, "        if row.marked_finished:\n            continue  # 5.3 E2b item 7", "        if False:\n            continue  # 5.3 E2b item 7",
     "e2b: a marked run is still Your turn"),
    # 8. done in the status answer
    (SR, '    for row in pj.finished_runs(board.visible):  # 5.3 E2b item 8', '    for row in []:  # 5.3 E2b item 8',
     "e2b: status: a done session has no row"),
    (SR, '            "done": _n(len(pj.finished_runs(board.visible)))}', '            "done": 0}',
     "e2b: status: counts.done is always 0"),
    # review round (finding 7: the pieces both answers rest on)
    (SR, "    rows = pj.apply_marks(rows, finished, seen)", "    rows = dict(rows)",
     "e2b: status: the user's marks are not applied (Mark finished and Seen reach the app only)"),
    (C, "        rows = projections.apply_marks(rows, self.settings.finished_runs, self.settings.seen_map())",
     "        rows = dict(rows)", "e2b: collector: the health number ignores Seen"),
    (C, '            items = [i for i in items if i["run_id"] not in held]', "            items = list(items)",
     "e2b: collector: the health number ignores snoozes"),
    ("server.py", 'refused == "run busy":', 'refused == "run-busy":', "e2b: server: a busy refusal loses its word"),
    # 9. the loop state line
    (W, "move the file away or delete it, then restart the collector: ", "move the file away or delete it: ",
     "e2b: the loop state line does not say to restart the collector"),
]

EQUIVALENT = {
    "e2b: status: the alerts' times are not part of a row's anchor (a split unlike the app's)":
        "every open alert's raised_at is at most the time of an entry already listed for its row (an attention item's "
        "since, a stuck row's since or a turn's end; a failure's alert time, projections.failure_at, is at most the "
        "row's since), so leaving the alerts out never moves a row's newest anchor; kept for parity with api.quiet_split",
}
