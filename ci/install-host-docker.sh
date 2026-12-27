#!/usr/bin/env bash
# Install on an Ubuntu 24.04 CI runner the Docker packages that a new kit host gets. The runner image has its own,
# often older, Docker and Compose, and a difference between them can break a real host while CI is green: on 2026-11-26
# Compose 2.38.2 refused a command that a newer one accepts. The host takes the newest packages, so this does too.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
[[ $(id -u) == 0 ]] || { echo 'install-host-docker requires root.' >&2; exit 1; }
bootstrap=hosting/paperclip-hermes/kit/bootstrap.sh
# The package list and the key fingerprint have one source: the bootstrap of the host.
list=$(sed -n 's/^packages=(\([a-z0-9. -]*\))$/\1/p' "$bootstrap")
fingerprint=$(sed -n "s/^    \[\[ \$fingerprint == \([0-9A-F]\{40\}\) \]\] || die 'Docker apt signing key fingerprint mismatch.'\$/\1/p" "$bootstrap")
read -r -a packages <<<"$list"
if [[ " $list " != *' docker-ce '* || " $list " != *' docker-compose-plugin '* || ${#fingerprint} != 40 ]]; then
  echo "Cannot read the Docker packages and the key fingerprint from $bootstrap." >&2
  exit 1
fi
temp=$(mktemp -d)
trap 'rm -rf -- "$temp"' EXIT
curl -fsSL --retry 3 https://download.docker.com/linux/ubuntu/gpg -o "$temp/docker.asc"
actual=$(gpg --show-keys --with-colons "$temp/docker.asc" | awk -F: '$1=="fpr" {print $10; exit}')
[[ $actual == "$fingerprint" ]] || { echo 'Docker apt signing key fingerprint mismatch.' >&2; exit 1; }
# Replace the runner's own Docker source, because apt refuses one repository with two different keys.
for source in /etc/apt/sources.list.d/*; do
  if [[ -f $source ]] && grep -qF https://download.docker.com/linux/ubuntu "$source"; then rm -f -- "$source"; fi
done
install -d -m 0755 /etc/apt/keyrings
install -m 0644 "$temp/docker.asc" /etc/apt/keyrings/docker.asc
printf 'Types: deb\nURIs: https://download.docker.com/linux/ubuntu\nSuites: noble\nComponents: stable\nArchitectures: %s\nSigned-By: /etc/apt/keyrings/docker.asc\n' \
  "$(dpkg --print-architecture)" >/etc/apt/sources.list.d/docker.sources
apt-get update -qq
DEBIAN_FRONTEND=noninteractive apt-get -o Dpkg::Options::=--force-confold install -y --allow-downgrades "${packages[@]}"
# Docker's unit allows 3 starts in 60 seconds. On a runner that has just booted, the package install can use the last one,
# and then systemd refuses this restart. So set the counter back first.
systemctl reset-failed docker.service docker.socket
if ! systemctl restart docker.service; then
  systemctl --no-pager --full status docker.service docker.socket containerd.service || true
  journalctl --no-pager --lines=80 --unit=docker.service --unit=docker.socket --unit=containerd.service
  exit 1
fi
# Docker looks for plugins in several folders, so prove that the installed packages are the ones that run.
compose=$(dpkg-query -W -f='${Version}' docker-compose-plugin)
engine=$(dpkg-query -W -f='${Version}' docker-ce)
compose=${compose%%-*} engine=${engine#*:} engine=${engine%%-*}
running_compose=$(docker compose version --short) running_engine=$(docker version --format '{{.Server.Version}}')
if [[ ${running_compose#v} != "$compose" || $running_engine != "$engine" ]]; then
  echo "Docker $running_engine with Compose $running_compose runs, but the packages are $engine and $compose." >&2
  exit 1
fi
echo "Docker $engine with Compose $compose, as on a new host."
