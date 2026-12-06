# What you are doing

You are improving the instructions a model follows for one task. The instructions live in `harness/`. Each round, you
change them once; Mission Control then scores your version and keeps it only if it is clearly better.

## The task

Read `loop.json` for the goal. In this template the task is answering small arithmetic questions with the number only.

### Some mistakes cost more than others

The grader also reports `error_cost`: each wrong answer costs according to a small weight table frozen with the
grader (in this template, an answer off by one costs 0.5, any other wrong number 1, and an answer that is not a number
at all 2). It is reported beside `accuracy` on every run, so you can see a version that turns "not a number" answers
into near misses lower its cost even when it gets no more answers exactly right. You can't read or change the table.

## What you may read

- `harness/` (your instructions), `data/` (practice and check items), `loop.json` and this file.
- The numbers you are given: your parent version's scores on the practice items and the check items.
- The failure details of practice items, at the paths you are given.

You can't see the unseen items or their results, and you must not try: the files are not in your folder and reading
them is denied. They decide whether your version is kept.

## What you may change

Only files in `harness/`. Anything else is refused before scoring ("Edited files outside harness/").

- **Rung 5A** (`"rung": "5A"` in loop.json): add new files under `harness/skills/` only. Don't edit or delete existing
  files ("Skill library is add-only").
- **Rung 5B**: change at most 40 lines in all ("Patch too big").
- Keep `harness/` under 400 lines per file and 1,500 lines in total, with no very long lines ("Too long").
- A version identical to an earlier one is skipped.
- So is a version that makes the same kind of change, gaining on the same practice slices, as two earlier tries that
  made no clear difference on the check items.

## What you are told about earlier tries

For each earlier try from the same parent version: the kind of change its writer named, the practice slices it gained
most on, its diff, its practice and check scores, and why it was not kept. Anything decided once a try reached the unseen
items reads "not kept". Use it to try something different.

## Say what kind of change you made

End your reply with one last line holding only one of these words: `add_rule`, `change_rule`, `delete_rule`, `reorder`,
`add_skill`, `change_skill` or `other`. Mission Control also works the kind out from your diff and notes when the two
differ.

## How your version is judged, in order

1. The cheap checks above.
2. Scores on the practice and check items. Every hard check must pass (for example "answers are numbers").
3. If it beats its parent on the check items: one score on the unseen items. It must be better by more than the noise
   (the run-to-run spread and a fixed margin), and, on rung 5B, break no more than a few items that used to pass.
4. A version that passes all of this waits for the user's approval. Nothing is kept without it.

Write instructions that help on every item, not ones that fit a single practice item: those don't carry over to the
unseen items.
