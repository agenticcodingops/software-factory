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
