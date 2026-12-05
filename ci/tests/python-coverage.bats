#!/usr/bin/env bats

@test 'Python coverage combines both trees and includes subprocess branches and untouched scripts' {
  cp "$BATS_TEST_DIRNAME/../../.coveragerc" "$BATS_TEST_TMPDIR/.coveragerc"
  cd "$BATS_TEST_TMPDIR" || return
  export COVERAGE_FILE="$BATS_TEST_TMPDIR/.coverage"
  kit=hosting/paperclip-hermes/kit
  tools=hosting/paperclip-hermes/tools
  mkdir -p "$kit/tests" "$tools"
  printf 'print("kit")\n' > "$kit/kit-script.py"
  printf 'print("unmeasured")\n' > "$kit/unused.py"
  cat > "$tools/tool-script.py" <<'PY'
import sys

if len(sys.argv) > 1:
    print("with an argument")
else:
    print("without an argument")
PY
  cat > "$kit/tests/driver.py" <<'PY'
import subprocess
import sys

subprocess.run([sys.executable, "hosting/paperclip-hermes/tools/tool-script.py"], check=True)
PY

  python3 -m coverage run --branch "$kit/kit-script.py"
  python3 -m coverage run --branch "$kit/tests/driver.py"
  python3 -m coverage combine
  python3 -m coverage json -o coverage.json
  jq -e --arg kit "$kit" --arg tools "$tools" '
    .meta.branch_coverage and
    (.files[($kit + "/kit-script.py")].summary.covered_lines == 1) and
    (.files[($kit + "/unused.py")].summary.covered_lines == 0) and
    (.files[($tools + "/tool-script.py")].summary | .num_branches == 2 and .covered_branches == 1) and
    (.files | has($kit + "/tests/driver.py") | not)
  ' coverage.json
}
