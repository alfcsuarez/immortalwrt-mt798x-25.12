"""Run from mtwifi-cfg with python3 tests/dispatcher.py /path/to/ucode (with fs)."""
from pathlib import Path
import subprocess
import sys
import tempfile

config = Path("../../../network/config")
wireless = config / "wifi-scripts/files/lib/netifd"
ucode = Path(sys.argv[1]).resolve()

# Exercise the packaged dispatcher. Replace only system services, process
# creation, and the L1 command. Each simulated completion advances the queue.
with tempfile.TemporaryDirectory() as directory:
    root = Path(directory)
    (root / "wifi").mkdir()
    (root / "wifi/utils.uc").write_text("export function find_phy() {}")
    (root / "ubus.uc").write_text("""
export const STATUS_INVALID_ARGUMENT = 2;
export const STATUS_NOT_FOUND = 4;
export function call(x) {}
export function publish(name,obj) {return obj;}
export function listener(name,fn) {}
""")
    (root / "uloop.uc").write_text("""
export function timer(ms,cb) {
    if (ms==30000) global.timeout=cb;
    return {set:()=> {if (ms == 1) global.dispatch=cb;},cancel:()=>{}};
}
export function interval(ms,cb) { return { cancel:()=>{} }; }
""")
    (root / "utils.uc").write_bytes((config / "netifd/files/lib/netifd/utils.uc").read_bytes())
    (root / "wireless-device.uc").write_bytes((wireless / "wireless-device.uc").read_bytes())
    src = (wireless / "wireless.uc").read_text()
    assert src.count('"/sbin/l1util order"') == 1
    (root / "wireless.uc").write_text(src.replace('"/sbin/l1util order"', '"cat order.json"'))
    (root / "order.json").write_text("""
{"zzz":{"card":1,"slot":1},"bb":{"card":1,"slot":2},
 "aa":{"card":1,"slot":3},"other":{"card":2,"slot":1}}
""")
    (root / "test.uc").write_text("""
import { readfile, writefile } from "fs";
global.netifd = {
    main_path: ".", log:()=>{}, interface_get_enabled:()=>null, interface_get_bridge:()=>null,
    process: (p) => {
        assert(!global.job, "overlapping handlers");
        global.job=p;
        return {cancel:()=>{ global.killed=global.job; global.job=null; }};
    }
};
let w = loadfile("wireless.uc")();
let r = netifd.wireless;
r.handlers.mtwifi={script:"mtwifi.sh",device:{type:3, disabled:7}};
let data = {};
for (let name in ["aa","other","zzz","bb"])
    data[name]={".type":"wifi-device",type:"mtwifi"};
w.config_init({get_all:()=>data});
function step(action, status) {
    let p=global.job;
    assert(p && p.argv[2]+" "+p.argv[3] == action, "expected " + action);
    global.job=null;
    if (p.argv[2]=="setup" && !status)
        r.devices[p.argv[3]].notify({args:{command:0}});
    p.cb(status || 0);
    global.dispatch();
}
function run(actions) {
    for (let action in actions) step(action);
    assert(!global.job, "unexpected trailing operation");
}
function call(op, device) { r.obj[op].call({args:{device}}); }
w.config_start();
run(["setup zzz","setup bb","setup aa","setup other"]);
call("down");
call("up");
run(["teardown other","teardown aa","teardown bb","teardown zzz",
     "setup other","setup zzz","setup bb","setup aa"]);
print("ok - serialized quick restart in physical order\\n");

call("down","other");
run(["teardown other"]);
assert(r.devices.zzz.state=="up" && r.devices.aa.state=="up");
call("down");
step("teardown aa", 256);
assert(!global.job && r.devices.aa.teardown_failed);
call("down","aa");
run(["teardown aa","teardown bb","teardown zzz"]);
print("ok - isolated shutdown and secondary failure barrier with retry\\n");

call("up","zzz");
run(["setup zzz"]);
let dev = r.devices.zzz;
dev.handler_data = { old: { ifname: "ra0" } };
dev.procs = [ { pid: 3, exe: "example" } ];
call("reconf","zzz");
step("setup zzz", """ + str(int(sys.argv[2]) if len(sys.argv) > 2 else 75 << 8) + """);
assert(!global.job && dev.state=="up" && dev.handler_data.old.ifname=="ra0");
assert(dev.retry_setup_failed && length(dev.procs)==1 && dev.procs[0].pid==3);
call("reconf","zzz");
run(["setup zzz"]);
assert(!dev.retry_setup_failed && dev.state=="up");
print("ok - untouched primary retains handler state and process tracking\\n");

call("reconf","zzz");
step("setup zzz", 256);
run(["teardown zzz","setup zzz"]);
print("ok - ordinary error still invokes cleanup and retry\\n");

// No sleeping for a sibling with changed AP/STA slots. The owner was
// already UP before reconf. Require a *new* UP and a clean exit.
call("up");
run(["setup bb","setup aa","setup other"]);
function payload() { return json(global.job.argv[4]); }
call("reconf","bb");
call("reconf","other");
step("setup bb",77 << 8);
assert(r.devices.bb.state=="up" && !r.devices.bb.status().up && r.devices.bb.status().pending);
step("setup other");
assert(global.job.argv[3]=="zzz" && payload().mtwifi_waiters.bb);
assert(r.devices.bb.status().pending && r.devices.bb.wait_primary=="zzz");
step("setup zzz");
assert(payload().mtwifi_primary=="zzz");
run(["setup bb"]);
assert(!r.devices.bb.status().pending && !r.devices.bb.retry_setup_failed);
print("ok - live sibling yields to a fresh primary completion and another card runs\\n");

// A successful primary may have brought the waiter down. A second
// untouched preflight cannot make the cached UP state public again.
for (let fail in [75, 77]) {
    call("reconf","bb");
    step("setup bb",77 << 8);
    assert(payload().mtwifi_waiters.bb);
    step("setup zzz");
    assert(payload().mtwifi_primary == "zzz");
    step("setup bb",fail << 8);
    let st = r.devices.bb.status();
    assert(!st.up && !st.pending && st.retry_setup_failed && !global.job);
    call("up","bb");
    assert(!payload().mtwifi_primary);
    run(["setup bb"]);
    assert(r.devices.bb.status().up && !r.devices.bb.status().retry_setup_failed);
}
print("ok - a failed grant retry stays down until explicit setup succeeds\\n");

call("reconf","bb");
step("setup bb",77 << 8);
dev.notify({args:{command:4,data:{retry:0}}});
step("setup zzz",256);
run(["teardown zzz"]);
assert(!r.devices.bb.status().pending && dev.state=="down");
assert(!r.devices.bb.status().up && r.devices.bb.status().retry_setup_failed);
assert(!r.devices.bb.wait_primary && r.devices.bb.primary_failed=="zzz");
call("up","zzz");
step("setup zzz");
assert(payload().mtwifi_primary=="zzz");
step("setup bb",77 << 8);
assert(!global.job && r.devices.bb.retry_setup_failed && !r.devices.bb.status().pending);
assert(r.devices.bb.state=="up");
print("ok - failed owner never releases a waiter and a mismatch cannot loop\\n");

call("reconf","bb");
step("setup bb",77 << 8);
call("down","bb");
run(["setup zzz","teardown bb"]);
assert(!r.devices.bb.status().pending && !r.devices.bb.autostart);
call("up","bb");
run(["setup bb"]);
print("ok - cancellation during a primary handoff never restarts a stopped peer\\n");

call("reconf","zzz");
step("setup zzz",78 << 8);
assert(!global.job && dev.state=="teardown" && dev.teardown_failed);
assert(dev.retry_setup_failed && !dev.status().up && !dev.status().pending);
call("up","zzz");
assert(payload().mtwifi_unwind);
step("teardown zzz",256);
assert(!global.job && dev.teardown_failed);
call("down");
step("teardown other");
step("teardown aa");
step("teardown bb");
assert(payload().mtwifi_unwind);
step("teardown zzz");
assert(!global.job && !dev.unwind_failed && dev.state=="down");
print("ok - incomplete unwind skips generic teardown and remains guarded on retry\\n");

call("up");
run(["setup zzz","setup bb","setup aa","setup other"]);
call("reconf","zzz");
call("down","zzz");
step("setup zzz",78 << 8);
assert(!global.job && dev.teardown_failed && !dev.autostart);
call("down");
run(["teardown other","teardown aa","teardown bb","teardown zzz"]);
print("ok - cancellation cannot override failed rollback protection\\n");

// No success notification when disabled or removed mid-recovery.
function failedPeer() {
    let peer = r.devices.bb, st = peer.status();
    assert(!st.up && !st.pending && st.retry_setup_failed && !peer.wait_primary);
}
function deadline() {
    let old = global.job;
    global.timeout();
    assert(global.killed == old && !global.job);
    old.cb(0); // a late callback cannot undo the failure guard
    global.dispatch();
}
call("up");
run(["setup zzz","setup bb","setup aa","setup other"]);
call("reconf","bb");
step("setup bb",77 << 8);
assert(r.devices.bb.status().pending);
let originalOrder = readfile("order.json");
writefile("order.json","invalid");
w.config_init({get_all:()=>data});
assert(r.devices.bb.slot?.slot==2 && dev.slot?.slot==1);
writefile("order.json",originalOrder);
dev.update({ ...dev.data, config:{...dev.data.config,disabled:true} });
failedPeer();
step("setup zzz",256);
step("teardown zzz",256);
failedPeer();
call("up","bb");
call("reconf","bb");
assert(!global.job);
failedPeer();
call("down","zzz");
step("teardown zzz");
assert(!dev.status().up && dev.status().disabled);
function independentPeer() {
    assert(!r.devices.bb.status().up && !r.devices.bb.primary_failed);
    assert(!payload().mtwifi_primary);
    step("setup bb",75 << 8);
    failedPeer();
    assert(!global.job);
    call("up","bb");
    run(["setup bb"]);
    assert(r.devices.bb.status().up && !r.devices.bb.retry_setup_failed);
    call("reconf","bb");
    assert(!payload().mtwifi_primary);
    run(["setup bb"]);
    call("down","bb");
    run(["teardown bb"]);
    call("up","bb");
    run(["setup bb"]);
    assert(r.devices.bb.status().up && !r.devices.bb.status().pending);
}
independentPeer();
print("ok - disabled primary releases live peer only after successful cleanup, no grant required\\n");
dev.update({ ...dev.data, config:{...dev.data.config,disabled:false} });
call("up","zzz");
run(["setup zzz"]);

call("reconf","bb");
step("setup bb",77 << 8);
dev.destroy();
failedPeer();
step("setup zzz",256);
assert(payload().mtwifi_removed_slot == "1:1");
step("teardown zzz");
assert(!r.devices.zzz);
independentPeer();
print("ok - removed primary permits peer setup, reconf and restart without replacement\\n");
w.config_init({get_all:()=>data});
w.config_start();
dev=r.devices.zzz;
run(["setup zzz"]);

// The owner can be retired while the sibling preflight is still running.
// Exercise both a restored UP snapshot and a first start, including a
// second preflight which must NOT cause an unbounded retry.
for (let remove in [false, true]) {
    for (let fresh in [false, true]) {
        for (let down in [false, true]) {
            if (down) {
                call("down","zzz");
                run(["teardown zzz"]);
            }
            if (fresh) {
                call("down","bb");
                run(["teardown bb"]);
                call("up","bb");
            } else
                call("reconf","bb");
            if (remove)
                dev.destroy();
            else
                dev.update({ ...dev.data, config:{...dev.data.config,disabled:true} });
            step("setup bb",77 << 8);
            if (!down) {
                failedPeer();
                step("teardown zzz",256);
                failedPeer();
                call("up","bb");
                call("reconf","bb");
                assert(!global.job);
                failedPeer();
                call("down","zzz");
                step("teardown zzz");
            }
            assert(!r.devices.bb.status().up && !payload().mtwifi_primary);
            step("setup bb",77 << 8);
            assert(!global.job);
            failedPeer();
            call("up","bb");
            run(["setup bb"]);
            assert(r.devices.bb.status().up && !r.devices.bb.status().pending);
            call("reconf","bb");
            run(["setup bb"]);
            if (remove) {
                assert(!r.devices.zzz);
                w.config_init({get_all:()=>data});
                w.config_start();
                dev=r.devices.zzz;
            } else {
                dev.update({ ...dev.data, config:{...dev.data.config,disabled:false} });
                call("up","zzz");
            }
            run(["setup zzz"]);
        }
    }
}
print("ok - retirement before sibling preflight result, live or cold, cleanup barrier and bounded retry\\n");

call("reconf","bb");
step("setup bb",77 << 8);
step("setup zzz",256);
step("teardown zzz");
assert(r.devices.bb.status().pending);
step("setup zzz",256);
step("teardown zzz");
step("setup zzz",256);
step("teardown zzz");
assert(r.devices.bb.status().pending);
step("setup zzz",256);
step("teardown zzz");
failedPeer();
assert(!global.job);
call("up","zzz");
run(["setup zzz","setup bb"]);
print("ok - four failed owner attempts stop waiting only when retries exhaust\\n");

call("reconf","bb");
step("setup bb",77 << 8);
// The wrapper may be killed after a sibling was reopened, or after CMD_UP.
dev.notify({args:{command:0}});
deadline();
assert(!global.job && dev.teardown_failed && dev.unwind_failed && !dev.status().up);
failedPeer();
call("down","zzz");
assert(payload().mtwifi_unwind);
deadline();
assert(dev.teardown_failed && dev.unwind_failed && !global.job);
call("down");
step("teardown other");
step("teardown aa");
step("teardown bb");
assert(payload().mtwifi_unwind);
step("teardown zzz");
assert(!global.job && !dev.teardown_failed);
print("ok - outer setup and teardown deadlines preserve guard even after UP and late completion\\n");

call("up","zzz");
step("setup zzz",9);
assert(dev.teardown_failed && dev.unwind_failed && !global.job);
call("down","zzz");
assert(payload().mtwifi_unwind);
step("teardown zzz");
print("ok - signalled wrapper requires checked reverse cleanup\\n");

// A second card is in front of the retry in the FIFO. Disabling the
// owner between CMD_UP and actual dispatch must revoke that one-shot grant.
call("up");
run(["setup zzz","setup bb","setup aa","setup other"]);
call("reconf","bb");
step("setup bb",77 << 8);
call("reconf","other");
step("setup zzz");
assert(global.job.argv[3]=="other" && r.devices.bb.primary_ready=="zzz");
assert(r.devices.bb.notify({args:{command:0}}) != 0);
call("down","zzz");
failedPeer();
let blocked=r.devices.bb;
blocked.update({...blocked.data,config:{...blocked.data.config,channel:"36"}});
failedPeer();
call("reconf","bb");
failedPeer();
run(["setup other","teardown zzz"]);
failedPeer();
call("up","zzz");
step("setup zzz");
assert(payload().mtwifi_primary=="zzz" && payload().config.channel=="36");
run(["setup bb"]);
print("ok - invalidated queued handoff keeps the latest config and rejects stale UP\\n");

// A new in-flight config must not be swallowed by a preflight failure.
// Once dispatched with that config a repeat failure is terminal.
for (let fail in [75, 77]) {
    let peer = r.devices.bb;
    call("reconf","bb");
    step("setup bb",77 << 8);
    step("setup zzz");
    assert(payload().mtwifi_primary == "zzz");
    let channel = fail == 75 ? "44" : "52";
    peer.update({...peer.data,config:{...peer.data.config,channel}});
    step("setup bb",fail << 8);
    assert(payload().config.channel == channel && !payload().mtwifi_primary);
    step("setup bb",75 << 8);
    assert(!global.job && peer.retry_setup_failed && !peer.status().up);
    call("up","bb");
    run(["setup bb"]);
}
call("reconf","bb");
step("setup bb",77 << 8);
call("reconf","other");
step("setup zzz");
let changing = r.devices.bb;
changing.update({...changing.data,config:{...changing.data.config,channel:"40"}});
step("setup other");
assert(payload().config.channel == "40" && payload().mtwifi_primary == "zzz");
run(["setup bb"]);
changing.update({...changing.data,config:{type:"mtwifi"}});
run(["setup bb"]);
print("ok - queued and executing setups respect the latest config once\\n");

// The owner may be explicitly stopped just before the preflight returns.
call("reconf","bb");
call("down","zzz");
step("setup bb",77 << 8);
run(["teardown zzz"]);
failedPeer();
call("up","zzz");
step("setup zzz");
assert(payload().mtwifi_primary=="zzz");
run(["setup bb"]);
call("reconf","bb");
step("setup bb",77 << 8);
step("setup zzz",75 << 8);
failedPeer();
call("up","zzz");
run(["setup zzz","setup bb"]);
print("ok - plain down or preserved owner failure releases only on fresh setup\\n");

// Cancellation before dispatch must drop the pending job, including a
// granted retry behind another card, and only tear down a previously live BSS.
for (let owner in [true,false]) {
    let name = owner ? "zzz" : "bb";
    for (let cold in [true,false]) {
        if (cold) {
            call("down",name);
            run(["teardown "+name]);
        }
        if (cold && !owner) call("up","bb");
        else call("reconf","bb");
        if (owner) {
            call("reconf","other");
            if (cold) call("up","zzz");
            step("setup bb",77 << 8);
        } else {
            step("setup bb",77 << 8);
            call("reconf","other");
            step("setup zzz");
        }
        call("down",name);
        step("setup other");
        if (!cold) step("teardown "+name);
        assert(!global.job && r.devices[name].state=="down");
        call("up",name);
        step("setup "+name);
        if (owner) step("setup bb");
        assert(!global.job);
    }
}
print("ok - queued setup cancellation for both primary and secondary\\n");

for (let pending in [true, false]) {
    for (let late in [0,79]) {
        let partial = {...data};
        delete partial.zzz;
        if (pending) call("reconf","bb");
        w.config_init({get_all:()=>partial});
        w.config_start();
        if (!pending) assert(payload().mtwifi_removed_slot=="1:1");
        w.config_init({get_all:()=>data});
        w.config_start();
        assert(r.devices.zzz == dev && !dev.delete && dev.autostart);
        if (pending)
            step("setup bb",77 << 8);
        else
            step("teardown zzz",late << 8);
        if (pending || late) {
            assert(!payload().mtwifi_removed_slot && payload().mtwifi_owner_slot=="1:1");
            step("teardown zzz");
        }
        assert(payload().mtwifi_owner_slot=="1:1");
        step("setup zzz");
        if (pending) {
            assert(payload().mtwifi_primary == "zzz");
            step("setup bb");
        }
        assert(!global.job && dev.status().up && !dev.readded);
    }
}
print("ok - same-slot re-add survives pending and already dispatched removal\\n");

// A second update cannot redirect the cleanup to another slot.
let saved_order = readfile("order.json"), moved = json(saved_order);
let saved_card = moved.zzz;
moved.zzz = moved.other;
moved.other = saved_card;
let without_owner = {...data};
delete without_owner.zzz;
w.config_init({get_all:()=>without_owner});
w.config_init({get_all:()=>data});
writefile("order.json",""+moved);
w.config_init({get_all:()=>data});
step("teardown zzz",79 << 8);
assert(payload().mtwifi_owner_slot == "1:1" && dev.slot.card == 1);
step("teardown zzz",256);
assert(!global.job && dev.teardown_failed);
writefile("order.json",saved_order);
w.config_init({get_all:()=>data});
call("up","zzz");
assert(payload().mtwifi_owner_slot == "1:1");
run(["teardown zzz","setup zzz"]);
print("ok - remap cannot retarget same-owner cleanup\\n");

// A handler may have reopened a later slot even if it sends UP before its
// last failing command. No ordinary retries are safe at that point.
call("reconf","bb");
step("setup bb",77 << 8);
dev.notify({args:{command:0}});
step("setup zzz",256);
failedPeer();
assert(!global.job && dev.unwind_failed && dev.teardown_failed);
call("down");
step("teardown other");
step("teardown aa");
step("teardown bb");
assert(payload().mtwifi_unwind);
step("teardown zzz");
print("ok - nonzero exit after CMD_UP preserves checked cleanup\\n");

call("up","zzz");
step("setup zzz");
call("reconf","zzz");
call("down","zzz");
step("setup zzz",75 << 8);
assert(payload().mtwifi_unwind);
run(["teardown zzz"]);
call("up","zzz");
deadline();
assert(!dev.status().pending && !dev.status().up && dev.unwind_failed);
call("down","zzz");
assert(payload().mtwifi_unwind);
run(["teardown zzz"]);
print("ok - cancellation with untouched slots and timeout before UP are guarded\\n");

// Removed devices must retain their physical order until cleanup finishes.
call("up");
run(["setup zzz","setup bb","setup aa","setup other"]);
w.config_init({get_all:()=>({})});
step("teardown other");
step("teardown aa", 256);
assert(!global.job && r.devices.aa.teardown_failed);
call("down","aa");
run(["teardown aa","teardown bb","teardown zzz"]);
assert(!length(r.devices));
print("ok - deletion retains dependencies during pending cleanup\\n");

w.config_init({get_all:()=>data});
w.config_start();
r.devices.zzz.notify({args:{command:4,data:{retry:0}}});
step("setup zzz", 76 << 8);
run(["teardown zzz","setup other"]);
assert(r.devices.bb.state=="down" && r.devices.aa.primary_failed=="zzz");
assert(!r.devices.aa.status().pending && r.devices.aa.retry_setup_failed);
assert(r.devices.zzz.retry_setup_failed);
call("down","zzz");
call("up","zzz");
run(["setup zzz","setup bb","setup aa"]);
print("ok - failed primary defers only its own siblings until hotplug retry\\n");

call("down");
run(["teardown other","teardown aa","teardown bb","teardown zzz"]);
call("up");
r.devices.zzz.notify({args:{command:4,data:{retry:0}}});
step("setup zzz", 76 << 8);
run(["teardown zzz","setup other"]);
failedPeer();
dev = r.devices.zzz;
dev.update({ ...dev.data, config:{...dev.data.config,disabled:true} });
w.config_start();
run(["setup bb","setup aa"]);
assert(r.devices.aa.status().up && r.devices.bb.status().up);
print("ok - disabling an already down primary releases exhausted hotplug peers\\n");
dev.update({ ...dev.data, config:{...dev.data.config,disabled:false} });
run(["setup zzz"]);
call("reconf","bb");
step("setup bb",77 << 8);
dev.notify({args:{command:4,data:{retry:0}}});
step("setup zzz",256);
run(["teardown zzz"]);
failedPeer();
let remaining = { ...data };
delete remaining.zzz;
w.config_init({get_all:()=>remaining});
w.config_start();
assert(!r.devices.zzz && !payload().mtwifi_primary);
run(["setup bb"]);
assert(r.devices.bb.status().up);
print("ok - removal after exhausted setup retries releases the surviving peer\\n");
w.config_init({get_all:()=>data});
w.config_start();
run(["setup zzz"]);

call("down");
run(["teardown other","teardown aa","teardown bb","teardown zzz"]);
w.config_init({get_all:()=>({})});
writefile("order.json","invalid");
w.config_init({get_all:()=>data});
w.config_start();
run(["setup aa","setup other","setup zzz","setup bb"]);
print("ok - unavailable order preserves original handler order\\n");
""")
    subprocess.run([ucode, "-L", ".", "-L", ucode.parent, "test.uc"], cwd=root, check=True)
