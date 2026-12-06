"""Public export fix round 4 planted bugs (docs/briefs/public-export-fix4.md): the reviewed allow lists.

Run with: --prefix "pex4:" --jobs 3 -- tests/test_public_export.py
(No planted bug for the home-path fixes: core/agents/suggestions.py changed only a comment and
frontend/src/shell/LaunchSettings.tsx only a placeholder text, so no test can tell a wrong rebuild apart.)
"""

F = "tools/public_export.py"

MUTANTS = [
    (F, '    "AppData",  # the standard', '    # the standard', "pex4: siblings: the AppData skip is dropped"),
    (F, '    "Dashboard Project",  # this project', '    # this project', "pex4: siblings: the own folder name skip is dropped"),
    (F, '    "mc-demo",  # a coincidence', '    # a coincidence', "pex4: siblings: the mc-demo skip is dropped"),
    (F, '    "frontend/src-tauri/Cargo.toml": ("long_token",),',
     '    "frontend/src-tauri/Cargo.toml": ("long_token",), "core/agents/api.py": ("hex_run",),',
     "pex4: exempt: an unreviewed file is added to the exemptions"),
    (F, '    "tests/fixtures/bbc_world.xml": ("long_token",),', '    "tests/fixtures/bbc_world.xml": ("long_token", "bearer"),',
     "pex4: exempt: an exempt file's rules are widened"),
    (F, '    "tests/fixtures/bbc_world.xml": ("long_token",),', '    "tests/fixtures/": ("long_token",),',
     "pex4: exempt: a folder-wide exemption"),
    (F, '    "frontend/src/loops/__fixtures__/loops.json": ("hex_run", "long_token"),  # made-up commit hashes', '',
     "pex4: exempt: a reviewed entry is dropped"),
]
