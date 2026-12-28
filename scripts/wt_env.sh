#!/usr/bin/env bash
# Light Python env for a git worktree that changes Python code only: reuses the main checkout's installed packages and
# compiled epigram._core instead of rebuilding llama.cpp. Usage, from the worktree root:
#   scripts/wt_env.sh /path/to/main/checkout
# then run `.venv-wt/bin/python -m pytest ...` and `.venv-wt/bin/epigram ...`.
# If the worktree changes anything under core/, do a real build instead (`make venv build`, ccache makes it faster).
set -euo pipefail
main="${1:?path to the main checkout}"
wt="$(pwd)"
site_main="$(echo "$main"/.venv/lib/python3.*/site-packages)"
py="$main/.venv/bin/python"
pyver="$("$py" -c 'import sys; print(f"python{sys.version_info[0]}.{sys.version_info[1]}")')"

"$py" -m venv --without-pip "$wt/.venv-wt"
site_wt="$wt/.venv-wt/lib/$pyver/site-packages"
# Worktree sources first; main's site-packages as a plain path (its editable-install .pth files are not processed).
printf '%s\n%s\n' "$wt/python" "$site_main" > "$site_wt/epigram_worktree.pth"
ln -sf "$site_main"/epigram/_core.*.so "$wt/python/epigram/"
cat > "$wt/.venv-wt/bin/epigram" <<EOF
#!$wt/.venv-wt/bin/python
import sys
from epigram.cli.main import main
if __name__ == "__main__":
    sys.exit(main())
EOF
chmod +x "$wt/.venv-wt/bin/epigram"
[ -e "$main/.venv/bin/pytest" ] && printf '#!/bin/sh\nexec "%s" -m pytest "$@"\n' "$wt/.venv-wt/bin/python" > "$wt/.venv-wt/bin/pytest"
chmod +x "$wt/.venv-wt/bin/pytest" 2>/dev/null || true
# ruff is a native binary: link it. A "python -m ruff" wrapper finds itself and loops forever.
[ -e "$main/.venv/bin/ruff" ] && ln -sf "$main/.venv/bin/ruff" "$wt/.venv-wt/bin/ruff"
"$wt/.venv-wt/bin/python" -c "import epigram, epigram._core; print('epigram from', epigram.__file__)"
