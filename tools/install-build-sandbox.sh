#!/usr/bin/env bash
set -euo pipefail

# Both jobs start on fresh Ubuntu 24.04 runners. Use only the signed Ubuntu
# archive for this dependency, before fetching any private source.
sources=$(mktemp --suffix=.list)
trap 'rm -f "$sources"' EXIT
printf '%s\n' \
  'deb [signed-by=/usr/share/keyrings/ubuntu-archive-keyring.gpg] https://archive.ubuntu.com/ubuntu noble main' \
  'deb [signed-by=/usr/share/keyrings/ubuntu-archive-keyring.gpg] https://archive.ubuntu.com/ubuntu noble-updates main' \
  'deb [signed-by=/usr/share/keyrings/ubuntu-archive-keyring.gpg] https://security.ubuntu.com/ubuntu noble-security main' > "$sources"
chmod 644 "$sources"
apt_options=(-o "Dir::Etc::sourcelist=$sources" -o Dir::Etc::sourceparts=-)
sudo apt-get "${apt_options[@]}" -o APT::Update::Error-Mode=any update -qq
sudo apt-get "${apt_options[@]}" install -y --no-install-recommends --no-remove bubblewrap=0.9.0-1ubuntu0.3
/usr/bin/bwrap --version
