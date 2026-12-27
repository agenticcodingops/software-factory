#!/usr/bin/env bats

setup() {
  checker="$BATS_TEST_DIRNAME/../check-tree.py"
  cd "$BATS_TEST_TMPDIR" || return
  git init -q
}

@test 'tree guard rejects ripgrep commands in tracked scripts and tests' {
  for command in 'r''g pattern file' 'grep x file | r''g y' 'env r''g x' '"r''g" x' '/usr/bin/r''g x'; do
    printf '#!/bin/sh\n%s\n' "$command" > script
    git add script
    run python3 "$checker"
    [ "$status" -eq 1 ]
    [[ "$output" == *'script:2: ripgrep invocation forbidden'* ]]
  done
  printf 'import subprocess\nsubprocess.run(["%s%s", "pattern"])\n' r g > test_search.py
  git add test_search.py
  run python3 "$checker"
  [ "$status" -eq 1 ]
  [[ "$output" == *'test_search.py:2: ripgrep invocation forbidden'* ]]
}

@test 'tree guard permits grep commands and resource group variables' {
  printf '#!/bin/sh\ngrep -E pattern file\ngrep -F pattern file\n' > test.bats
  printf '%s%s = "resource-group"\nprint(%s%s)\n' r g r g > script.py
  git add test.bats script.py
  run python3 "$checker"
  [ "$status" -eq 0 ]
}

@test 'tree guard rejects a relative link to a missing file or heading' {
  mkdir docs
  cat > docs/page.md <<'EOF'
# Two words: `a_b`

## Same

## Same

```sh
# Only code
```still code
[x](no.md)
```
EOF
  cat > README.md <<'EOF'
[a](docs/page.md#two-words-a_b) [b](docs/page.md#same-1) [c](docs) `[d](no.md)` [g](docs/a%23b.md?plain=1)
[e]: docs/page.md
[f](https://example.com/no.md)
EOF
  echo '# A' > 'docs/a#b.md'
  git add .
  run python3 "$checker"
  [ "$status" -eq 0 ]
  for link in docs/no.md docs/page.md#only-code docs/page.md#same-2 '#nowhere'; do
    printf '# Title\n\n[x](%s)\n' "$link" > README.md
    run python3 "$checker"
    [ "$status" -eq 1 ]
    [[ "$output" == *"README.md:3: link to a file or heading that does not exist: $link"* ]]
  done
  printf '[x]: docs/no.md\n' > README.md
  run python3 "$checker"
  [ "$status" -eq 1 ]
}
