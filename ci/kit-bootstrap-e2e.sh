#!/usr/bin/env bash
# Run the whole bootstrap.sh of the kit on a machine that looks like a new host: no Docker, and an empty data disk.
# It first removes Docker with all its data, and clears the firewall. So use it only on a machine that is thrown away.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
if [[ $* != --remove-docker ]]; then
  echo 'Usage: bash ci/kit-bootstrap-e2e.sh --remove-docker (only on a machine that you throw away)' >&2
  exit 2
fi
[[ $(id -u) == 0 ]] || { echo 'kit-bootstrap-e2e requires root.' >&2; exit 1; }
if mountpoint -q /data || [[ -e /opt/software-factory ]]; then
  echo 'This machine already has /data or /opt/software-factory.' >&2
  exit 1
fi

# The runner has its own Docker, which is too old for the kit. bootstrap.sh must install the one that a host gets.
mapfile -t packages < <(dpkg-query -W -f='${db:Status-Status} ${Package}\n' 'docker*' 'containerd*' 2>/dev/null | sed -n 's/^installed //p')
if (( ${#packages[@]} )); then
  systemctl stop docker.socket docker.service containerd.service
  # Without rsync, bootstrap.sh has to install its own tools too.
  DEBIAN_FRONTEND=noninteractive apt-get purge -y "${packages[@]}" rsync
fi
# The Compose and buildx plugins of the runner are not packages. Docker looks for plugins in these directories too.
rm -rf /var/lib/docker /var/lib/containerd /etc/docker /etc/containerd /usr/{,local/}{lib,libexec}/docker /etc/apt/keyrings/docker.asc
for source in /etc/apt/sources.list.d/*; do
  if [[ -f $source ]] && grep -qF https://download.docker.com/linux/ubuntu "$source"; then rm -f -- "$source"; fi
done
for tool in iptables ip6tables; do
  if ! command -v "$tool" >/dev/null; then continue; fi
  "$tool" -w -P FORWARD ACCEPT
  for table in filter nat; do
    "$tool" -w -t "$table" -F
    "$tool" -w -t "$table" -X
  done
done
if command -v docker || command -v dockerd; then
  echo 'Docker is still on this machine.' >&2
  exit 1
fi

# Paperclip needs about 17 GB in the new Docker. The file takes only the space that is used, so a full runner disk would
# show up as a damaged data disk.
df -h /
if (( $(df --output=avail --block-size=1G / | tail -n 1) < 20 )); then
  echo 'The runner has less than 20 GB of free space, which is too little for this test.' >&2
  exit 1
fi
truncate -s 30G /sf-data.img
mkfs.ext4 -q -L sf-data /sf-data.img
install -d /data
mount -o loop /sf-data.img /data
python3 -m pytest -q -s -p no:cacheprovider hosting/paperclip-hermes/kit/e2e/new_host.py
