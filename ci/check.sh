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
  python3 -m unittest discover -s ci/tests -v
  exec python3 -m ci.scan_vulnerabilities
fi
if [[ ${1:-} == --mutation && $# == 1 ]]; then
  exec python3 ci/check-mutation.py
fi
# CI runs the repository checks and the bootstrap Bats suite as two parallel jobs (#101).
# With no argument, both run here, one after the other.
mode=all
if [[ ${1:-} == --repository && $# == 1 ]]; then
  mode=repository
elif [[ ${1:-} == --bootstrap-tests && $# == 1 ]]; then
  exec bats hosting/paperclip-hermes/bootstrap/tests
elif (( $# != 0 )); then
  echo 'Usage: bash ci/check.sh [--repository|--bootstrap-tests|--vulnerabilities|--vulnerability-scope|--kit-e2e-scope|--mutation]' >&2
  exit 2
fi

python3 ci/check-tree.py
python3 hosting/paperclip-hermes/tools/check-workflows.py
python3 hosting/paperclip-hermes/tools/deny-list.py
python3 -m unittest discover -s ci/tests -v

coverage_data=$(mktemp -d)
trap 'rm -rf -- "$coverage_data"' EXIT
coverage_file="$coverage_data/.coverage"
python3 -m coverage run --branch --data-file="$coverage_file" \
  -m unittest discover -s hosting/paperclip-hermes/tools/tests -v

# The kit tests exercise root-only ownership and symlink protections.
kit_python=$(command -v python3)
kit_path="${kit_python%/*}:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
kit_tests=("$kit_python" -m coverage run --branch --data-file="$coverage_file"
  -m pytest -q -p no:cacheprovider hosting/paperclip-hermes/kit/tests)
if [[ $(id -u) == 0 ]]; then
  "${kit_tests[@]}"
else
  # Shell wrappers in the tests must find the Python with coverage installed.
  sudo -- env "PATH=$kit_path" "PYTHONDONTWRITEBYTECODE=$PYTHONDONTWRITEBYTECODE" \
    "SF_HYPOTHESIS_EXAMPLES=${SF_HYPOTHESIS_EXAMPLES:-}" "${kit_tests[@]}"
  # Coverage data files are private to the UID that wrote them.
  sudo chown -- "$(id -u):$(id -g)" "$coverage_file".*
fi
python3 -m coverage combine --data-file="$coverage_file"
python3 -m coverage json --data-file="$coverage_file" --quiet -o - | jq -r '
  def row($file):
    [(.percent_statements_covered_display + "%"),
     (if .num_branches == 0 then "N/A" else .percent_branches_covered_display + "%" end),
     $file];
  ["Lines", "Branches", "File"],
  (.files | to_entries[] | .key as $file | .value.summary | row($file)),
  (.totals | row("TOTAL")) | @tsv'
python3 -m coverage html --data-file="$coverage_file" --directory="${COVERAGE_HTML_DIR:-$coverage_data/html}"

actionlint -color
zizmor --offline --strict-collection .
gitleaks dir . --redact --no-banner
npm run lint:markdown

mapfile -d '' scripts < <(git ls-files -z --cached --others --exclude-standard -- '*.sh' '*.bats' 'hosting/paperclip-hermes/kit/sfctl' | sort -zu)
shellcheck "${scripts[@]}"
shellcheck hosting/paperclip-hermes/bootstrap/sf
bats ci/tests
if [[ $mode == all ]]; then
  bats hosting/paperclip-hermes/bootstrap/tests
fi
bash ci/check-terraform.sh

mapfile -d '' configs < <(git ls-files -z --cached --others --exclude-standard -- 'renovate.json' 'renovate.json5' '.renovaterc*' 'renovate/*.json' 'renovate/*.json5' | sort -zu)
(( ${#configs[@]} )) || { echo 'No Renovate presets found' >&2; exit 1; }
npm run validate:renovate -- "${configs[@]}"
npm run test:renovate
echo 'All repository checks passed.'
