#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Verify ACC6 evidence with the real source-level host chain. No live endpoint."""
import ctypes
import errno
import hashlib
import json
import os
from copy import deepcopy
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch

from account_transport import ROOT, model
sys.path.insert(0,str(ROOT/'tools'))
import verify_account as v

challenge='00112233445566778899aabbccddeeff'
sw=dict(schema=1,firmware_ready=True,mcu_alive=True,registered_tunnel_types=3,
        packet_offload_verified=False,host_counter_unit='events',traffic_byte_source='PPE_MIB_to_conntrack')


def rejected(fn,*args):
    try:
        fn(*args)
    except (ValueError,TypeError,KeyError,AttributeError,OSError):
        return
    raise AssertionError('unexpected acceptance')


def compile_model(work):
    path=work/'transport.so'
    subprocess.run(['cc','-std=gnu11','-O2','-Wall','-Werror','-fno-strict-aliasing','-shared','-fPIC',
                    '-I',ROOT/'src/inc','-x','c','-','-o',path],input=model(ROOT),text=True,check=True)
    lib=ctypes.CDLL(str(path))
    lib.snapshot.restype=ctypes.c_char_p
    lib.submit_now.restype=ctypes.c_long
    lib.submit_now.argtypes=[ctypes.c_void_p]
    lib.advance_clock.argtypes=[ctypes.c_uint64]
    lib.model_ns.restype=ctypes.c_uint64
    lib.init_transport.restype=None
    lib.ticks.restype=None
    lib.advance_clock.restype=None
    lib.assert_clear.restype=None
    return lib


def run(work):
    lib=compile_model(work)
    root=ROOT.parents[1]
    usage=(root/'utils/mtk-tops-accounting/files/mtk-npu-usage').read_bytes()
    assert hashlib.sha256(usage).hexdigest()==v.FILES[v.USAGE]
    (work/'telemetry-capabilities').write_text('schema=1 mailbox_bounded=1 utilization_cores=5\n')
    executable=work/'usage'
    executable.write_text(usage.decode().replace('/proc/npu/',str(work)+'/'))
    executable.chmod(0o700)
    originally=v.measure

    def measure():
        data=lib.snapshot(1)
        if not data:
            raise ValueError('bad TRM')
        (work/'cpu-utilization-milli').write_bytes(data)
        with patch.object(v,'USAGE',str(executable)):
            return originally()

    def read(name,*args):
        if name=='state':
            return json.dumps(sw).encode()
        part={v.BASE+'communication':0,v.BASE+'mirror-load':2}[name]
        data=lib.snapshot(part)
        if not data:
            raise OSError(errno.ENODATA,'no sample')
        return data

    def ioctl(fd,cmd,payload,mutate):
        assert cmd==v.COMMAND and mutate and len(payload)==2116
        lib.advance_clock(50000)
        block=(ctypes.c_ubyte*len(payload)).from_buffer(payload)
        ret=lib.submit_now(block)
        if ret<0:
            raise OSError(-ret,'transport model')
        return ret

    def device(path,*args,**kw):
        assert path in (v.BASE+'mirror',v.BASE+'communication')
        return tempfile.TemporaryFile()

    def reset(mode=-1):
        lib.init_transport(mode)
        return {'challenge':challenge}

    profile=dict(release_sha256=next(iter(v.RELEASES)),autoload_sha256=v.AUTOLOAD,boot_tag='1'*64)
    grant = (b'fixture', None)
    with patch.object(v,'boot_gate',return_value=lambda: grant), \
         patch.object(v,'boot_profile',return_value=profile), \
         patch.object(v,'GUARDS',()), patch.object(v,'check_veto'), \
         patch.object(v,'board',return_value=('state',v.FILES)), \
         patch.object(v,'measure',side_effect=measure), patch.object(v,'read_node',side_effect=read), \
         patch.object(v,'open',create=True,side_effect=device), patch.object(v.time,'monotonic_ns',lib.model_ns), \
         patch.object(v.fcntl,'ioctl',side_effect=ioctl) as calls:
        for i in range(7):
            probe = reset()
            tokens = iter([grant]*i+[(None, 'root_unconfirmed')])
            with patch.object(v, 'boot_gate', return_value=lambda: next(tokens)):
                rejected(v.capture, probe)
            assert calls.call_count == int(i >= 4), i
            assert ('load_before' in probe) == (i >= 2), i
            assert ('load_after' in probe) == (i >= 6), i
            calls.reset_mock()
        print('PASS grant absent or lost at all seven capture boundaries')
        sample=reset()
        v.capture(sample)
        assert v.validate_boot(sample)=='r2-gbf39ef5'
        changed=dict(profile,boot_tag='2'*64)
        rejected(v.verify,dict(sample,boot_after=changed),challenge)
        rejected(v.verify,dict(sample,boot_before=None,boot_after=None),challenge)
        rejected(v.verify,dict(sample,boot_before=changed,boot_after=profile),challenge)
        print('PASS mixed boot records, missing profile rejected')
        sample['kind']='host-model'
        sample.pop('boot_before')
        sample.pop('boot_after')
        verdict=v.verify(sample,challenge)
        assert calls.call_count==1 and verdict['transport_acks']==2 and verdict['trm_acks']==10
        assert verdict['semantic_match'] and verdict['observed_cycles']==90
        assert not verdict['hardware_fork_verified'] and not verdict['active_image_verified']
        lib.assert_clear()
        print('PASS host model through actual usage shell, two sets of five TRM calls, NET, ACC6, 384 result bytes')
        print('MODEL',json.dumps(sample,sort_keys=True))
        # The rolling floor must empty before a second independent observation.
        rejected(v.capture,dict(challenge=challenge))
        assert calls.call_count==1
        lib.advance_clock(7_000_000_000)
        again=dict(challenge='f'*32)
        v.capture(again)
        again['kind']='host-model'
        assert v.verify(again,'f'*32)['transport_acks']==1 and calls.call_count==2
        print('PASS quiet baseline, post-negotiation one NET exchange, 32-bit carry and first tied maximum')
        for code,rc in ((-2,71),(-3,71),(-4,71),(-5,110),(-6,71),(-7,71),(-8,71),(172,74),(383,74)):
            report=reset(code)
            n=calls.call_count
            rejected(v.capture,report)
            assert report['rc']==-rc and lib.retired() and not lib.replies() and calls.call_count==n+1
            assert 'load_after' not in report and 'returned' in report and 'result_hex' not in report
            rejected(v.verify,report,challenge)
        print('PASS nine exchange failures, one attempt, no post-fault TRM, no accepted output')
        for core in range(5):
            for value in (0,89999,90000,94999,95000,100000,None):
                report=reset()
                lib.ticks(core,100000-(value or 0),0 if value is None else 100000)
                n=calls.call_count
                if value is None or value>=90000:
                    rejected(v.capture,report)
                    assert calls.call_count==n
                else:
                    v.capture(report)
                    assert calls.call_count==n+1 and report['load_before']['cores'][v.CORES[core]]==value
        print('PASS 35 five-core boundaries incl idle, 89.999, 90, 94.999, 95, 100, invalid TRM')
        for mode in (-9,-10):
            report=reset(mode)
            n=calls.call_count
            rejected(v.capture,report)
            assert n==calls.call_count
        print('PASS mailbox busy timeout and IRQ down before NET')
        for i in range(1024):
            lib.advance_clock(5_000_000)
            if not i:
                reset()
            token=hashlib.sha256(str(i).encode()).hexdigest()[:32]
            buf,expected=v.vector(token)
            assert not ioctl(None,v.COMMAND,buf,True) and buf[1732:]==expected
        lib.assert_clear()
        assert lib.requests()==lib.replies()==1024
        print('PASS 1024 distinct 128-bit challenges through mbox and CX0 models')

    rejected(v.verify,sample,'f'*32)
    for i in range(384):
        r=deepcopy(sample)
        bad=bytearray.fromhex(r['result_hex'])
        bad[i]^=1
        r['result_hex']=bad.hex()
        rejected(v.verify,r,challenge)
    print('PASS all 384 single-byte receipt mutations, stale challenge')
    for name in ('start','ready','returned','end'):
        for core in range(5):
            for key in ('attempts','submitted','acknowledged','errors','timeouts'):
                r=deepcopy(sample)
                c=r[name]['cores'][core]
                c[key]=str(int(c[key])+1)
                rejected(v.verify,r,challenge)
    print('PASS 100 timing snapshot counter mutations')
    for name,value in (('rc',False),('kind','unknown'),('ioctl',0),('schema',True),('files',{}),
                       ('request_sha256','e'*64),('failure',{}),('idle',sample['measured']),
                       ('measured',sample['idle']),('finish_ns',sample['begin_ns']+500_000_000),
                       ('issue_ns',sample['return_ns']),('after',dict(sw,mcu_alive=False)),
                       ('after',dict(sw,registered_tunnel_types=5))):
        rejected(v.verify,dict(sample,**{name:value}),challenge)
    for field in ('last_command','last_argument','last_error','last_ack_ms','last_send_ms'):
        r=deepcopy(sample)
        r['returned']['cores'][0][field]='0' if field.endswith('_ms') else 0xff
        rejected(v.verify,r,challenge)
    print('PASS 18 malformed records, cycle and freshness gaps, wrong endpoints, tunnel registry change')
    record=work/'model.json'
    record.write_text(json.dumps(sample))
    cmd=[sys.executable,'-B',str(ROOT/'tools/verify_account.py'),'verify',record]
    assert json.loads(subprocess.check_output(cmd+[challenge]))==verdict
    assert subprocess.run(cmd+['f'*32],capture_output=True).returncode
    record.write_text('{"schema":0,"schema":1}')
    assert subprocess.run(cmd+[challenge],capture_output=True).returncode
    print('PASS offline CLI and negative replay')

if __name__=='__main__':
    with tempfile.TemporaryDirectory() as tmp:
        run(Path(tmp))
