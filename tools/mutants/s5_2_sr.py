"""Planted bugs of 5.2 SR (the stuck row: a session reopened in the Claude app with nothing run since stays the end it
was; projections.untouched_reopen). Prefix "sro:". Run only against tests/test_agents_stuck_reopen.py."""

P = "core/agents/projections.py"

MUTANTS = [
    (P, "        reopen_end = untouched_reopen(state, transitions)  # (an end already newest: the same row)",
     "        reopen_end = None", "sro: the rule is off (a reopen sits on Running now as Idle again)"),
    (P, "    while i >= 0 and obs[i][2] in STALE_STATUSES and (obs[i][4] in state.registry_obs or obs[i][4] in state.soft_obs):",
     '    while i >= 0 and obs[i][2] != "ended":', "sro: working or a wait after the end is skipped like an idle"),
    (P, "    while i >= 0 and obs[i][2] in STALE_STATUSES and (obs[i][4] in state.registry_obs or obs[i][4] in state.soft_obs):",
     "    while i >= 0 and obs[i][2] in STALE_STATUSES:", "sro: a hook's Stop idle after the end counts as untouched"),
    (P, "        real = real or obs[i][4] not in state.registry_obs", "        real = real or obs[i][4] in state.registry_obs",
     "sro: the registry's end counts as the real one, another source's does not"),
    (P, "        real = real or obs[i][4] not in state.registry_obs", "        real = obs[i][4] not in state.registry_obs",
     "sro: only the cluster's oldest end decides whether the end is real"),
    (P, "        return None  # the registry's end alone: a missed file, not a closed session",
     "        pass  # the registry's end alone: a missed file, not a closed session",
     "sro: a registry blink (no SessionEnd) ends a live session"),
    (P, "    if max(state.turn_begun, state.last_activity) > newest_end:", "    if max(state.turn_begun, state.last_activity) > obs[-1][0]:",
     "sro: activity is compared with the reopen's newest observation, not the end"),
    (P, "    if max(state.turn_begun, state.last_activity) > newest_end:", "    if max(state.turn_begun, state.last_activity) > obs[i + 1][0]:",
     "sro: activity is compared with the cluster's oldest end, not its newest"),
    (P, "    if max(state.turn_begun, state.last_activity) > newest_end:", "    if state.last_activity > newest_end:",
     "sro: a prompt after the end does not count as a new turn"),
    (P, "    if max(state.turn_begun, state.last_activity) > newest_end:", "    if state.turn_begun > newest_end:",
     "sro: activity after the end does not count"),
    (P, '    index = max(n for n, entry in enumerate(transitions) if entry[1] == "ended")',
     "    index = len(transitions) - 1", "sro: the reopen's idle stretch stays in the transitions"),
    (P, "            transitions = transitions[:reopen_end[1] + 1]\n", "",
     "sro: the transitions are not cut at the end"),
    (P, '            status, waiting, since, source = "ended", None, reopen_end[0], "observed"',
     '            status, waiting, source = "ended", None, "observed"', "sro: since stays the reopen's, not the end's"),
    (P, "    if any(start > newest_end for start, _end, _label in state.bg.values()):",
     "    if False:", "sro: background work started after the end is not a resume"),
]
