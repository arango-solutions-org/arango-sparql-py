#!/usr/bin/env bash
# Known-vulnerability scan of what this project ships (PRD §8.6 T17, §13.1).
#
#   scripts/audit_dependencies.sh            # all three checks
#   scripts/audit_dependencies.sh shipped    # one of: shipped, lock, ui
#
# shipped  The Python packages the Docker image would install today: pip
#          resolves ".[$EXTRAS]" exactly as the Dockerfile does (no lock), and
#          pip-audit checks every resolved version. This is what reaches
#          production, so a cap in pyproject.toml that holds a vulnerable
#          version back fails here.
# lock     The same extras as pinned in uv.lock (the environment `uv sync`
#          gives a developer). A stale lock fails here; fix it with
#          `uv lock --upgrade-package <name>`.
# ui       The workbench's production npm dependencies (`npm audit
#          --omit=dev`). Build and test tools are not shipped to a browser.
#
# Needs pip-audit and uv on PATH (CI pins both), and npm for `ui`. pip-audit
# asks PyPI's advisory database (and npm audit the npm registry) about package
# names and versions only.
set -euo pipefail

cd "$(dirname "$0")/.."

# The extras the Dockerfile installs. tests/test_dependency_audit.py fails if
# the two drift apart.
EXTRAS="service,nl,cli"

# No advisory is ignored. To accept one after review, add
# `--ignore-vuln <ID>` to both pip-audit calls with a comment giving the reason
# and the condition for removing it.

scratch="$(mktemp -d)"
trap 'rm -rf "$scratch"' EXIT

audit_shipped() {
  echo "== shipped: pip's resolution of .[$EXTRAS] (what the Docker image installs)"
  python -m pip install --quiet --dry-run --ignore-installed --report "$scratch/report.json" ".[$EXTRAS]"
  python - "$scratch/report.json" "$scratch/shipped.txt" <<'PY'
import json
import sys

report, out = sys.argv[1], sys.argv[2]
installs = json.load(open(report))["install"]
pins = sorted(
    f"{item['metadata']['name']}=={item['metadata']['version']}"
    for item in installs
    if item["metadata"]["name"].lower().replace("_", "-") != "arango-sparql-py"
)
if not pins:
    sys.exit("pip resolved no packages; the audit would prove nothing")
open(out, "w").write("\n".join(pins) + "\n")
print(f"{len(pins)} packages resolved")
PY
  pip-audit --requirement "$scratch/shipped.txt" --no-deps --disable-pip --progress-spinner off
}

audit_lock() {
  echo "== lock: uv.lock with extras $EXTRAS"
  local extras=()
  IFS=',' read -ra names <<< "$EXTRAS"
  for name in "${names[@]}"; do extras+=(--extra "$name"); done
  uv export --frozen --format requirements-txt --no-dev --no-emit-project "${extras[@]}" \
    --output-file "$scratch/lock.txt" --quiet
  pip-audit --requirement "$scratch/lock.txt" --disable-pip --progress-spinner off
}

audit_ui() {
  echo "== ui: production npm dependencies"
  (cd ui && npm audit --omit=dev)
}

checks=("$@")
[ ${#checks[@]} -eq 0 ] && checks=(shipped lock ui)

failed=()
for check in "${checks[@]}"; do
  case "$check" in
    shipped) audit_shipped || failed+=(shipped) ;;
    lock) audit_lock || failed+=(lock) ;;
    ui) audit_ui || failed+=(ui) ;;
    *) echo "unknown check: $check (expected shipped, lock or ui)" >&2; exit 2 ;;
  esac
done

if [ ${#failed[@]} -gt 0 ]; then
  echo "dependency audit failed: ${failed[*]}" >&2
  exit 1
fi
echo "dependency audit passed: ${checks[*]}"
