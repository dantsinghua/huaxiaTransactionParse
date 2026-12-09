#!/bin/sh
# Resolve packages against the exact clean Ubuntu Base, in a separate workspace.
set -eu
work=$1
base=$2
mkdir -p "$work/apt/empty" "$work/apt/lists/partial" "$work/apt/pool/partial" "$work/apt/log" "$work/apt/tmp"
tar -xOzf "$base" var/lib/dpkg/status > "$work/apt/status"
cat > "$work/apt/sources.list" <<EOF
deb [arch=amd64 signed-by=/usr/share/keyrings/ubuntu-archive-keyring.gpg] https://archive.ubuntu.com/ubuntu jammy main universe
deb [arch=amd64 signed-by=/usr/share/keyrings/ubuntu-archive-keyring.gpg] https://archive.ubuntu.com/ubuntu jammy-updates main universe
deb [arch=amd64 signed-by=/usr/share/keyrings/ubuntu-archive-keyring.gpg] https://security.ubuntu.com/ubuntu jammy-security main universe
EOF
cat > "$work/apt/apt.conf" <<EOF
Dir::Etc::parts "$work/apt/empty";
Dir::Etc::main "/dev/null";
Dir::Etc::sourcelist "$work/apt/sources.list";
Dir::Etc::sourceparts "$work/apt/empty";
Dir::Etc::preferencesparts "$work/apt/empty";
Dir::State "$work/apt";
Dir::State::status "$work/apt/status";
Dir::State::lists "$work/apt/lists";
Dir::Cache "$work/apt";
Dir::Cache::archives "$work/apt/pool";
Dir::Log "$work/apt/log";
APT::Architecture "amd64";
APT::Architectures { "amd64"; };
Acquire::Languages "none";
Acquire::Retries "2";
Acquire::https::Timeout "40";
Acquire::IndexTargets::deb::DEP-11::DefaultEnabled "false";
APT::Install-Recommends "false";
EOF
export APT_CONFIG="$work/apt/apt.conf"
export TMPDIR="$work/apt/tmp"
apt-get -o APT::Update::Error-Mode=any update
apt-get --assume-yes --download-only --no-install-recommends install docker.io iproute2 iptables slirp4netns socat util-linux systemd systemd-sysv ca-certificates kmod gzip tar procps mount
