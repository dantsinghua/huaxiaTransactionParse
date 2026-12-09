"""Copy only the standalone runtime, official APK, and display client from verified inputs."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import tarfile
import tempfile


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def put(stream, dst, expected):
    dst.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=dst.parent, prefix='.stage-', delete=False) as out:
        tmp = Path(out.name)
        try:
            shutil.copyfileobj(stream, out, 2 * 1024 * 1024)
            out.flush()
            if digest(tmp) != expected:
                raise ValueError('input digest mismatch: ' + dst.name)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
    tmp.replace(dst)


def main():
    parser = argparse.ArgumentParser()
    for name in ('stage', 'materials', 'payload', 'source-rootfs', 'screen-manifest', 'apk', 'win-python'):
        parser.add_argument('--' + name, required=True, type=Path)
    a = parser.parse_args()
    stage = a.stage.resolve()
    stage.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(stage).free < 62 * 1024**3:
        raise ValueError('insufficient stage volume reserve')
    src = a.payload
    specs = {k['component']: k for k in json.loads(a.materials.read_bytes())['components']}
    for key, path, dest in (
        ('microsoft-wsl-x64', src/'third_party/wsl/wsl.msi', 'wsl.msi'),
        ('binder-kernel', src/'kernel/out/bzImage', 'bzImage'),
        ('qidian-android', a.apk, 'qidian.apk'),
    ):
        with path.open('rb') as f:
            put(f, stage/'payload'/dest, specs[key]['sha256'])
    img = stage/'payload/redroid-11.tar'
    spec = specs['redroid-android-amd64']
    if not img.exists() or digest(img) != spec['sha256']:
        with tarfile.open(a.source_rootfs, 'r:*') as tar:
            for member in tar:
                if member.name.removeprefix('./') == 'var/lib/qtrade/images/redroid-11.tar':
                    if not member.isfile() or member.size != spec['bytes']:
                        raise ValueError('bad image member')
                    with tar.extractfile(member) as inp:
                        put(inp, img, spec['sha256'])
                    break
            else:
                raise ValueError('image member absent')
    mf = json.loads(a.screen_manifest.read_bytes())
    want = {f['path'].split('/')[-1]: f['sha256'] for f in mf['files']
            if f['path'].startswith('pkg/scrcpy/') and (f['path'].endswith(('.dll','.exe')) or
                                                         f['path'].endswith('/scrcpy-server'))}
    if not {'scrcpy.exe','scrcpy-server','adb.exe','SDL3.dll'} <= want.keys():
        raise ValueError('display runtime manifest incomplete')
    for filename, sha in want.items():
        directory = 'platform-tools' if filename in ('adb.exe', 'AdbWinApi.dll', 'AdbWinUsbApi.dll') else 'scrcpy'
        with (src/'third_party'/directory/filename).open('rb') as f:
            put(f, stage/'screen'/filename, sha)
    shutil.copyfile(src/'third_party/scrcpy/LICENSE.txt',stage/'screen/LICENSE.txt')
    shutil.copyfile(src/'third_party/platform-tools/NOTICE.txt',stage/'screen/ADB-NOTICE.txt')
    # Standard embeddable CPython only; do not copy any installed business application or site packages.
    runtime = stage/'runtime'
    runtime.mkdir(exist_ok=True)
    files = ('python.exe','pythonw.exe','python312.dll','python3.dll','python312.zip',
             'vcruntime140.dll','vcruntime140_1.dll','_socket.pyd','select.pyd','_hashlib.pyd',
             '_ssl.pyd','libssl-3.dll','libcrypto-3.dll','_queue.pyd','_overlapped.pyd','_asyncio.pyd',
             '_uuid.pyd','_ctypes.pyd','libffi-8.dll','unicodedata.pyd','_bz2.pyd','_lzma.pyd','LICENSE.txt')
    for filename in files:
        shutil.copyfile(a.win_python/filename,runtime/filename)
    (runtime/'python312._pth').write_bytes(b'python312.zip\r\n.\r\n../app\r\n')
    print('verified neutral payloads:', len(specs)-1, 'screen files:',len(want),'embedded runtime files:',len(files))


if __name__=='__main__':
    main()
