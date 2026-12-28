#!/usr/bin/env bash
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
export PYTHONDONTWRITEBYTECODE=1

if [[ ${1:-} == --vulnerability-scope && $# == 1 ]]; then
  exec python3 -m ci.vulnerability_scope
fi
if [[ ${1:-} == --kit-e2e-scope && $# == 1 ]]; then
  exec python3 -m ci.kit_e2e_scope
fi
if [[ ${1:-} == --vulnerabilities && $# == 1 ]]; then
  python3 -m ci.count_tests ci-tests discover -s ci/tests -v
  exec python3 -m ci.scan_vulnerabilities
fi
if [[ ${1:-} == --gate-result && $# == 1 ]]; then
  input=$(mktemp)
  trap 'rm -f -- "$input"' EXIT
  python3 -m ci.gate_evidence "$input"
  python3 hosting/paperclip-hermes/tools/gate-result.py write --input "$input" "$RUNNER_TEMP/gate-result.json"
  exit
fi
if [[ ${1:-} == --mutation && $# == 1 ]]; then
  exec python3 ci/check-mutation.py
fi

reports=$(mktemp -d)
trap 'rm -rf -- "$reports"' EXIT
# The tools tests and the Bats suites run one job for each CPU. SF_CHECK_JOBS=1 runs one test after another.
jobs=${SF_CHECK_JOBS:-$(nproc || getconf _NPROCESSORS_ONLN || echo 1)}
[[ $jobs =~ ^[1-9][0-9]*$ ]] || { echo "SF_CHECK_JOBS must be a positive number, not '$jobs'" >&2; exit 2; }
bats_jobs=()
if (( jobs > 1 )); then
  if command -v flock >/dev/null; then
    # Bats needs GNU parallel only to run several files at once. Within a file, it needs flock.
    bats_jobs=(--jobs "$jobs" --no-parallelize-across-files)
  else
    echo 'The Bats suites run one test after another, because flock (util-linux) is not installed.' >&2
  fi
fi
# ci/count_tests.py fails a suite that ran too few tests. Its rules are in ci/test-counts.json.
bats_suite() {
  local count_dir=${SF_COUNT_DIR:-}
  local -x SF_COUNT_DIR=
  bats --tap "${bats_jobs[@]}" "$2" | tee "$reports/$1.tap"
  SF_COUNT_DIR=$count_dir python3 -m ci.count_tests "$1" "$reports/$1.tap"
}

# CI runs the repository checks and the bootstrap Bats suite as two parallel jobs (#101).
# With no argument, both run here, one after the other.
mode=all
if [[ ${1:-} == --repository && $# == 1 ]]; then
  mode=repository
elif [[ ${1:-} == --bootstrap-tests && $# == 1 ]]; then
  bats_suite bats-bootstrap hosting/paperclip-hermes/bootstrap/tests
  exit
elif (( $# != 0 )); then
  echo 'Usage: bash ci/check.sh [--repository|--bootstrap-tests|--vulnerabilities|--vulnerability-scope|--kit-e2e-scope|--mutation|--gate-result]' >&2
  exit 2
fi

python3 ci/check-tree.py
python3 hosting/paperclip-hermes/tools/check-workflows.py
python3 hosting/paperclip-hermes/tools/deny-list.py
python3 -m ci.count_tests ci-tests discover -s ci/tests -v
python3 -m ci.count_tests risk-map discover -s risk-map/tests -v
python3 risk-map/risk_map.py --check-map --require-full-cover
python3 -m ci.count_tests sf-required discover -s gates/required/tests -v

coverage_data="$reports/coverage"
mkdir "$coverage_data"
coverage_file="$coverage_data/.coverage"
python3 -m coverage run --branch --data-file="$coverage_file" \
  -m ci.count_tests tools discover -s hosting/paperclip-hermes/tools/tests -v --jobs "$jobs"

# The kit tests exercise root-only ownership and symlink protections.
kit_python=$(command -v python3)
kit_path="${kit_python%/*}:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
kit_tests=("$kit_python" -m coverage run --branch --data-file="$coverage_file"
  -m pytest -q -p no:cacheprovider --junitxml="$reports/kit.xml" hosting/paperclip-hermes/kit/tests)
if [[ $(id -u) == 0 ]]; then
  SF_COUNT_DIR='' "${kit_tests[@]}"
else
  # Shell wrappers in the tests must find the Python with coverage installed.
  sudo -- env "PATH=$kit_path" "PYTHONDONTWRITEBYTECODE=$PYTHONDONTWRITEBYTECODE" \
    "SF_HYPOTHESIS_EXAMPLES=${SF_HYPOTHESIS_EXAMPLES:-}" "${kit_tests[@]}"
  # Coverage data files are private to the UID that wrote them.
  sudo chown -- "$(id -u):$(id -g)" "$coverage_file".* "$reports/kit.xml"
fi
python3 -m ci.count_tests kit "$reports/kit.xml"
# The release runs the same tests from the unpacked archive. Find a test that fails only there before a release does.
python3 ci/release_assets.py rehearse --tag v0.0.0 --sha "$(git rev-parse HEAD)"
python3 -m coverage combine --data-file="$coverage_file"
python3 -m coverage json --data-file="$coverage_file" --quiet -o "$coverage_data/coverage.json"
jq -r '
  def row($file):
    [(.percent_statements_covered_display + "%"),
     (if .num_branches == 0 then "N/A" else .percent_branches_covered_display + "%" end),
     $file];
  ["Lines", "Branches", "File"],
  (.files | to_entries[] | .key as $file | .value.summary | row($file)),
  (.totals | row("TOTAL")) | @tsv' "$coverage_data/coverage.json"
python3 -m coverage html --data-file="$coverage_file" --directory="${COVERAGE_HTML_DIR:-$coverage_data/html}"
# After the reports, so that they still show the lines that a failure is about.
python3 -m ci.coverage_floors "$coverage_data/coverage.json"

actionlint -color
zizmor --offline --strict-collection .
gitleaks dir . --redact --no-banner
npm run lint:markdown

mapfile -d '' scripts < <(git ls-files -z --cached --others --exclude-standard -- '*.sh' '*.bats' 'hosting/paperclip-hermes/kit/sfctl' | sort -zu)
shellcheck "${scripts[@]}"
shellcheck hosting/paperclip-hermes/bootstrap/sf
bats_suite bats-ci ci/tests
if [[ $mode == all ]]; then
  bats_suite bats-bootstrap hosting/paperclip-hermes/bootstrap/tests
fi
bash ci/check-terraform.sh

mapfile -d '' configs < <(git ls-files -z --cached --others --exclude-standard -- 'renovate.json' 'renovate.json5' '.renovaterc*' 'renovate/*.json' 'renovate/*.json5' | sort -zu)
(( ${#configs[@]} )) || { echo 'No Renovate presets found' >&2; exit 1; }
npm run validate:renovate -- "${configs[@]}"
npm run test:renovate
echo 'All repository checks passed.'
