#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Compile r61 TRM/mailbox, host ioctl and CX0 C together. In-memory I/O only."""
from pathlib import Path
import runpy
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]


def model(root):
    fixture = runpy.run_path(str(root/'tests/account_receipt.py'))
    cut = fixture['section']
    src = root/'src'
    mailbox = (src/'mbox.c').read_text()
    header = (src/'inc/npu/mbox.h').read_text()
    host = (src/'mirror.c').read_text()
    trm = (src/'trm.c').read_text()
    # Retain the original cache/clock and private-user-copy adapter.
    code = fixture['model'](root)
    begin = code.index('static int mirror_core, calls;')
    end = code.index('static bool available(void)',begin)
    pre = code[:begin].replace('typedef uint64_t u64;', 'typedef unsigned long long u64;')
    pre = pre.replace('#define record_cycles(c) assert((c) == 90)', '')
    pre = pre.replace('static u32 sequence, clock_hz = 100000000, rx_cx_batches, rx_active_generation;',
                      'static u32 sequence, rx_cx_batches, rx_active_generation;')
    return '\n'.join([
        pre, SUPPORT, '#include "npu/mbox_id.h"',
        cut((src/'inc/npu/npu.h').read_text(),'enum core_id {','#endif'),
        cut(header,'/* mbox device macros */','int mbox_send_msg_no_wait_irq('),
        cut(mailbox, '#define MBOX_SEND_TIMEOUT', 'static inline void mbox_write'),
        cut(host,'static struct mailbox_dev mirror_core', 'static bool available(void);'),
        cut(mailbox,'static int mbox_get_send_reg', 'static void mbox_post_send'),
        DEVICE,
        cut(mailbox,'static void mbox_post_send','\nint mbox_send_msg_no_wait_irq('),
        cut(mailbox,'int mbox_send_msg(', 'EXPORT_SYMBOL(mbox_send_msg);'),
        cut((src/'inc/npu/trm.h').read_text(),'enum trm_cmd_type {','enum trm_config_flag'),
        cut(trm,'struct npu_runtime_monitor {','};')+'};',
        cut(trm,'static struct npu_runtime_monitor trm =','static struct trm_hw_config'),
        cut(trm,'struct trm_cpu_utilization_result {','int mtk_trm_dump('),
        cut((src/'trm-fs.c').read_text(),'static int cpu_utilization_report(', 'static int cpu_utilization_show('),
        code[end:], ADAPTER])


SUPPORT = r"""
#include <stdarg.h>
struct list_head { void *link[2]; };
struct seq_file { char buf[4096]; unsigned len; };
static int __attribute__((format(printf,2,3))) seq_printf(struct seq_file *s, const char *fmt, ...) {
    va_list ap;
    va_start(ap, fmt);
    int n=vsnprintf(s->buf+s->len, sizeof(s->buf)-s->len, fmt, ap);
    va_end(ap);
    assert(n>=0 && s->len+n<sizeof(s->buf));
    s->len+=n;
    return n;
}
#define seq_puts(s,v) seq_printf((s),"%s",(v))
typedef u64 ktime_t;
typedef int spinlock_t;
#define NPU_NOTICE(...) ((void)0)
#define dev_warn_ratelimited(...) ((void)0)
#define NSEC_PER_SEC 1000000000ULL
#define READ_ONCE(x) (x)
#define div_u64(a,b) ((a)/(b))
#define div64_u64(a,b) ((a)/(b))
#define mul_u64_u32_div(a,b,c) (((__uint128_t)(a)*(b))/(c))
#define max(a,b) ((a)>(b)?(a):(b))
#define max_t(t,a,b) max((t)(a),(t)(b))
#define clamp_t(t,a,b,c) ((a)>(c)?(c):max((t)(a),(t)(b)))
#define ktime_get() now_ns
#define ktime_sub(a,b) ((a)-(b))
#define ktime_to_ms(a) ((a)/NSEC_PER_MSEC)
#define ktime_to_us(a) ((a)/1000)
#define cpu_relax() (now_ns+=100000)
#define DEFINE_SPINLOCK(x) int x
#define spin_lock_irqsave(p,f) do { assert(!*(p)); *(p)=1; (f)=1; } while (0)
#define spin_unlock_irqrestore(p,f) do { assert(*(p) && (f)==1); *(p)=0; } while (0)
#define mutex_lock(m) do { assert(!locked); locked=true; } while (0)
static int calls;
static void *rx_owner;
_Static_assert(DPDK_ACCOUNT==0xc8445274U, "expected ABI");
"""

DEVICE = r"""
/* Map the actual vendor selectors to five independent test slots.
 * Sending touches an array only. The simulated remote end has no DMA. */
static struct endpoint {
    u32 cmd, word[5], idle, period;
} ep[CORE_NPU_NUM];
static int writes, stopped, trm_calls, negotiate_calls;
static struct endpoint *resolve(u32 reg, int *index, int *core) {
    for (int id=0; id<CORE_NPU_NUM; ++id) {
        struct mailbox_dev dev={ .core=id };
        struct mailbox_reg port;
        assert(!mbox_get_send_reg(&dev,&port));
        if (reg==port.cmd_set_reg) *index=-1;
        else if (reg>=port.msg_reg && reg<=port.msg_reg+16 && !(reg&3))
            *index=(reg-port.msg_reg)/4;
        else continue;
        assert(mbox.core[MBOX_SEND][id].lock);
        *core=id;
        return &ep[id];
    }
    abort();
}
static u32 mbox_read(u32 reg) {
    int n,id;
    struct endpoint *e=resolve(reg,&n,&id);
    return n<0?e->cmd:e->word[n];
}
static void mbox_write(u32 reg,u32 value) {
    int n,id;
    struct endpoint *e=resolve(reg,&n,&id);
    assert(!e->cmd && !stopped);
    ++writes;
    if (n>=0) { e->word[n]=value; return; }
    u32 *w=e->word+1;
    assert(value==BIT(e->word[0]));
    e->cmd=value;
    now_ns+=40000;
    if (e->word[0]==3) {
        assert(!locked && w[0]==1 && !w[1] && !w[2] && !w[3]);
        ++trm_calls;
        w[0]=e->idle; w[1]=e->period;
    } else {
        assert(id==0 && e->word[0]==1 && locked && w[0]==MIRROR_MAGIC);
        bool data=w[1]!=0;
        if (data) { ++calls; assert(w[3]==ACCOUNT_TAG); }
        else { ++negotiate_calls; assert(w[3]==MIRROR_COOKIE); }
        if (data && corrupt==-5) { stopped=1; return; }
        assert(mirror_net(npu.base+MIRROR_OFFSET,w));
        if (data) {
            if (corrupt==-2) w[1]^=1;
            if (corrupt==-3) w[2]--;
            if (corrupt==-4) w[3]=FLOW_TAG;
            if (corrupt==-6) w[0]=~MIRROR_MAGIC;
            if (corrupt==-7) writel(0,npu.base+MIRROR_OFFSET+4092);
        } else if (corrupt==-8) w[3]=0;
    }
    e->cmd=0;
}
"""

ADAPTER = r"""
static struct seq_file s;
void init_transport(int error) {
    reset_model(error);
    memset(&mbox,0,sizeof(mbox));
    memset(ep,0,sizeof(ep));
    memset(slots,0,sizeof(slots));
    memset(mail_health,0,sizeof(mail_health));
    now_ns=10*NSEC_PER_SEC;
    started_ns=now_ns-NSEC_PER_SEC;
    clock_hz=100000000;
    writes=stopped=trm_calls=negotiate_calls=0;
    mbox.irq_enabled=error!=-10;
    sequence=0xfffffffe;
    for (int i=0;i<CORE_NPU_NUM;++i) {
        ep[i].period=100000;
        ep[i].idle=100000-(u32)i;
    }
    if (error==-9) { ep[0].cmd=BIT(2); ep[0].word[3]=123; }
}
const char *snapshot(int part) {
    int rc=0;
    memset(&s,0,sizeof(s));
    if (part==0) mtk_npu_mbox_health_show(&s);
    else if (part==1) rc=cpu_utilization_report(&s,true);
    else rc=load_show(&s,NULL);
    return rc?NULL:s.buf;
}
void ticks(int cpu,u32 idle,u32 period) {
    assert((unsigned)cpu<CORE_NPU_NUM);
    ep[cpu].idle=idle; ep[cpu].period=period;
}
int retired(void) { return fault && !negotiated && !rx_owner && !rx_active_generation && !locked; }
unsigned serial(void) { return sequence; }
u64 model_ns(void) { return now_ns; }
void advance_clock(u64 ns) { now_ns+=ns; }
long submit_now(void *p) { return account_ioctl(p); }
void assert_clear(void) {
    assert(!mail_health_lock && !locked);
    for (int id=0;id<CORE_NPU_NUM;id++) {
        assert(!mbox.core[MBOX_SEND][id].lock);
        assert(!ep[id].cmd);
        for (int j=0;j<5;j++) assert(!ep[id].word[j]);
    }
}
"""

CHECKS = r"""
int main(void) {
    struct dpdk_delta_batch a={.count=2};
    for (int i=0;i<2;++i) {
        a.delta[i].tuple.family=i?6:4;
        a.delta[i].tuple.proto=i?17:6;
        a.delta[i].tuple.pad[0]=a.delta[i].tuple.pad[1]=i;
        a.delta[i].lo=i?340:120;
    }
    for (int c=-10;c<=0;++c) {
        init_transport(c);
        memset(&a.totals,0xa5,sizeof(a.totals));
        struct dpdk_totals before=a.totals;
        int rc=submit(&a,1);
        struct npu_mail_health h=mail_health[0];
        if (c==-1) {
            assert(!rc && replies()==1 && calls==1 && negotiate_calls==1);
            assert(!sequence && h.acknowledged==2 && h.attempts==2);
            assert(a.totals.client[0][0]==120 && a.totals.client[1][0]==340);
            assert(submit_now(&a)==-EAGAIN && calls==1 && !fault);
            assert_clear();
        } else {
            assert(rc==(c==-10?-EHOSTDOWN:(c==-9||c==-5)?-ETIMEDOUT:c==0?-EBADMSG:-EPROTO));
            assert(!memcmp(&before,&a.totals,sizeof(before)) && retired() && !replies());
            int prev=writes;
            assert(submit(&a,1)==-EHOSTDOWN && prev==writes);
            if (c==-9) assert(ep[0].cmd==BIT(2) && ep[0].word[3]==123 && !writes);
            else if (c==-5) assert(stopped && ep[0].cmd==BIT(1) && ep[0].word[2]==2);
            else assert_clear();
            if (c==-5||c==-9) assert(h.timeouts==1 && h.errors==1);
            if (c==0||c==-2) assert(h.acknowledged==2);
        }
        printf("PASS mode=%d rc=%d transport_ack=%llu errors=%llu timeout=%llu posted=%d accepted=%d retired=%d\n",
            c,rc,(unsigned long long)h.acknowledged,(unsigned long long)h.errors,
            (unsigned long long)h.timeouts,calls,replies(),retired());
    }
    init_transport(-1);
    assert(snapshot(1) && trm_calls==5);
    puts(snapshot(0));
    for (int i=0;i<4096;i++) {
        assert(!submit(&a,1) && a.totals.protocol[0][0]==120 && a.totals.protocol[1][0]==340);
        assert_clear();
    }
    assert(calls==4096 && negotiate_calls==1 && replies()==4096);
    assert(mail_health[0].acknowledged==4098 && mail_health[4].acknowledged==1);
    puts("PASS 4096 timed model requests, one negotiation, no stale words, no errors");
    return 0;
}
"""

if __name__=='__main__':
    with tempfile.TemporaryDirectory() as tmp:
        exe=Path(tmp)/'transport'
        subprocess.run(['cc','-std=gnu11','-O2','-Wall','-Werror','-fno-strict-aliasing',
                        '-fsanitize=address,undefined','-no-pie','-I',ROOT/'src/inc','-x','c','-','-o',exe],
                       input=model(ROOT)+CHECKS, text=True,check=True)
        subprocess.run([exe],check=True)
