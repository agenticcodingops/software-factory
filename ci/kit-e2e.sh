#!/usr/bin/env bash
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
if [[ $# != 0 && $* != --soak ]]; then
  echo 'Usage: bash ci/kit-e2e.sh [--soak]' >&2
  exit 2
fi
cycles=${SF_SOAK_CYCLES:-30}
# With fewer than 11 cycles, ci/kit_e2e_report.py cannot measure growth.
if [[ ! $cycles =~ ^[1-9][0-9]{1,2}$ || $cycles == 10 ]]; then
  echo 'SF_SOAK_CYCLES must be a number from 11 to 999.' >&2
  exit 2
fi
[[ $(id -u) == 0 ]] || { echo 'kit-e2e requires root for volume and private-path checks.' >&2; exit 1; }
docker info >/dev/null
docker compose version
# Fail before pulling the entire application stack when nested-container
# kernels forbid mount/network namespaces. This is also the pinned DB image.
docker run --rm --network none --entrypoint /bin/true \
  postgres:17@sha256:87c8b42f423b45d5247e6aa8fdb2e7762fec164c68a50fe3eb07e7bfcaf4dbcf
reports=$(mktemp -d)
trap 'rm -rf -- "$reports"' EXIT
suite=hosting/paperclip-hermes/kit/e2e
if [[ ${1:-} == --soak ]]; then
  status=0
  SF_SOAK_CYCLES=$cycles SF_SOAK_SAMPLES="$reports/soak.json" \
    python3 -m pytest -q -s -p no:cacheprovider "$suite/soak_backup_cycles.py" || status=$?
  # Also after a failed cycle: the numbers of the cycles before it show how it got there.
  python3 -m ci.kit_e2e_report soak "$reports/soak.json" "$cycles" || status=1
  exit "$status"
fi
SF_KIT_E2E_TIMES="$reports/times.json" python3 -m pytest -q -x -p no:cacheprovider "$suite"
python3 -m ci.kit_e2e_report times "$reports/times.json"
