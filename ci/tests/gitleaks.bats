#!/usr/bin/env bats
# The script of .github/workflows/gitleaks.yml that scans the commits of a pull request, on a temporary repository.
# Not in Python: ci/check.sh --vulnerabilities also runs those tests, in a job without gitleaks.

setup() {
  workflow="$BATS_TEST_DIRNAME/../../.github/workflows/gitleaks.yml"
  python3 -c 'import sys, yaml; print(next(step["run"] for step in yaml.safe_load(open(sys.argv[1], encoding="utf-8"))["jobs"]["gitleaks"]["steps"]
                                      if step["name"] == "Scan the PR commit range"))' "$workflow" > "$BATS_TEST_TMPDIR/scan.sh"
  mkdir "$BATS_TEST_TMPDIR/repo"
  cd "$BATS_TEST_TMPDIR/repo" || return
  git init -q
  git config user.name t
  git config user.email t
  echo 'A project.' > README.md
  commit
  base=$(git rev-parse HEAD)
  # Made here, so that no scanner finds a token in this file.
  secret="ghp_$(printf '%s' {h..z} {A..Q})"
}

commit() {
  git add -A
  git commit -qm change
}

scan() {
  run env RUNNER_TEMP="$BATS_TEST_TMPDIR" BASE_SHA="$base" HEAD_SHA="$(git rev-parse HEAD)" GH_TOKEN=unused bash "$BATS_TEST_TMPDIR/scan.sh"
  [[ $output != *"$secret"* ]]
}

finds_the_secret() {
  scan
  [ "$status" -eq 1 ]
  [[ $output == *'leaks found: 1'* ]]
}

@test "the scan passes a clean change" {
  echo 'print("hello")' > app.py
  commit
  scan
  [ "$status" -eq 0 ]
}

@test "the scan finds a secret that a later commit removes" {
  echo "token = '$secret'" > app.py
  commit
  echo "token = ''" > app.py
  commit
  finds_the_secret
}

@test "a pull request cannot allow its own secret with a configuration" {
  echo "token = '$secret'" > app.py
  printf '%s\n' '[extend]' 'useDefault = true' '[allowlist]' "paths = ['''.*''']" | tee .gitleaks.toml > gitleaks.toml
  commit
  finds_the_secret
}

@test "a pull request cannot allow its own secret with a comment or an attribute" {
  echo "token = '$secret'  # gitleaks:allow" > app.py
  echo 'app.py binary' > .gitattributes
  commit
  finds_the_secret
}
