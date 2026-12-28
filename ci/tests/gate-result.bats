#!/usr/bin/env bats

setup() {
  cd "$BATS_TEST_DIRNAME/../.." || return
  tool=hosting/paperclip-hermes/tools/gate-result.py
  fixtures=hosting/paperclip-hermes/tools/tests/fixtures/gate-result
  sha=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
}

@test 'gate-result accepts evidence only for the expected head' {
  run python3 "$tool" check --expect-repo example/project --expect-sha "$sha" "$fixtures/pass.json"
  [ "$status" -eq 0 ]
  run python3 "$tool" check --expect-repo example/project --expect-sha wrong "$fixtures/pass.json"
  [ "$status" -eq 1 ]
  [[ "$output" == *'head_sha mismatch'* ]]
}

@test 'gate-result refuses a passing verdict planted over a failed suite' {
  run python3 "$tool" check --expect-repo example/project --expect-sha "$sha" "$fixtures/tamper.json"
  [ "$status" -eq 1 ]
  [[ "$output" == *'computed verdict'* ]]
}
