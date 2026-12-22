// SPDX-License-Identifier: GPL-2.0-only
/*
 * Isolated ARM64 virt test only. Build into a disposable kernel with
 * NF_HNAT_CT_SOURCES=y. No board driver, network interface or MIB needed.
 * Never include this initcall in a firmware build.
 */
#include <linux/completion.h>
#include <linux/kthread.h>
#include <linux/of.h>
#include <linux/sched.h>
#include <net/netfilter/nf_conntrack_acct.h>
#include <net/netfilter/nf_conntrack_zones.h>

#define ROUNDS 50000
#define UNIT_BYTES 128

enum role { GENERIC, SKB, LEGACY, VERIFIED, RESET, SNAPSHOT, WORKERS };
struct ct_trial {
	struct nf_conn *ct;
	struct nf_conn_acct *acct;
	struct completion start;
	struct completion done[WORKERS];
	atomic_t errors;
	bool producer;
	u32 intermediate;
	u32 nonempty;
};

struct ct_worker {
	struct ct_trial *trial;
	enum role role;
};

static bool consistent(struct ct_trial *t, u64 *prev, bool final)
{
	struct nf_ct_sources src;
	u64 p[2], b[2], tagged, unknown;
	int d;

	nf_ct_source_snapshot(t->acct, p, b, &src);
	if (src.invalid)
		return false;
	for (d = 0; d < 2; d++) {
		tagged = src.sw[d] + src.ppe[d];
		if (b[d] != p[d] * UNIT_BYTES || b[d] < prev[d] ||
		    tagged > b[d] || (!t->producer && tagged))
			return false;
		prev[d] = b[d];
		unknown = b[d] - tagged;
		if (final && (p[d] != 2 * ROUNDS ||
		    src.sw[d] != (t->producer ? ROUNDS / 2 * UNIT_BYTES : 0) ||
		    src.ppe[d] != src.sw[d] ||
		    unknown != (t->producer ? ROUNDS : 2 * ROUNDS) * UNIT_BYTES))
			return false;
	}
	return true;
}

static int exercise(void *arg)
{
	struct ct_worker *worker = arg;
	struct ct_trial *t = worker->trial;
	enum role role = worker->role;
	u64 prev[2] = {}, p, b;
	int i, d;

	wait_for_completion(&t->start);
	for (i = 0; i < ROUNDS; ++i) {
		d = i & 1;
		switch (role) {
		case GENERIC:
			nf_ct_acct_add(t->ct, d, 1, UNIT_BYTES);
			break;
		case SKB:
			/* Refresh already excluded synthetic skbs. */
			nf_ct_sw_update(t->ct, d, UNIT_BYTES, NULL);
			break;
		case LEGACY:
			nf_ct_credit_bytes(t->acct, d, 1, UNIT_BYTES, NF_CT_OTHER);
			break;
		case VERIFIED:
			nf_ct_credit_bytes(t->acct, d, 1, UNIT_BYTES,
					   t->producer ? NF_CT_PPE : NF_CT_OTHER);
			break;
		case RESET:
			nf_ct_acct_read_reset(t->acct, d, &p, &b);
			if (p)
				t->nonempty++;
			if (b != p * UNIT_BYTES)
				atomic_inc(&t->errors);
			break;
		case SNAPSHOT:
			if (!consistent(t, prev, false))
				atomic_inc(&t->errors);
			else if (prev[0] + prev[1] &&
				 prev[0] + prev[1] < 4 * ROUNDS * UNIT_BYTES)
				t->intermediate++;
			break;
		default:
			break;
		}
		if (!(i & 127))
			cond_resched();
	}
	kthread_complete_and_exit(&t->done[role], 0);
}

static int __init run_trial(bool producer)
{
	struct nf_conntrack_tuple orig = {}, reply = {};
	struct ct_trial trial = { .producer = producer };
	struct ct_worker workers[WORKERS];
	struct task_struct *task;
	u64 prev[2] = {};
	int i, ret = -ENOMEM;

	orig.src.l3num = reply.src.l3num = NFPROTO_IPV4;
	orig.dst.protonum = reply.dst.protonum = IPPROTO_UDP;
	reply.dst.dir = IP_CT_DIR_REPLY;
	trial.ct = nf_conntrack_alloc(&init_net, &nf_ct_zone_dflt, &orig, &reply,
				       GFP_KERNEL);
	if (IS_ERR(trial.ct))
		return PTR_ERR(trial.ct);
	trial.acct = nf_ct_acct_ext_add(trial.ct, GFP_KERNEL);
	if (!trial.acct || !trial.acct->total)
		goto out;
	if (producer)
		nf_hnat_packet_accounting_enable();
	init_completion(&trial.start);
	for (i = 0; i < WORKERS; ++i) {
		init_completion(&trial.done[i]);
		workers[i].trial = &trial;
		workers[i].role = i;
		task = kthread_create(exercise, &workers[i], "ct-credit-%d", i);
		if (IS_ERR(task))
			break;
		kthread_bind(task, cpumask_local_spread(i, NUMA_NO_NODE));
		wake_up_process(task);
	}
	complete_all(&trial.start);
	ret = i == WORKERS ? 0 : -ENOMEM;
	while (i)
		wait_for_completion(&trial.done[--i]);
	if (!consistent(&trial, prev, true) || atomic_read(&trial.errors) ||
	    !trial.intermediate || !trial.nonempty)
		ret = -EINVAL;
	if (producer)
		nf_hnat_packet_accounting_disable();
	if (!ret)
		pr_info("CT_SMP PASS producer=%d CPUs=%u credits=%d resets=%d snapshots=%d bytes=%llu/%llu unknown_each=%d mid=%u nonempty=%u\n",
			producer, num_online_cpus(), ROUNDS * 4, ROUNDS, ROUNDS,
			prev[0], prev[1], ROUNDS * UNIT_BYTES * (producer ? 1 : 2),
			trial.intermediate, trial.nonempty);
out:
	nf_conntrack_free(trial.ct);
	return ret;
}

static int __init ct_sources_smp(void)
{
	bool enabled = nf_ct_acct_enabled(&init_net);
	int ret;

	if (!of_machine_is_compatible("linux,dummy-virt"))
		return -ENODEV;
	if (num_online_cpus() < 2 || nf_hnat_packet_accounting_active())
		return -EINVAL;
	nf_ct_set_acct(&init_net, true);
	ret = run_trial(false);
	if (!ret)
		ret = run_trial(true);
	nf_ct_set_acct(&init_net, enabled);
	if (ret)
		pr_err("CT_SMP FAIL %d\n", ret);
	return ret;
}
late_initcall(ct_sources_smp);
