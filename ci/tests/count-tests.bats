#!/usr/bin/env bats
# The real runners: an empty run of each must fail, and their reports must be readable (#27, #71).

setup() {
  cd "$BATS_TEST_DIRNAME/../.." || return
  export PYTHONDONTWRITEBYTECODE=1
  mkdir "$BATS_TEST_TMPDIR/empty"
}

@test 'unittest discovery over an empty directory fails' {
  run python3 -m ci.count_tests renovate discover -s "$BATS_TEST_TMPDIR/empty" -v
  # The CI log then shows the guard on the Python version that CI uses.
  echo "# $(python3 --version): exit $status, ${lines[-1]}" >&3
  [ "$status" -eq 1 ]
  [[ "$output" == *'renovate: no tests ran'* ]]
}

@test 'Bats over an empty directory fails and a real Bats report is counted' {
  bats --tap "$BATS_TEST_TMPDIR/empty" > "$BATS_TEST_TMPDIR/empty.tap" || true
  run python3 -m ci.count_tests bats-ci "$BATS_TEST_TMPDIR/empty.tap"
  [ "$status" -eq 1 ]
  [[ "$output" == *'bats-ci: no tests ran'* ]]

  printf '@test "%s" { %s; }\n' runs true 'has no tool' 'skip "no tool"' 'skips bare' skip > "$BATS_TEST_TMPDIR/some.bats"
  bats --tap "$BATS_TEST_TMPDIR/some.bats" > "$BATS_TEST_TMPDIR/some.tap"
  run python3 -m ci.count_tests bats-ci "$BATS_TEST_TMPDIR/some.tap"
  [ "$status" -eq 1 ]
  [[ "$output" == *'bats-ci: 1 ran, 2 skipped'* ]]
}

@test 'a failed test of a real Bats run fails, whatever its name holds' {
  cd "$BATS_TEST_TMPDIR" || return
  for directive in skip todo; do
    printf '@test "%s" { %s; }\n' runs true "fails # $directive" false > some.bats
    bats --tap some.bats > some.tap || true
    grep -q "^not ok 2 fails # $directive$" some.tap

    PYTHONPATH="$OLDPWD" run python3 -m ci.count_tests bats-ci some.tap
    [ "$status" -eq 1 ]
    [[ "$output" == *'bats-ci: 1 tests passed, but the plan is 2'* ]]

    echo '{"version": 1, "suites": [{"name": "tap", "format": "tap", "reports": ["some.tap"], "min_tests": 1}]}' > suites.json
    run python3 -I "$OLDPWD/ci/count_tests.py" --config suites.json
    [ "$status" -eq 1 ]
    [[ "$output" == *'tap: 1 passed / 2 total / 0 skipped / 1 failed (floor 1)'* ]]
  done
}

@test 'a real pytest report is counted' {
  cat > "$BATS_TEST_TMPDIR/test_some.py" <<'PY'
import unittest


class Tests(unittest.TestCase):
    def test_runs(self):
        pass

    @unittest.skip('needs root')
    def test_skipped(self):
        pass
PY
  python3 -m pytest -q -p no:cacheprovider --junitxml="$BATS_TEST_TMPDIR/some.xml" "$BATS_TEST_TMPDIR/test_some.py"
  run python3 -m ci.count_tests kit "$BATS_TEST_TMPDIR/some.xml"
  [ "$status" -eq 1 ]
  [[ "$output" == *'kit: 1 ran, 1 skipped'* ]]
  [[ "$output" == *'must-run test is missing: hosting.paperclip-hermes.kit.tests.test_backup_restore.RootPathTests'* ]]
}

@test 'another repository checks its own real reports' {
  guard="$PWD/ci/count_tests.py"
  cd "$BATS_TEST_TMPDIR" || return
  printf '@test "%s" { %s; }\n' one true two true three 'skip "no tool"' > some.bats
  bats --tap some.bats > some.tap
  bats --formatter junit some.bats > bats.xml
  printf 'def test_one():\n    pass\n' > test_some.py
  python3 -m pytest -q -p no:cacheprovider --junitxml=pytest.xml test_some.py
  cat > suites.json <<'JSON'
{"version": 1, "suites": [
  {"name": "tap", "format": "tap", "reports": ["some.tap"], "min_tests": 2, "must_run": ["one"]},
  {"name": "bats", "format": "junit", "reports": ["bats.xml"], "min_tests": 2, "must_run": ["some.bats.two"]},
  {"name": "pytest", "format": "junit", "reports": ["pytest.xml"], "min_tests": 1, "must_run": ["test_some.test_one"]}
]}
JSON
  run python3 -I "$guard" --config suites.json --json-out counts.json
  [ "$status" -eq 0 ]
  [[ "$output" == *'tap: 2 passed / 3 total / 1 skipped / 0 failed (floor 2)'* ]]
  [[ "$output" == *'bats: 2 passed / 3 total / 1 skipped / 0 failed (floor 2)'* ]]
  [ "$(jq -r '.schema + " " + .verdict' counts.json)" = 'sf-test-count/1 pass' ]

  # The tap13 formatter of Bats writes a skipped test as "not ok", so it cannot be told from a failed one.
  bats --formatter tap13 some.bats > some.tap
  run python3 -I "$guard" --config suites.json --suite tap
  [ "$status" -eq 1 ]
  [[ "$output" == *'tap: 1 tests failed'* ]]

  bats --formatter junit empty > bats.xml || true
  python3 -m pytest -q -p no:cacheprovider --junitxml=pytest.xml empty || true
  run python3 -I "$guard" --config suites.json
  [ "$status" -eq 1 ]
  [[ "$output" == *'pytest: no tests ran'* ]]
  [[ "$output" == *'bats: no tests ran'* ]]
}
