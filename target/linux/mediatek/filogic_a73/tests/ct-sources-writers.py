#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Check the compiled HNAT CT credit paths after applying ALL vendor patches.

Run against a configured Linux 6.12 Kbuild output directory after building
drivers/net/ethernet/mediatek/mtk_hnat/{hnat_account,hnat_nf_hook,hnat_debugfs}.i
with the same .config. Check both default and opt-in builds. The runtime
owner switch is separate from the kernel packet-accounting dependency.

For the lock test, in an isolated ARM64 virt kernel only, copy the adjacent
ct-sources-smp.c to net/netfilter/ and add obj-y += ct-sources-smp.o there.
Enable NF_HNAT_CT_SOURCES and boot with at least two CPUs and no network.
Require CT_SMP PASS for producer=0 and producer=1. No production Kbuild
file selects the test.
"""
import argparse
from pathlib import Path
import re


def require(condition, message):
    if not condition:
        raise SystemExit(message)


def unit(directory, name):
    # Strip inline definitions from headers. The credit helper itself must
    # touch the counters, but no compiled driver caller may bypass it.
    current = False
    code = []
    with (directory / (name + '.i')).open() as lines:
        for line in lines:
            if line.startswith('#'):
                marker = re.match(r'#\s*\d+\s+"([^"]+)"', line)
                if marker:
                    current = Path(marker[1]).name == name + '.c'
            elif current:
                code.append(line)
    require(code, 'missing Kbuild line markers for ' + name)
    return re.sub(r'\s+', '', ''.join(code))


def check(root):
    config = set((root / '.config').read_text().splitlines())
    enabled = 'CONFIG_NF_HNAT_CT_SOURCES=y' in config
    directory = root / 'drivers/net/ethernet/mediatek/mtk_hnat'
    debug = unit(directory, 'hnat_debugfs')
    hook = unit(directory, 'hnat_nf_hook')
    owner = unit(directory, 'hnat_account')
    # Inspect the destination only. diff_bytes/diff_packets use the
    # delta value as the *second* argument of atomic64_set.
    direct = re.compile(r'atomic64_(?:add\([^;,]+,|(?:inc|set|xchg)\()'
                        r'&[^;,]*(?:\.|->)(?:bytes|packets)[,)]')
    require('hnat_get_count(' in debug and 'nf_conn_acct_find(' not in debug
            and not direct.search(debug), 'unexpected debugfs CT writer')
    require('hnat_account_enabled(' in hook and 'hnat_get_count(' in hook,
            'missing runtime owner/legacy paths')
    if enabled:
        require({'CONFIG_NF_HNAT_PACKET_ACCOUNTING=y', 'CONFIG_NF_CONNTRACK_PROCFS=y'} <= config,
                'source tags require packet accounting and procfs')
        require(not direct.search(hook + owner), 'unlocked HNAT counter write')
        require(re.search(r'nf_ct_credit_bytes\(acct,[^;]*,diff\.packets,diff\.bytes,NF_CT_OTHER\);',
                          hook), 'legacy credit must remain unknown')
        require('nf_ct_credit_bytes(acct,s->owner->dir,d.packets,d.bytes,NF_CT_PPE);' in owner,
                'missing verified owner credit')
    else:
        require('nf_ct_credit_bytes(' not in hook + owner
                and direct.search(hook) and direct.search(owner),
                'unexpected change to disabled build')
    print('PASS HNAT writers, sources=' + ('enabled' if enabled else 'disabled'))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('kbuild', type=Path)
    check(parser.parse_args().kbuild)
