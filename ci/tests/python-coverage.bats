#!/usr/bin/env bats
# These assertions match literal shell and GitHub Actions expressions.
# shellcheck disable=SC2016

setup() {
  coverage_data="$BATS_TEST_TMPDIR"
  coverage_file="$coverage_data/.coverage"
  export PYTHONDONTWRITEBYTECODE=1
}

@test 'Python coverage combines both trees and includes subprocess branches and untouched scripts' {
  cp "$BATS_TEST_DIRNAME/../../.coveragerc" "$BATS_TEST_TMPDIR/.coveragerc"
  cd "$BATS_TEST_TMPDIR" || return
  export COVERAGE_FILE="$coverage_file"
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

  python3 -m coverage run "$kit/kit-script.py"
  python3 -m coverage run "$kit/tests/driver.py"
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

@test 'CI runs both Python suites under coverage before combining their data' {
  script=$(sed '/^[[:space:]]*#/d; :join; /\\$/ { N; s/\\\n/ /; b join; }' "$BATS_TEST_DIRNAME/../check.sh")
  [[ "$script" == *'python3 -m coverage run --branch --data-file="$coverage_file" '*' -m ci.count_tests tools discover -s hosting/paperclip-hermes/tools/tests -v'* ]]
  [[ "$script" == *'kit_tests=("$kit_python" -m coverage run --branch --data-file="$coverage_file"'*'-m pytest -q -p no:cacheprovider --junitxml="$reports/kit.xml" hosting/paperclip-hermes/kit/tests)'* ]]
  [[ "$script" == *'"${kit_tests[@]}"'*'python3 -m coverage combine --data-file="$coverage_file"'* ]]
}

@test 'CI HTML defaults to temporary coverage storage and honors the upload directory' {
  report=$(grep '^python3 -m coverage html ' "$BATS_TEST_DIRNAME/../check.sh")
  python3() { printf '%s\n' "$@" > "$BATS_TEST_TMPDIR/html-args"; }

  unset COVERAGE_HTML_DIR
  eval "$report"
  grep -Fx -- "--directory=$coverage_data/html" "$BATS_TEST_TMPDIR/html-args"
  COVERAGE_HTML_DIR="$BATS_TEST_TMPDIR/upload"
  eval "$report"
  grep -Fx -- "--directory=$COVERAGE_HTML_DIR" "$BATS_TEST_TMPDIR/html-args"
}

@test 'CI sudo keeps the selected Python and passes only the narrow PATH' {
  mkdir "$BATS_TEST_TMPDIR/bin"
  printf '#!/bin/sh\nexit 0\n' > "$BATS_TEST_TMPDIR/bin/python3"
  chmod +x "$BATS_TEST_TMPDIR/bin/python3"
  export PATH="$BATS_TEST_TMPDIR/bin:$PATH"
  id() { echo 1000; }
  sudo() { printf '%s\n' "$@" >> "$BATS_TEST_TMPDIR/sudo-args"; }

  eval "$(sed -n '/^kit_python=/,/^fi$/p' "$BATS_TEST_DIRNAME/../check.sh")"
  grep -Fx -- "PATH=$BATS_TEST_TMPDIR/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin" "$BATS_TEST_TMPDIR/sudo-args"
  grep -Fx -- "$BATS_TEST_TMPDIR/bin/python3" "$BATS_TEST_TMPDIR/sudo-args"
}

@test 'CI uploads available coverage after failures with bounded retention' {
  upload=$(sed -n '/      - name: Upload Python coverage report/,$p' "$BATS_TEST_DIRNAME/../../.github/workflows/ci.yml")
  [[ "$upload" == *'if: ${{ !cancelled() }}'* ]]
  [[ "$upload" == *'path: ${{ runner.temp }}/coverage-html/'* ]]
  [[ "$upload" == *'if-no-files-found: warn'* ]]
  [[ "$upload" == *'retention-days: 14'* ]]
  grep -F 'COVERAGE_HTML_DIR: ${{ runner.temp }}/coverage-html' "$BATS_TEST_DIRNAME/../../.github/workflows/ci.yml"
}
