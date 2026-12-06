"""Template for a step's planted bugs (5.2 MP). Copy to `tools/mutants/<step>.py` (no leading underscore: files starting
with "_" are skipped). Nothing else to edit: the tool lists this folder in file-name order, after its own older list.

MUTANTS: (file, old, new, label). `old` and `new` may be tuples of strings (several replacements that make one bug).
Labels start with the step's prefix ("xx1: ...") and must be unique across every file and the old list.
COPY_FILES (optional): extra files the step's tests read, copied into the scratch copy (names relative to the repo).
EQUIVALENT (optional): label -> the reason a planted bug that changes no behaviour is expected to survive.
"""

MUTANTS = []
# COPY_FILES = ["frontend/src/example.ts"]
# EQUIVALENT = {"xx1: label": "why it cannot change behaviour"}
