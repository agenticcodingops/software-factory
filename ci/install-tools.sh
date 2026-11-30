#!/usr/bin/env bash
# Install Linux amd64 check binaries with hashes verified from upstream release checksums.
set -euo pipefail
destination=${1:?usage: ci/install-tools.sh DESTINATION [--only age|terraform|nmap]}
# Resolve before changing directories; reusable callers run from outside this checkout.
repository_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)
only=
if (( $# != 1 )); then
  [[ $# == 3 && $2 == --only ]] || { echo 'Invalid install arguments' >&2; exit 2; }
  case "$3" in
    age|terraform|nmap) only=$3 ;;
    *) echo 'Unknown install target' >&2; exit 2 ;;
  esac
fi
mkdir -p "$destination"
destination=$(cd "$destination" && pwd)
temporary=$(mktemp -d)
trap 'rm -rf "$temporary"' EXIT
cd "$temporary"
if [[ $only == age ]]; then
  # https://github.com/FiloSottile/age/releases/tag/v1.2.1
  curl --fail --silent --show-error --location --retry 3 \
    https://github.com/FiloSottile/age/releases/download/v1.2.1/age-v1.2.1-linux-amd64.tar.gz -o age.tar.gz
  echo '7df45a6cc87d4da11cc03a539a7470c15b1041ab2b396af088fe9990f7c79d50  age.tar.gz' | sha256sum -c -
  tar -xzf age.tar.gz age/age
  install -m 0755 age/age "$destination/age"
  exit 0
fi
if [[ $only == terraform ]]; then
  version=$(cat "$repository_root/.terraform-version")
  [[ $version =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo 'Invalid Terraform version' >&2; exit 1; }
  prefix="https://releases.hashicorp.com/terraform/$version/terraform_$version"
  zip="terraform_${version}_linux_amd64.zip"
  sums="terraform_${version}_SHA256SUMS"
  curl --fail --silent --show-error --location --retry 3 "${prefix}_linux_amd64.zip" -o "$zip"
  curl --fail --silent --show-error --location --retry 3 "${prefix}_SHA256SUMS" -o "$sums"
  curl --fail --silent --show-error --location --retry 3 "${prefix}_SHA256SUMS.sig" -o "$sums.sig"
  curl --fail --silent --show-error --location --retry 3 https://www.hashicorp.com/.well-known/pgp-key.txt -o signing-key.txt
  export GNUPGHOME="$temporary/gnupg"
  mkdir -m 0700 "$GNUPGHOME"
  # https://www.hashicorp.com/security ; primary-key expiry 2030-03-01.
  fingerprint=C874011F0AB405110D02105534365D9472D7468F
  gpg --batch --import signing-key.txt >/dev/null 2>&1
  gpg --batch --status-fd 1 --verify "$sums.sig" "$sums" >signature.status 2>/dev/null
  # KEYEXPIRED can describe an unused old subkey. Bind expiry/revocation to
  # the VALIDSIG signer using GnuPG's machine-readable key records instead.
  gpg --batch --with-colons --with-fingerprint --with-subkey-fingerprint --list-keys "$fingerprint" >signing-keys.status
  awk -F: '$1 == "pub" || $1 == "sub" {bad=($2 == "e" || $2 == "r" || ($7 != "" && $7 != 0 && $7 <= systime()))}
    $1 == "fpr" {print $10, bad}' signing-keys.status >key-validity.status
  awk -v pin="$fingerprint" '
    FNR == NR {keys[$1]=1; bad[$1]=$2; next}
    $1 == "[GNUPG:]" && $2 ~ /^(EXPKEYSIG|REVKEYSIG|BADSIG|ERRSIG|SIGEXPIRED)$/ {refuse=1}
    $1 == "[GNUPG:]" && $2 == "VALIDSIG" {
      count++
      if (NF != 12 || $NF != pin || !keys[$3] || bad[$3]) refuse=1
    }
    END {exit (refuse || count != 1)}' key-validity.status signature.status
  awk -v zip="$zip" '$2 == zip && length($1) == 64 && $1 !~ /[^0-9a-fA-F]/ {print; count++} END {if (count != 1) exit 1}' "$sums" >terraform.sha256
  sha256sum -c terraform.sha256
  unzip -q "$zip" terraform
  install -m 0755 terraform "$destination/terraform"
  exit 0
fi
if [[ $only == nmap ]]; then
  # Do not source the file; distribution metadata is data.
  codename=$(sed -n 's/^VERSION_CODENAME=//p' /etc/os-release)
  [[ $codename == noble || $codename == '"noble"' ]] || { echo 'nmap requires noble' >&2; exit 1; }
  # https://packages.ubuntu.com/noble/nmap ; noble Release pocket.
  nmap_version=7.94+git20230807.3be01efb1+dfsg-3build2
  sudo apt-get update -qq
  sudo apt-get install -y --no-install-recommends "nmap=$nmap_version"
  [[ $(dpkg-query -W -f='${Version}' nmap) == "$nmap_version" ]] || { echo 'nmap package version mismatch' >&2; exit 1; }
  exit 0
fi
curl --fail --silent --show-error --location --retry 3 \
  https://github.com/rhysd/actionlint/releases/download/v1.7.7/actionlint_1.7.7_linux_amd64.tar.gz -o actionlint.tar.gz
echo '023070a287cd8cccd71515fedc843f1985bf96c436b7effaecce67290e7e0757  actionlint.tar.gz' | sha256sum -c -
tar -xzf actionlint.tar.gz actionlint
curl --fail --silent --show-error --location --retry 3 \
  https://github.com/terraform-linters/tflint/releases/download/v0.66.0/tflint_linux_amd64.zip -o tflint.zip
echo '22be11cadc25cd02401e94c0ccc91aa63467debb8485c2a755d98f4c0a9d1e2e  tflint.zip' | sha256sum -c -
unzip -q tflint.zip tflint
curl --fail --silent --show-error --location --retry 3 \
  https://github.com/gitleaks/gitleaks/releases/download/v8.30.1/gitleaks_8.30.1_linux_x64.tar.gz -o gitleaks.tar.gz
echo '551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb  gitleaks.tar.gz' | sha256sum -c -
tar -xzf gitleaks.tar.gz gitleaks
# Current stable release, the line the kit host gets from docker-compose-plugin: https://github.com/docker/compose/releases/tag/v5.8.1
# Standalone invocation: https://docs.docker.com/compose/install/standalone/
curl --fail --silent --show-error --location --retry 3 \
  https://github.com/docker/compose/releases/download/v5.8.1/docker-compose-linux-x86_64 -o docker-compose
echo 'cf2713394ca63900da5d00e0be12045634cea93a504e1ab2f2ae24eed7f2d359  docker-compose' | sha256sum -c -
install -m 0755 actionlint tflint gitleaks docker-compose "$destination/"
