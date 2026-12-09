"""Verify a frozen Huaxia guest tar without extracting or booting the OS."""
import hashlib
import json
from pathlib import Path, PurePosixPath
import sys
import tarfile

archive = Path(sys.argv[1])
src = Path(__file__).resolve().parent
expected = {'opt/huaxia/bin/hx-guest': (src/'hx-guest').read_bytes(),
            'opt/huaxia/libexec/hx-runtime': (src/'hx-runtime').read_bytes(),
            'etc/huaxia/product': b'HX_QIDIAN_GUEST_V1\n'}
expected.update({'etc/systemd/system/' + f.name: f.read_bytes() for f in (src/'units').iterdir() if f.is_file()})
need = set(expected) | {'opt/huaxia/libexec/binder-setup','etc/wsl.conf','etc/huaxia/dockerd.json',
   'etc/huaxia/containerd.toml','usr/bin/docker','usr/bin/dockerd','usr/bin/containerd','usr/sbin/runc',
   'usr/bin/slirp4netns','usr/bin/nsenter','usr/bin/unshare','usr/bin/socat','usr/lib/systemd/systemd-socket-proxyd',
   'var/lib/dpkg/status'}
# Packages use /usr/bin/runc in some Ubuntu SRUs.
pkg = {}
seen = set()
with tarfile.open(archive, 'r|gz') as tf:
    for f in tf:
        rel = f.name.removeprefix('./').rstrip('/')
        paths = PurePosixPath(rel).parts
        if rel.startswith('/') or '..' in paths or any(
            x in rel.lower() for x in ('qtrade','frida','chatlog','pyweixin','winagent','onebot','napcat')
        ) or any(rel == x or rel.startswith(x + '/') for x in (
            'var/lib/huaxia-qidian','var/lib/docker','var/lib/containerd','etc/machine-id','var/lib/dbus/machine-id',
            'etc/resolv.conf','root/.ssh','root/.docker','mnt/c','mnt/d','usr/local/bin/adb')):
            raise SystemExit('UNEXPECTED_IMAGE_MEMBER')
        seen.add(rel)
        if rel in expected and (not f.isfile() or tf.extractfile(f).read() != expected[rel]):
            raise SystemExit('GUEST_SCRIPT_MISMATCH')
        if rel == 'etc/wsl.conf' and b'systemd=true' not in tf.extractfile(f).read():
            raise SystemExit('WSL_SYSTEMD_DISABLED')
        if rel == 'var/lib/dpkg/status':
            for para in tf.extractfile(f).read().decode().split('\n\n'):
                flat = dict(l.split(': ', 1) for l in para.splitlines() if not l.startswith(' ') and ': ' in l)
                if flat.get('Status') == 'install ok installed':
                    pkg[flat['Package']] = flat['Version']
        if rel in {'etc/systemd/system/'+unit for unit in ('docker.service','docker.socket','containerd.service')}:
            if not f.issym() or f.linkname != '/dev/null':
                raise SystemExit('DEFAULT_ENGINE_NOT_MASKED')
            need.add(rel)
        if rel == 'opt/huaxia/libexec/binder-setup':
            if f.mode & 0o111 == 0 or tf.extractfile(f).read(20)[0:5] != b'\x7fELF\x02':
                raise SystemExit('BINDER_HELPER_INVALID')
need.update('etc/systemd/system/'+unit for unit in ('docker.service','docker.socket','containerd.service'))
if 'usr/bin/runc' in seen:
    need.discard('usr/sbin/runc')
if need - seen:
    raise SystemExit('MISSING_MEMBERS=' + ','.join(sorted(need-seen)))
required = 'docker.io containerd runc iproute2 iptables slirp4netns socat systemd systemd-sysv util-linux ca-certificates'.split()
if set(required) - pkg.keys():
    raise SystemExit('MISSING_PACKAGES')
with archive.open('rb') as stream:
    digest = hashlib.file_digest(stream, 'sha256').hexdigest()
print(json.dumps(dict(status='ok',members=len(seen),installed_packages=len(pkg),verified_dependencies={k:pkg[k] for k in required},
                      rootfs_bytes=archive.stat().st_size,rootfs_sha256=digest)))
