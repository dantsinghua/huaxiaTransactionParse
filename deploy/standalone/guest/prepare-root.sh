#!/bin/bash
# Run only inside the newly imported, disposable, clean Ubuntu build distribution.
set -Eeuo pipefail
die() { echo "HX_BUILD_ERROR=$1" >&2; exit 1; }
[ "$(id -u)" = 0 ] || die ROOT_REQUIRED
[ "${WSL_DISTRO_NAME:-}" = HuaxiaQidianBuild20261202 ] || die WRONG_BUILD_DISTRO
[ "$(dpkg --print-architecture)" = amd64 ] || die WRONG_ARCH
. /etc/os-release
[ "$ID" = ubuntu ] && [ "$VERSION_ID" = 22.04 ] || die WRONG_OS
src=$(cd -- "$(dirname -- "$0")" && pwd)
pool=$(realpath "$1")
out=$(realpath -m "$2")
helper=$(realpath "$3")
case "$out" in /mnt/c/*/guest-rootfs.tar.gz) ;; *) die BAD_OUTPUT;; esac
[ -s "$helper" ] || die MISSING_BINDER_HELPER
test ! -e /opt/qtrade && test ! -e /var/lib/qtrade && test ! -e /var/lib/docker || die NONEMPTY_BASE
test ! -e "$out" || die OUTPUT_EXISTS
export DEBIAN_FRONTEND=noninteractive LANG=C LC_ALL=C
mkdir -p /usr/sbin /etc/systemd/system
printf '#!/bin/sh\nexit 101\n' > /usr/sbin/policy-rc.d
chmod 755 /usr/sbin/policy-rc.d
for unit in docker.service docker.socket containerd.service; do ln -sfn /dev/null "/etc/systemd/system/$unit"; done
shopt -s nullglob
packages=("$pool"/*.deb)
(( ${#packages[@]} )) || die EMPTY_DEB_POOL
install -d -m 755 /run/hx-build/empty.d
: > /run/hx-build/empty.list
apt-get -y --no-install-recommends -o Dir::Etc::sourcelist=/run/hx-build/empty.list \
    -o Dir::Etc::sourceparts=/run/hx-build/empty.d -o Dpkg::Options::=--force-confold install "${packages[@]}"
test -z "$(dpkg --audit)" || die DPKG_INCOMPLETE
rm -f /usr/sbin/policy-rc.d
install -d -m 755 /opt/huaxia/bin /opt/huaxia/libexec /etc/huaxia
install -m 755 "$src/hx-guest" /opt/huaxia/bin/hx-guest
install -m 755 "$src/hx-runtime" "$helper" /opt/huaxia/libexec/
install -m 644 "$src"/units/hx-* /etc/systemd/system/
printf 'version = 3\ndisabled_plugins = ["io.containerd.cri.v1.runtime", "io.containerd.cri.v1.images"]\n' > /etc/huaxia/containerd.toml
printf '{"features":{"containerd-snapshotter":false}}\n' > /etc/huaxia/dockerd.json
printf 'HX_QIDIAN_GUEST_V1\n' > /etc/huaxia/product
printf '[boot]\nsystemd=true\n[interop]\nappendWindowsPath=false\n' > /etc/wsl.conf
for bin in docker dockerd containerd runc unshare nsenter slirp4netns systemctl socat; do command -v "$bin" >/dev/null || die MISSING_BINARY; done
test -x /lib/systemd/systemd-socket-proxyd || die SOCKET_PROXY_MISSING
/opt/huaxia/libexec/binder-setup --self-check
/bin/bash -n /opt/huaxia/bin/hx-guest /opt/huaxia/libexec/hx-runtime
mkdir -p "$(dirname "$out")"
# Export only the clean virtual disk. Omit WSL-generated host identity, mount points' contents and build logs.
cd /
tar --numeric-owner --one-file-system --exclude='./mnt/*' --exclude='./dev/*' --exclude='./proc/*' \
    --exclude='./sys/*' --exclude='./run/*' --exclude='./tmp/*' --exclude='./root/*' \
    --exclude='./home/*' --exclude='./var/tmp/*' --exclude='./var/log/*' --exclude='./var/cache/apt/*' \
    --exclude='./var/lib/apt/lists/*' --exclude='./var/lib/systemd/random-seed' --exclude='./var/lib/dbus/machine-id' \
    --exclude='./etc/machine-id' --exclude='./etc/hosts' --exclude='./etc/resolv.conf' --exclude='./etc/hostname' \
    --exclude='./init' --exclude='./lost+found' --exclude='./etc/ld.so.conf.d/ld.wsl.conf' \
    --exclude='./usr/lib/wsl/*' --exclude='./snap/*' -cf - . | gzip -1 > "$out.partial"
mv -- "$out.partial" "$out"
sha256sum "$out"
