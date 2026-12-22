#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Offline only. Pass the reference bf39ef5 root and independently checked CI inspection JSON."""
from pathlib import Path
import sys,json,hashlib
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'tools'))
import verify_account as v
root=Path(sys.argv[1])
ci=json.loads(Path(sys.argv[2]).read_text())
assert ci['run']=='50708433640' and ci['sysupgrade']=='0b967cb2a7214fc727794996ffd32858de496a31f1ea3e50644b5412a178e129'
for name,digest in {**v.FILES,'/etc/modules.d/70-npu-autoload':v.AUTOLOAD}.items():
    assert ci['files'][name[1:]]==hashlib.sha256((root/name[1:]).read_bytes()).hexdigest()==digest
assert v.RELEASES[ci['files']['etc/openwrt_release']]==ci['revision']=='r2-g9d9b766'
print('PASS two actual file profiles, six tool pins + autoload; active image remains unknown')
def reject(fn,*args):
    try: fn(*args)
    except (TypeError,KeyError,ValueError,OSError):return
    raise AssertionError('unexpected acceptance')
challenge='1'*32
boot=b'12345678-1234-1234-aabb-102030405060'
files={'/etc/openwrt_release':(root/'etc/openwrt_release').read_bytes(),
       '/etc/modules.d/70-npu-autoload':(root/'etc/modules.d/70-npu-autoload').read_bytes(),
       '/proc/sys/kernel/random/boot_id':boot}
def missing(name):
    raise FileNotFoundError
with patch.object(v,'read_node',side_effect=lambda name,*a:files[name]),patch.object(v.os,'lstat',side_effect=missing) as ls:
    b=v.boot_profile(challenge)
    assert boot.decode() not in str(b) and b!=v.boot_profile('2'*32)
    for rev,label in v.RELEASES.items():
        d=dict(b,release_sha256=rev)
        assert v.validate_boot(dict(boot_before=d,boot_after=d))==label
    for key in files:
        with patch.dict(files,{key:files[key]+b'!'}):
            reject(v.boot_profile,challenge)
    for key in v.VETO:
        ls.side_effect=lambda name:object() if name==key else missing(name)
        with patch.object(v,'board') as board,patch.object(v.fcntl,'ioctl') as ioctl:
            reject(v.capture,dict(challenge=challenge))
            assert not board.called and not ioctl.called
    ls.side_effect=PermissionError
    reject(v.capture,dict(challenge=challenge))
    assert len(v.VETO)==6 and '/etc/config/.traffic-cx0.fault' in v.VETO
    print('PASS six veto paths, unreadable status, malformed release/autoload/boot, per-challenge boot tag')

import tempfile,fcntl,os
with tempfile.TemporaryDirectory() as tmp:
    guards=tuple(str(Path(tmp)/str(i)) for i in range(2))
    def lock():
        with v.collector_locks() as stable:
            stable()
    with patch.object(v,'GUARDS',guards),patch.object(v,'VETO',()):
        lock()
        assert all(not Path(k).exists() for k in guards)
        for k in guards:
            with v.collector_locks() as stable:
                Path(k).touch()
                reject(stable)
            with open(k,'r') as busy:
                fcntl.flock(busy,fcntl.LOCK_EX|fcntl.LOCK_NB)
                reject(lock)
            with v.collector_locks() as stable:
                reject(lock)
                os.rename(k,k+'.saved')
                reject(stable)
                Path(k).touch()
                reject(stable)
            lock()
            Path(k).unlink()
            Path(k).symlink_to(k+'.saved')
            reject(lock)
            Path(k).unlink()
            Path(k).touch()
        lock()
    print('PASS both nonblocking collector locks, contention, inode changes and absence, symlinks, clean release')

# Two independent git checkouts, or matching APK roots extracted without
# root privileges. The VM suite separately checks installed ownership.
policy = Path(v.LAB, 'cx0_boot.py').read_bytes()
assert hashlib.sha256(policy).hexdigest() == v.POLICY_SHA
if len(sys.argv) == 5:
    for folder, expected in zip(map(Path, sys.argv[3:5]), (v.R53_SHA, v.R54_SHA)):
        assert hashlib.sha256((folder/'identity.py').read_bytes()).hexdigest() == expected
        installed = folder/'cx0_boot.py'
        if expected == v.R53_SHA:
            assert not installed.exists()
        else:
            assert installed.read_bytes() == policy
    print('PASS legacy collector pin, current collector pin and exact companion policy')
with tempfile.TemporaryDirectory() as work:
    source = Path(work, 'traffic')
    lab = Path(work, 'tool')
    source.mkdir()
    lab.mkdir()
    collector = source/'identity.py'
    old, new = b'old', b'new'
    companion = lab/'cx0_boot.py'
    installed = source/'cx0_boot.py'
    collector.write_bytes(old)
    companion.write_bytes(policy)
    original = os.lstat

    def ownership(path):
        info = list(original(path))
        info[4] = 0
        return os.stat_result(info)

    with patch.object(v, 'TRAFFIC', source), patch.object(v, 'LAB', lab), \
            patch.object(v, 'quiet_legacy', side_effect=ValueError('active collector')) as active, \
            patch.object(os, 'lstat', side_effect=ownership), \
            patch.object(v, 'R53_SHA', hashlib.sha256(old).hexdigest()), \
            patch.object(v, 'R54_SHA', hashlib.sha256(new).hexdigest()):
        callback = v.boot_gate()
        reject(callback)
        assert active.call_count == 1
        installed.write_bytes(policy)
        reject(v.boot_gate)
        reject(callback)
        installed.unlink()
        companion.chmod(0o666)
        reject(v.boot_gate)
        companion.chmod(0o644)
        companion.write_bytes(b'raise AssertionError("not a trusted policy")')
        reject(v.boot_gate)
        companion.write_bytes(policy)
        collector.write_bytes(new)
        reject(v.boot_gate)
        installed.symlink_to(companion)
        reject(v.boot_gate)
        installed.unlink()
        installed.write_bytes(b'edited')
        reject(v.boot_gate)
        installed.write_bytes(policy)
        callback = v.boot_gate()
        installed.rename(source/'retired')
        reject(callback)
        collector.write_bytes(b'other')
        reject(v.boot_gate)
        assert active.call_count == 1
    print('PASS no fallback on missing r54, wrong owner mode, mix, symlink, change or active legacy')

with tempfile.TemporaryDirectory() as work:
    ref = Path(work, 'release')
    original = files['/etc/openwrt_release']
    rev = b'r2-g48bfcf0'
    fixture = original.replace(b'r2-gbf39ef5', rev)
    ref.write_bytes(fixture)
    key, name = v.image_profile(ref)
    assert key == hashlib.sha256(fixture).hexdigest() and name == rev.decode()
    assert key not in v.RELEASES
    for bad in (fixture+b'\n', fixture.replace(b'25.12', b'24.10'),
                fixture.replace(rev, b'r2-gxyz'), fixture.replace(rev, b'r2-g1234567', 1),
                fixture.replace(b'filogic_a73', b'filogic'), fixture*3):
        ref.write_bytes(bad)
        reject(v.image_profile, ref)
    print('PASS synthetic revision-only delta, six malformed image references rejected')
