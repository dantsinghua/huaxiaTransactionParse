"""Assemble the single x64 Windows installer from a verified independent guest and neutral inputs."""
import argparse
import ast
import hashlib
from pathlib import Path
import shutil
import subprocess
import sys

SRC = Path(__file__).resolve().parents[1]
PAYLOADS = {
    'wsl.msi': 'ffc88065b767806451b2eadb92c3ad3d4031f2d34b5c93e84250b17cc00dbbf7',
    'bzImage': '35a985bc223ff71d8bd0bee181a0325597bc265b09d16110f1e2ec59dec55662',
    'redroid-11.tar': '0c1451fd998440fc6a67c006ea1e250528c77390b50e5043e16dc1459dcfcf61',
    'qidian.apk': '2cb9564cbeaed5050b2ff03837f514e33594c76773f08fa067523adeb5641ab2',
}


def digest(path):
    with path.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def win(path):
    return subprocess.check_output(['wslpath', '-w', str(path.resolve())], text=True).strip()


def audit_rootfs(archive):
    subprocess.run([sys.executable, str(SRC / 'guest/verify-rootfs.py'), str(archive)], check=True)


def main():
    p=argparse.ArgumentParser()
    p.add_argument('--build-root',required=True,type=Path)
    p.add_argument('--iscc',required=True,type=Path)
    p.add_argument('--language',required=True,type=Path)
    p.add_argument('--stage-only',action='store_true')
    a=p.parse_args()
    b=a.build_root.resolve()
    stage=b/'stage'
    if shutil.disk_usage(b).free < 62*1024**3:
        raise ValueError('build volume reserve')
    for name,expected in PAYLOADS.items():
        if digest(stage/'payload'/name)!=expected:
            raise ValueError('payload changed: '+name)
    audit_rootfs(stage/'payload/guest-rootfs.tar.gz')
    (stage/'app').mkdir(exist_ok=True)
    app_sources = {f.name:f for f in (SRC/'ui').iterdir() if f.is_file() and f.suffix in ('.html','.js','.css','.py','.svg','.ico','.png','.woff2')}
    if not {'client.py','index.html','client.js','style.css'} <= app_sources.keys():
        raise ValueError('missing client assets')
    for name,src in app_sources.items():
        if src.suffix=='.py':ast.parse(src.read_bytes())
        shutil.copyfile(src,stage/'app'/name)
    if set(x.name for x in (stage/'app').iterdir())!=set(app_sources):
        raise ValueError('unexpected client staging files')
    for name in ('bootstrap.ps1','bootstrap-system.ps1','README.md'):
        f=SRC/'windows'/name
        if f.suffix=='.ps1' and not f.read_bytes().isascii():raise ValueError('non-ASCII script')
        shutil.copyfile(f,stage/name)
    expected={'HuaxiaQidian.exe','huaxia.ico','bootstrap.ps1','bootstrap-system.ps1','README.md','runtime','screen','payload','app'}
    if set(f.name for f in stage.iterdir()) - {'SHA256SUMS'} != expected:
        raise ValueError('unexpected staging layout')
    payload_files={f.name for f in (stage/'payload').iterdir()}
    if payload_files!=set(PAYLOADS)|{'guest-rootfs.tar.gz'}:
        raise ValueError('unexpected payload')
    files=sorted(f for f in stage.rglob('*') if f.is_file() and f.name!='SHA256SUMS')
    (stage/'SHA256SUMS').write_text(''.join(f'{digest(f)}  {f.relative_to(stage).as_posix()}\n' for f in files),encoding='ascii')
    print('Verified installation files:',len(files),flush=True)
    if a.stage_only:return
    out=b/'output';out.mkdir(exist_ok=True)
    with (b/'compile.log').open('wb') as log:
        subprocess.run([str(a.iscc),'/DStage='+win(stage),'/DOut='+win(out),
                        '/DChineseMessages='+win(a.language),win(SRC/'packaging/huaxia-qidian-trader.iss')],
                       stdout=log,stderr=subprocess.STDOUT,timeout=2400,check=True)
    exe=out/'Huaxia-Qidian-Trader-Setup-1.0.0-x64.exe'
    check=digest(exe);exe.with_suffix('.exe.sha256').write_text(f'{check}  {exe.name}\n',encoding='ascii')
    print('Installer:',exe.stat().st_size,check,flush=True)

if __name__=='__main__':
    main()
