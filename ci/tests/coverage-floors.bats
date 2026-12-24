#!/usr/bin/env bats
# A guard script that loses coverage must fail the run (#50).
# The jq programs and the lines of ci/check.sh below are literal text.
# shellcheck disable=SC2016

setup() {
  cd "$BATS_TEST_DIRNAME/../.." || return
  export PYTHONDONTWRITEBYTECODE=1
  tools=hosting/paperclip-hermes/tools
  coverage="$BATS_TEST_TMPDIR/coverage.json"
  # Fixture coverage data in which every listed file is exactly at its floors.
  jq '{meta: {branch_coverage: true}, files: map_values({summary: {
    percent_statements_covered: .lines, percent_branches_covered: .branches}})}' ci/coverage-floors.json > "$coverage"
}

change() {
  jq --arg file "$tools/$1" "$2" "$coverage" > "$coverage.new"
  mv "$coverage.new" "$coverage"
}

@test 'coverage at the floor passes and every number is printed' {
  run python3 -m ci.coverage_floors "$coverage"
  [ "$status" -eq 0 ]
  [ "${#lines[@]}" -eq "$(jq 'length * 2' ci/coverage-floors.json)" ]
}

@test 'a drop below the line or the branch floor fails with the file and both numbers' {
  floor=$(jq -r --arg file "$tools/policy-lint.py" '.[$file].lines' ci/coverage-floors.json)
  change policy-lint.py '.files[$file].summary.percent_statements_covered -= 0.004'
  run python3 -m ci.coverage_floors "$coverage"
  [ "$status" -eq 1 ]
  below=$(jq -n "$floor - 0.004")
  [[ "$output" == *"coverage floors: $tools/policy-lint.py: $below% lines is below the floor of $floor%"* ]]
  [[ "$output" != *"branches is below"* ]]

  change deny-list.py '.files[$file].summary.percent_branches_covered = 12.3456'
  run python3 -m ci.coverage_floors "$coverage"
  [ "$status" -eq 1 ]
  floor=$(jq -r --arg file "$tools/deny-list.py" '.[$file].branches' ci/coverage-floors.json)
  [[ "$output" == *"coverage floors: $tools/deny-list.py: 12.346% branches is below the floor of $floor%"* ]]
}

@test 'a missing file, a missing number or no branch coverage fails' {
  cp "$coverage" "$coverage.good"
  for case in 'del(.files[$file])' 'del(.files[$file].summary.percent_branches_covered)' \
    '.files[$file].summary.percent_branches_covered = null' '.files[$file].summary.percent_branches_covered = true' \
    '.meta.branch_coverage = false' 'del(.meta)' 'del(.files)'; do
    cp "$coverage.good" "$coverage"
    change plan-guard.py "$case"
    run python3 -m ci.coverage_floors "$coverage"
    echo "$case: $output"
    [ "$status" -eq 1 ]
    [[ "$output" == *'coverage floors: '* ]]
  done
  for text in '' '{' '[]'; do
    printf '%s' "$text" > "$coverage"
    run python3 -m ci.coverage_floors "$coverage"
    [ "$status" -eq 1 ]
    [[ "$output" == *'coverage floors: cannot compare: '* ]]
  done
}

@test 'an empty or malformed floors file fails' {
  floors="$BATS_TEST_TMPDIR/floors.json"
  for text in '' '{}' '[]' '{"a.py": 90}' '{"a.py": {"lines": 90}}' '{"a.py": {"lines": 90, "branches": "80"}}' \
    '{"a.py": {"lines": 90, "branches": 101}}' '{"a.py": {"lines": 90, "branches": NaN}}' \
    '{"a.py": {"lines": 90, "branches": 80, "branch": 80}}'; do
    printf '%s' "$text" > "$floors"
    run python3 -m ci.coverage_floors "$coverage" "$floors"
    echo "$text: $output"
    [ "$status" -eq 1 ]
    [[ "$output" == *'coverage floors: cannot compare: '* ]]
  done
  run python3 -m ci.coverage_floors "$coverage" "$BATS_TEST_TMPDIR/absent.json"
  [ "$status" -eq 1 ]
}

@test 'a real coverage report is compared' {
  cd "$BATS_TEST_TMPDIR" || return
  printf 'import sys\nif len(sys.argv) > 1:\n    print("with an argument")\nprint("end")\n' > some.py
  python3 -m coverage run --branch --data-file=data some.py
  python3 -m coverage json --data-file=data --quiet -o real.json
  export PYTHONPATH="$BATS_TEST_DIRNAME/../.."
  echo '{"some.py": {"lines": 75, "branches": 50}}' > floors.json
  run python3 -m ci.coverage_floors real.json floors.json
  [ "$status" -eq 0 ]
  echo '{"some.py": {"lines": 75, "branches": 51}}' > floors.json
  run python3 -m ci.coverage_floors real.json floors.json
  [ "$status" -eq 1 ]
  [[ "$output" == *'some.py: 50.000% branches is below the floor of 51%'* ]]
}

@test 'every guard has a floor and CI checks the floors after the coverage reports' {
  run jq -r 'keys[]' ci/coverage-floors.json
  [ "$output" = "$(printf 'hosting/paperclip-hermes/%s\n' kit/backup-restore.py \
    tools/check-mock-plans.py tools/deny-list.py tools/plan-guard.py tools/policy-lint.py)" ]
  [[ "$(< ci/check.sh)" == *'coverage json --data-file="$coverage_file" --quiet -o "$coverage_data/coverage.json"'*'python3 -m coverage html '*$'\n''python3 -m ci.coverage_floors "$coverage_data/coverage.json"'$'\n'* ]]
}
