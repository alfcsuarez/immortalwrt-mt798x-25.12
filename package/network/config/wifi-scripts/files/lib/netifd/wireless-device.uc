'use strict';
import * as ubus from "ubus";
import * as uloop from "uloop";
import { is_equal } from "./utils.uc";
import { access } from "fs";

const NOTIFY_CMD_UP = 0;
const NOTIFY_CMD_SET_DATA = 1;
const NOTIFY_CMD_PROCESS_ADD = 2;
const NOTIFY_CMD_SET_RETRY = 4;

// netifd.process passes the raw waitpid status from the shell handler.
const MTWIFI_UNTOUCHED = 75 << 8;
const MTWIFI_WAITING_FOR_NETDEV = 76 << 8;
const MTWIFI_NEEDS_PRIMARY = 77 << 8;
const MTWIFI_UNWIND_FAILED = 78 << 8;
const MTWIFI_OWNER_RETURNED = 79 << 8;
const DEFAULT_RETRY = 3;
const DEFAULT_SCRIPT_TIMEOUT = 30 * 1000;

let wdev_cur;
let wdev_handler = {};
let handler_sequence = 0;
let handler_timer;

function wireless_config_done()
{
	ubus.call({
		object: "wpa_supplicant",
		method: "mld_start",
		return: "ignore",
		data: { },
	});

	ubus.call({
		object: "service",
		method: "event",
		return: "ignore",
		data: {
			type: "netifd.wireless.done",
			data: {},
		},
	});
}

function delete_wdev(name)
{
	delete netifd.wireless.devices[name];
	gc();
}

function handle_link(dev, data, up)
{
	let config = data.config;
	let bridge_isolate;
	let ap = false;
	if (dev == data.ifname)
		ap = data.type == "vlan" ||
		     (data.type == "vif" && config.mode == "ap");

	let dev_data = {
		external: 2,
		check_vlan: false,
		isolate: !!config.bridge_isolate,
		wireless: true,
		wireless_ap: ap,
	};

	if (ap && config.multicast_to_unicast != null)
		dev_data.multicast_to_unicast = config.multicast_to_unicast ? 1 : 0;

	if (data.type == "vif" && config.mode == "ap") {
		dev_data.wireless_proxyarp = !!config.proxy_arp;
		dev_data.wireless_isolate = !!config.isolate;
	}

	if (up)
		netifd.device_set(dev, dev_data);

	for (let net in config.network)
		netifd.interface_handle_link({
			name: net,
			ifname: dev,
			vlan: config.network_vlan,
			link_ext: true,
			up,
		});
}

function wdev_config_init(wdev)
{
	let data = wdev.data;
	let config = data.config;
	let interfaces = {};

	let vif_idx = 0;
	for (let vif in data.vif) {
		let vlan_idx = 0, sta_idx = 0;
		let vlans = {}, stas = {};

		if (wdev.disabled_vifs[vif.name])
			continue;
		for (let vlan in vif.vlan) {
			let vlan_name = sprintf("%02d", ++vlan_idx);
			let cur_vlan = vlans[vlan_name] = {
				name: vlan.name,
				config: vlan.config,
			};

			if (wdev.disabled_vifs[vif.name])
				continue;
			for (let net in vlan.config.network)
				if (netifd.interface_get_bridge(net, cur_vlan))
					break;
		}

		for (let sta in vif.sta) {
			let sta_name = sprintf("%02d", ++sta_idx);
			stas[sta_name] = {
				name: sta.name,
				config: sta.config,
			};
		}

		let vif_name = sprintf("%02d", ++vif_idx);
		let iface = interfaces[vif_name] = {
			name: vif.name,
			config: vif.config,
			vlans, stas,
		};

		for (let net in vif.config.network)
			if (netifd.interface_get_bridge(net, iface))
				break;
	}

	let prev = wdev.handler_data;
	if (wdev.data.config.type == "mtwifi" && wdev.state == "up")
		wdev.previous = { state: wdev.state, data: prev, procs: wdev.procs, config: wdev.handler_config };
	wdev.handler_config = {
		config,
		interfaces,
	};

	wdev.handler_data = {};

	if (prev && prev[wdev.name])
		wdev.handler_data[wdev.name] = prev[wdev.name];
}

function wdev_proc_reset(wdev)
{
	if (wdev.proc_timer) {
		wdev.proc_timer.cancel();
		delete wdev.proc_timer;
	}

	wdev.procs = [];
}

function __wdev_proc_check(wdev, proc)
{
	if (netifd.process_check(proc.pid, proc.exe))
		return;

	wdev.dbg(`process ${proc.exe}(${proc.pid}) no longer active`);
	wdev.teardown();
	return true;
}

function wdev_proc_check(wdev)
{
	// A shared WEXT reload stops sibling authenticators before reconf.
	if (wdev.data.config.type == "mtwifi" && (wdev.primary_failed || wdev.wait_primary ||
	    wdev.recovering || wdev_cur?.wdev.data.config.type == "mtwifi"))
		return;
	for (let proc in wdev.procs)
		if (__wdev_proc_check(wdev, proc))
			break;
}

function wdev_proc_add(wdev, data)
{
	if (!data.pid || !data.exe)
		return;

	push(wdev.procs, data);

	if (!wdev.proc_timer)
		wdev.proc_timer = uloop.interval(1000, () => wdev_proc_check(wdev));
}


function restore_previous(wdev, previous)
{
	wdev.state = previous.state;
	wdev.handler_data = previous.data;
	wdev.handler_config = previous.config;
	for (let proc in previous.procs)
		wdev_proc_add(wdev, proc);
}

// Only a dispatched handler needs cancellation and a checked unwind.
// A queued setup has not touched the radio or installed any processes.
function cancel_queued_setup(wdev)
{
	let job = wdev_handler[wdev.name];
	if (job?.op != "setup" || job.wdev != wdev)
		return false;

	delete wdev_handler[wdev.name];
	let previous = wdev.previous;
	delete wdev.previous;
	if (previous)
		restore_previous(wdev, previous);
	wdev.config_change = true;
	return true;
}

// Do not keep an UP snapshot or an indefinite pending result after the
// primary stops making progress. Keep handler_data internally for a later
// ordered shutdown. A configured primary must complete a fresh setup.
function primary_failed(wdev)
{
	if (wdev.data.config.type != "mtwifi" || wdev.slot?.slot != 1)
		return;
	for (let _, peer in netifd.wireless.devices) {
		if (peer.wait_primary != wdev.name && peer.primary_ready != wdev.name &&
		    !(peer.deferred && peer.slot?.card == wdev.slot.card))
			continue;
		// Invalidation can arrive between release and actual dispatch.
		// Drop only a queued retry, never a teardown or a live process.
		if (peer.primary_ready)
			cancel_queued_setup(peer);
		delete peer.wait_primary;
		delete peer.deferred;
		delete peer.primary_ready;
		peer.primary_failed = wdev.name;
		peer.retry_setup_failed = true;
		peer.config_change = true;
	}
}

// A removed or disabled primary cannot send a fresh UP. Only a completed
// teardown (or an already down owner) retires the dependency. Ordinary
// down, retry exhaustion and failed cleanup must keep the barrier.
function release_retired_primary(peer)
{
	if (!peer.primary_failed || !peer.autostart || peer.delete ||
	    peer.data.config.disabled || peer.teardown_failed)
		return false;

	let owner = netifd.wireless.devices[peer.primary_failed];
	if (owner && (!owner.data.config.disabled || owner.state != "down" || owner.teardown_failed))
		return false;

	delete peer.primary_failed;
	// Keep any pre-reload UP snapshot private until a new setup succeeds.
	peer.recovering = true;
	return true;
}

function finish_retirement(wdev)
{
	if (wdev.delete)
		delete_wdev(wdev.data.name);
	if (wdev.data.config.type == "mtwifi" && (wdev.delete || wdev.data.config.disabled)) {
		for (let _, peer in netifd.wireless.devices)
			if (peer.primary_failed == wdev.name && release_retired_primary(peer))
				peer.update();
	}
}

function wdev_teardown_cb(wdev, status, removed)
{
	delete wdev.cleanup_retrying;
	if (status == MTWIFI_OWNER_RETURNED && removed && wdev.readded && !wdev.delete) {
		// Old removal found the same UCI owner back on this slot. Retry
		// once as an owner-checked teardown, never as a slot removal.
		wdev.teardown_failed = true;
		return wdev.teardown();
	}
	if (wdev.data.config.type == "mtwifi" && status) {
		wdev.teardown_failed = true;
		wdev.retry_setup_failed = true;
		primary_failed(wdev);
		netifd.log(netifd.L_NOTICE, `wireless: ${wdev.name}: teardown failed, cleanup required\n`);
		return;
	}
	for (let section, data in wdev.handler_data) {
		if (data.ifname)
			handle_link(data.ifname, data, false);
	}

	delete wdev.teardown_failed;
	delete wdev.recovering;
	delete wdev.unwind_failed;
	wdev.handler_data = {};
	wdev.state = "down";
	if (wdev.data.config.type == "mtwifi" && wdev.config_change)
		wdev_config_init(wdev);

	finish_retirement(wdev);
	if (!wdev.delete)
		wdev.setup();
}

function run_handler_cb(job, status)
{
	if (wdev_cur != job)
		return;

	job.wdev.dbg("complete " + job.op);
	job.timeout?.cancel();
	wdev_cur = null;
	handler_timer.set(1);
	// A killed wrapper can have a child still inside the shared driver
	// operation under fd 9. We have no proof that later slots were undone.
	if (job.timed_out)
		status = 1 << 8;
	if (job.wdev.data.config.type == "mtwifi" && (job.timed_out || (status & 127))) {
		if (job.op == "setup")
			status = MTWIFI_UNWIND_FAILED;
		else
			job.wdev.unwind_failed = true;
	}
	job.cb(job.wdev, status, job.op == "setup" ? job.primary_at_start : job.removed,
	       job.data != job.wdev.data);
}

function run_handler_timeout(job)
{
	if (wdev_cur != job)
		return;
	job.timed_out = true;
	job.task.cancel();
	run_handler_cb(job, 1);
}

// A quick down/up queues setups in teardown completion order. Select
// within the first eligible card, keeping the global handler serialized.
function next_handler()
{
	let devices = netifd.wireless.devices;
	let failed = filter(keys(devices), name => devices[name].teardown_failed);
	let names = sort(keys(wdev_handler), (a, b) => wdev_handler[a].sequence - wdev_handler[b].sequence);
	let selected, rank, card;
	for (let name in names) {
		let job = wdev_handler[name];
		let slot = job.wdev.data.config.type == "mtwifi" ? job.wdev.slot : null;
		let down = job.op == "teardown";
		// Setup may unload the shared module. Never run a lower slot's
		// teardown past a failed secondary on that physical card.
		if (job.wdev.data.config.type == "mtwifi" && length(failed)) {
			if (!down || (slot && length(filter(failed, peer =>
				devices[peer].slot?.card == slot.card && devices[peer].slot.slot > slot.slot))))
				continue;
		}
		if (!slot) {
			if (!selected) return name;
			continue;
		}
		if (selected && card != slot.card)
			continue;
		let priority = down ? -slot.slot : slot.slot;
		if (!selected || priority < rank) {
			selected = name;
			rank = priority;
			card = slot.card;
		}
	}
	return selected;
}

// If a primary is waiting for its PCI netdevice, defer fresh sibling
// starts without keeping netifd's global handler queue busy. Already live
// siblings and ordinary config errors retain their normal fallback.
function defer_for_hotplug(wdev)
{
	let slot = wdev.slot;
	if (!slot || slot.slot == 1 || wdev.previous?.state != "down" || wdev.cancel_setup)
		return false;

	for (let _, peer in netifd.wireless.devices) {
		if (peer.slot?.card != slot.card || peer.slot.slot != 1 ||
		    !peer.waiting_for_netdev || !peer.autostart || peer.data.config.disabled)
			continue;

		wdev.state = "down";
		delete wdev.previous;
		wdev.deferred = true;
		if (peer.retry_setup_failed || peer.teardown_failed)
			primary_failed(peer);
		return true;
	}
	return false;
}

function primary_for(wdev)
{
	let slot = wdev.slot;
	if (!slot || slot.slot == 1)
		return null;

	for (let _, owner in netifd.wireless.devices)
		if (owner.slot?.card == slot.card && owner.slot.slot == 1 &&
		    owner.data.config.type == "mtwifi")
			return owner;
	return null;
}

function run_next_handler()
{
	while (!wdev_cur && length(wdev_handler)) {
		let name = next_handler();
		if (!name)
			break;
		let job = wdev_cur = wdev_handler[name];
		delete wdev_handler[name];

		let wdev = job.wdev;
		if (job.op == "setup" && defer_for_hotplug(wdev)) {
			wdev_cur = null;
			continue;
		}
		wdev.dbg("run " + job.op);
		if (wdev.data.config.type == "mtwifi") {
			// Hand off dependencies at dispatch, not enqueue. A primary
			// handler may have been queued before a sibling yielded.
			if (job.op == "setup" && wdev.config_change) {
				wdev_config_init(wdev);
				delete wdev.config_change;
			}
			job.data = wdev.data;
			let config = wdev.handler_config;
			delete config.mtwifi_waiters;
			delete config.mtwifi_primary;
			delete config.mtwifi_unwind;
			delete config.mtwifi_removed_slot;
			delete config.mtwifi_owner_slot;
			if (job.op == "teardown" && wdev.delete && wdev.slot) {
				job.removed = true;
				config.mtwifi_removed_slot = sprintf("%d:%d", wdev.slot.card, wdev.slot.slot);
			} else if (wdev.readded && wdev.slot)
				config.mtwifi_owner_slot = sprintf("%d:%d", wdev.slot.card, wdev.slot.slot);
			if (job.op == "teardown" && wdev.unwind_failed)
				config.mtwifi_unwind = true;
			if (job.op == "setup" && wdev.slot?.slot == 1) {
				let waiters = {};
				for (let name, peer in netifd.wireless.devices)
					if ((peer.wait_primary == wdev.name || peer.primary_failed == wdev.name) &&
					    peer.slot?.card == wdev.slot.card)
						waiters[name] = true;
				if (length(waiters))
					config.mtwifi_waiters = waiters;
			}
			if (job.op == "setup" && wdev.slot?.slot > 1) {
				let owner = primary_for(wdev);
				if (owner && !owner.delete && !owner.data.config.disabled)
					job.primary_at_start = owner.name;
			}
			if (job.op == "setup" && wdev.primary_ready) {
				config.mtwifi_primary = wdev.primary_ready;
				delete wdev.primary_ready;
			}
		}
		wdev.handler_config.data = wdev.handler_data[wdev.name] ?? {};
		job.task = netifd.process({
			cb: (status) => run_handler_cb(job, status),
			dir: netifd.wireless.path,
			argv: [ './' + wdev.script, wdev.data.config.type, job.op, wdev.name, "" + wdev.handler_config ],
			log_prefix: wdev.name,
		});
		if (job.task)
			job.timeout = uloop.timer(DEFAULT_SCRIPT_TIMEOUT, () => run_handler_timeout(job));
		else
			run_handler_cb(job, 1 << 8);
	}

	if (!wdev_cur && !length(wdev_handler))
		wireless_config_done();
}

function run_handler(wdev, op, cb)
{
	wdev.dbg("queue " + op);
	wdev_handler[wdev.name] = {
		op, wdev, cb,
		sequence: ++handler_sequence
	};

	run_next_handler();
}

// The Lua preflight runs before ifdown and DAT publication. Keep the
// existing handler intact during deferral. No sleeping in a callback or
// while holding mtwifi.lock. Never request the primary twice per attempt.
function defer_for_primary(wdev, previous_owner, retry)
{
	let owner = primary_for(wdev);
	// The owner may have been retired before this preflight returned.
	// Record a cleanup dependency even for a previous UP snapshot. Only
	// an attempt started with an enabled owner can take this retry.
	if (previous_owner && (!owner || !owner.autostart || owner.delete ||
	    owner.data.config.disabled || owner.teardown_failed)) {
		wdev.primary_failed = previous_owner;
		wdev.retry_setup_failed = wdev.config_change = true;
		if (release_retired_primary(wdev))
			wdev.update();
		return true;
	}
	if (retry || !owner || !owner.autostart || owner.data.config.disabled || owner.delete || owner.teardown_failed)
		return false;

	wdev.wait_primary = owner.name;
	if (owner.waiting_for_netdev && owner.retry_setup_failed)
		primary_failed(owner);
	else if (owner.state == "up")
		owner.update();
	else if (owner.state == "down" && !owner.waiting_for_netdev)
		owner.start();
	return true;
}

function primary_done(wdev)
{
	for (let _, peer in netifd.wireless.devices) {
		if (peer.slot?.card != wdev.slot.card || !peer.autostart || peer.delete || peer.data.config.disabled)
			continue;
		if (peer.wait_primary == wdev.name || peer.primary_failed == wdev.name) {
			delete peer.wait_primary;
			delete peer.primary_failed;
			// The owner may have stopped this waiter. Only a fresh UP counts.
			peer.recovering = true;
			peer.primary_ready = wdev.name;
			peer.update();
		} else if (peer.deferred)
			peer.start();
	}
}

function wdev_setup_cb(wdev, status, previous_owner, changed)
{
	let previous = wdev.previous;
	delete wdev.previous;
	if (wdev.data.config.type == "mtwifi" &&
	    (status == MTWIFI_UNWIND_FAILED || (status && wdev.state == "up"))) {
		// The target was touched and is not known to be up. Preserve its
		// cleanup dependency even on cancel, removal and quick down/up.
		if (previous?.state == "up")
			wdev.handler_data = previous.data;
		wdev.state = "teardown";
		wdev.teardown_failed = wdev.retry_setup_failed = wdev.unwind_failed = true;
		primary_failed(wdev);
		netifd.log(netifd.L_NOTICE, `wireless: ${wdev.name}: sibling still active, ordered cleanup required\n`);
		return;
	}
	if (!status && wdev.state == "up")
		delete wdev.readded;
	if (wdev.data.config.type == "mtwifi" && wdev.slot?.slot == 1) {
		wdev.waiting_for_netdev = status == MTWIFI_WAITING_FOR_NETDEV;
		if (!status && wdev.state == "up" && wdev.autostart && !wdev.data.config.disabled &&
		    !wdev.config_change && !wdev.cancel_setup)
			primary_done(wdev);
	}
	if (wdev.data.config.type == "mtwifi" &&
	    (status == MTWIFI_UNTOUCHED || status == MTWIFI_NEEDS_PRIMARY) &&
	    previous && !wdev.cancel_setup && wdev.autostart) {
		let retry = !!wdev.handler_config.mtwifi_primary;
		restore_previous(wdev, previous);
		if (status == MTWIFI_NEEDS_PRIMARY && defer_for_primary(wdev, previous_owner, retry))
			return;
		// The failure belongs to the dispatched generation only.
		if (changed && !wdev.delete && !wdev.data.config.disabled)
			return wdev.update();
		wdev.retry_setup_failed = true;
		primary_failed(wdev);
		netifd.log(netifd.L_NOTICE, `wireless: ${wdev.name}: unable to restart safely, preserving radio\n`);
		return;
	}
	if (wdev.data.config.type == "mtwifi" &&
	    (wdev.cancel_setup || !wdev.autostart)) {
		// An untouched preflight does not certify that later slots are down.
		if (status == MTWIFI_UNTOUCHED || status == MTWIFI_NEEDS_PRIMARY)
			wdev.unwind_failed = true;
		wdev.teardown();
		return;
	}
	if (wdev.state != "setup") {
		if (wdev.state == "up" && wdev.config_change) {
			wdev_config_init(wdev);
			wdev.setup();
		}
		return;
	}

	if (wdev.retry > 0)
		wdev.retry--;
	else {
		wdev.retry_setup_failed = true;
		primary_failed(wdev);
	}

	wdev.teardown();
}

function setup()
{
	if (this.state != "up" && this.state != "down")
		return;

	this.dbg("setup, state=" + this.state);
	if (!this.autostart || this.retry_setup_failed || this.wait_primary ||
	    (this.data.config.type == "mtwifi" && this.data.config.disabled))
		return;

	if (this.data.config.type == "mtwifi")
		this.previous ??= { state: this.state, data: this.handler_data, procs: this.procs, config: this.handler_config };
	wdev_proc_reset(this);
	delete this.config_change;
	delete this.deferred;
	this.state = "setup";
	run_handler(this, "setup", wdev_setup_cb);
}

function teardown()
{
	delete this.previous;
	delete this.cancel_setup;

	this.dbg("teardown, state=" + this.state);
	if (this.cleanup_retrying || (this.state == "teardown" && !this.teardown_failed) || this.state == "down")
		return;

	if (this.teardown_failed) this.cleanup_retrying = true;
	wdev_proc_reset(this);
	this.state = "teardown";
	run_handler(this, "teardown", wdev_teardown_cb);
}

function wdev_update_disabled_vifs(wdev)
{
	let cache = wdev.ifindex_cache;
	let prev_disabled = wdev.disabled_vifs;
	let disabled = wdev.disabled_vifs = {};
	let changed;

	let vifs = [];
	for (let vif in wdev.data.vif)
		push(vifs, vif, ...vif.vlan);

	for (let vif in vifs) {
		let enabled, ifindex;

		for (let net in vif.config.network) {
			let state = netifd.interface_get_enabled(net);
			if (!state)
				continue;

			if (state.enabled)
				enabled = true;
			else if (enabled == null)
				enabled = false;
			if (state.ifindex)
				ifindex = state.ifindex;
		}

		let name = vif.name;
		if (enabled == false)
			disabled[name] = true;
		else if (ifindex != cache[name])
			changed = true;

		if (ifindex)
			cache[name] = ifindex;
		else
			delete cache[name];
	}

	if (changed || !is_equal(prev_disabled, disabled))
		wdev.config_change = true;

	return wdev.config_change;
}

function wdev_reset(wdev)
{
	wdev.retry = DEFAULT_RETRY;
	delete wdev.retry_setup_failed;
}

function update(data)
{
	if (data && this.delete && this.data.config.type == "mtwifi") {
		// update_config has matched the physical slot. The Lua action
		// checks the live owner again under the radio lock.
		this.readded = true;
		this.autostart = true;
	} else if (is_equal(this.data, data))
		return;

	if (data) {
		this.data = data;
		delete this.delete;
		if (data.config.type == "mtwifi" && data.config.disabled) {
			this.config_change = true;
			let autostart = this.autostart;
			this.stop();
			this.autostart = autostart;
			return;
		}
		this.ifindex_cache = {};
	}

	if (this.primary_failed && !release_retired_primary(this)) {
		this.config_change = true;
		return;
	}
	wdev_reset(this);
	this.config_change = true;
	if (this.teardown_failed) return this.teardown();
	this.check();
}

function start()
{
	if (this.delete)
		return;

	this.dbg("start, state=" + this.state);
	this.autostart = true;
	if (this.data.config.type == "mtwifi" && this.data.config.disabled)
		return;
	if (this.primary_failed && !release_retired_primary(this))
		return;
	if (this.state == "up" && !this.wait_primary &&
	    (this.recovering || (this.data.config.type == "mtwifi" &&
	     this.retry_setup_failed && this.slot?.slot == 1)))
		return this.update();

	wdev_reset(this);
	if (this.teardown_failed) return this.teardown();

	if (this.state != "down" || this.wait_primary)
		return;

	if (wdev_update_disabled_vifs(this))
		wdev_config_init(this);
	this.setup();
}


function retry_setup()
{
	if (this.delete)
		return;

	if (release_retired_primary(this) || (this.recovering && this.state == "up" && this.autostart))
		return this.start();
	if (this.wait_primary || this.primary_failed) {
		let owner = netifd.wireless.devices[this.wait_primary ?? this.primary_failed];
		if (owner?.state == "down" && owner.autostart && !owner.delete && !owner.data.config.disabled)
			owner.start();
		return;
	}
	if (this.state != "down" || !this.autostart)
		return;

	this.start();
}


function stop()
{
	this.dbg("stop, state=" + this.state);
	this.autostart = false;
	primary_failed(this);
	delete this.primary_failed;
	delete this.deferred;
	delete this.wait_primary;
	delete this.primary_ready;
	if (this.data.config.type == "mtwifi" && cancel_queued_setup(this) && this.state == "down") {
		delete this.recovering;
		finish_retirement(this);
		return;
	}
	if (this.teardown_failed) return this.teardown();

	switch (this.state) {
	case "setup":
		this.cancel_setup = true;
		break;
	case "up":
		this.teardown();
		break;
	}
}

function check()
{
	if (!wdev_update_disabled_vifs(this))
		return;

	if (this.data.config.type == "mtwifi" && (this.primary_failed || this.wait_primary ||
	    this.state == "setup" || this.state == "teardown" || wdev_cur?.wdev == this))
		return;
	wdev_config_init(this);
	this.setup();
}

function wdev_mark_up(wdev)
{
	wdev.dbg("mark up, state=" + wdev.state);
	if (wdev.state != "setup")
		return;

	if (wdev.data.config.type == "mtwifi" && (wdev.cancel_setup || !wdev.autostart ||
	    wdev_cur?.wdev != wdev || wdev_cur.op != "setup"))
		return ubus.STATUS_INVALID_ARGUMENT;

	for (let section, data in wdev.handler_data) {
		if (data.ifname)
			handle_link(data.ifname, data, true);
	}
	delete wdev.recovering;
	wdev.state = "up";

	return 0;
}

function wdev_set_data(wdev, vif, vlan, data)
{
	let config = wdev.handler_config;
	let cur = { name: wdev.name };
	let cur_type = "device";
	if (!config)
		return ubus.STATUS_INVALID_ARGUMENT;

	if (vif) {
		cur = vif = config.interfaces[vif];
		if (!vif)
			return ubus.STATUS_NOT_FOUND;
		cur_type = "vif";
	}

	if (vlan) {
		if (!vif)
			return ubus.STATUS_INVALID_ARGUMENT;

		cur = vlan = vif.vlans[vlan];
		if (!vlan)
			return ubus.STATUS_NOT_FOUND;

		cur_type = "vlan";
	}

	let key = cur.name;
	if (cur_type == "vlan")
		key = vif.name + "/" + vlan.name;

	wdev.handler_data[key] = {
		...cur,
		...data,
		type: cur_type,
		config: cur.config,
	};

	return 0;
}

function notify(req)
{
	let vif = req.args.interface;
	let vlan = req.args.vlan;
	let data = req.args.data;

	switch (req.args.command) {
	case NOTIFY_CMD_UP:
		if (vif || vlan || this.state != "setup")
			return ubus.STATUS_INVALID_ARGUMENT;

		return wdev_mark_up(this);
	case NOTIFY_CMD_SET_DATA:
		return wdev_set_data(this, vif, vlan, data);
	case NOTIFY_CMD_PROCESS_ADD:
		if (this.state != "setup" && this.state != "up")
			return 0;

		wdev_proc_add(this, data);
		return 0;
	case NOTIFY_CMD_SET_RETRY:
		if (data.retry != null)
			this.retry = data.retry;
		else
			this.retry = DEFAULT_RETRY;
		return 0;
	default:
		return ubus.STATUS_INVALID_ARGUMENT;
	}
}

function hotplug(name, add)
{
	if (add && this.data.config.type == "mtwifi" &&
	    (this.state != "up" || !this.autostart || this.primary_failed || this.wait_primary || this.recovering))
		return;
	let dev = name;
	let m = match(name, /(.+)\.sta.+/);
	if (m)
		name = m[1];

	for (let section, data in this.handler_data) {
		if (data.ifname != name ||
		    data.type != "vif" && data.type != "vlan")
			continue;

		handle_link(dev, data, add);
	}
}

function get_status_data(wdev, vif, parent_vif)
{
	let key = vif.name;
	if (parent_vif)
		key = parent_vif.name + "/" + vif.name;

	let hdata = wdev.handler_data[key];
	let data = {
		section: vif.name,
		config: vif.config
	};
	if (hdata && hdata.ifname && !wdev.wait_primary && !wdev.primary_failed && !wdev.recovering && !wdev.teardown_failed)
		data.ifname = hdata.ifname;
	return data;
}

function get_status_vlans(wdev, vif)
{
	let vlans = [];
	for (let vlan in vif.vlan)
		push(vlans, get_status_data(wdev, vlan, vif));
	return vlans;
}

function get_status_stations(wdev, vif)
{
	let vlans = [];
	for (let vlan in vif.sta)
		push(vlans, get_status_data(wdev, vlan));
	return vlans;
}

function status()
{
	let interfaces = [];
	for (let vif in this.data.vif) {
		let vlans = get_status_vlans(this, vif);
		let stations = get_status_stations(this, vif);
		let data = get_status_data(this, vif);
		push(interfaces, {
			...data,
			vlans, stations
		});
	}
	return {
		up: this.state == "up" && !this.wait_primary && !this.primary_failed && !this.recovering,
		pending: !!this.wait_primary || !!this.deferred || this.state == "setup" || (this.state == "teardown" && !this.teardown_failed),
		teardown_failed: !!this.teardown_failed,
		autostart: this.autostart,
		disabled: !!this.data.config.disabled,
		retry_setup_failed: !!this.retry_setup_failed,
		config: this.data.config,
		interfaces
	};
}

function destroy()
{
	this.dbg("destroy");
	this.autostart = false;
	this.delete = true;
	delete this.readded;
	primary_failed(this);
	if (this.state != "down") {
		this.stop();
		return;
	}

	delete_wdev(this.data.name);
}

function dbg(msg)
{
	netifd.log(netifd.L_DEBUG, `wireless: ${this.name}: ${msg}\n`);
}

const wdev_proto = {
	update,
	destroy,
	retry_setup,
	start,
	stop,
	setup,
	status,
	teardown,
	check,
	notify,
	hotplug,
	dbg,
};

export function new(data, script, driver)
{
	let wdev = {
		name: data.name,
		script, data,
		procs: [],
		vifs: {},
		disabled_vifs: {},
		ifindex_cache: {},

		autostart: true,
		state: "down",
	};
	wdev_update_disabled_vifs(wdev);
	wdev_config_init(wdev);
	handler_timer = uloop.timer(1, run_next_handler);
	return proto(wdev, wdev_proto);
};
