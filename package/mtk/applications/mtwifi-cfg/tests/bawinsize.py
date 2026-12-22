"""Replay DAT values from lifecycle.lua through the Wi-Fi 7 driver parser."""
from pathlib import Path
import re
import subprocess
import sys
import tempfile

driver = Path(sys.argv[1])  # prepared WEXT mt_wifi directory
profile = driver / 'profiles/cmm_profile.c'


def function(path, name):
    source = path.read_text()
    start = source.index(name + '(')
    return source[source.rfind('\n', 0, start):source.index('\n}', start) + 2]


# Bind hardware discovery, memory, and logging only. Use real profile lookup,
# per-BSS iteration, PHY/chip clamp and both TX and RX assignments.
fixture = r'''
#define _GNU_SOURCE
#define min_t(t,a,b) min((t)(a),(t)(b))
typedef unsigned int UINT;
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <stdlib.h>
typedef uint16_t UINT16;
typedef uint32_t UINT32;
typedef char RTMP_STRING;
typedef int BOOLEAN, INT;
#define IN
#define OUT
#define VOID void
#define TRUE 1
#define FALSE 0
#define rtstrstr strstr
#define rstrtok strtok
#define os_str_tol strtol
#define MTWF_DBG(...)
#define PER_BSS_SIZE_4(a) (4*16)
#define PER_BSS_SIZE_2(a) (2*16)
#define wlan_config_set_ba_decline(...)
#define wlan_config_set_ba_enable(...)
#define BA_WIN_SZ_1024 1024
#define BA_WIN_SZ_256 256
#define BA_WIN_SZ_64 64
#define min(a,b) ((a)<(b)?(a):(b))
#define WMODE_CAP_BE(m) ((m)==7)
#define WMODE_CAP_AX(m) ((m)==6)
#define PHY_CAP_BE(c) ((c)>=7)
#define PHY_CAP_AX(c) ((c)>=6)
struct wlan_config { struct { struct { UINT16 ba_tx_wsize, ba_rx_wsize; } ba_cfg; } ht_conf; };
struct _RTMP_CHIP_CAP { int phy_caps, limit; };
typedef struct _RTMP_ADAPTER { struct _RTMP_CHIP_CAP *hdev_ctrl; } RTMP_ADAPTER;
struct wifi_dev { int PhyMode; void *sys_handle, *wpf_cfg; };
static struct wifi_dev ports[2];
#define hc_get_chip_cap(p) (p)
#define hc_get_chip_max_ba_win_sz(p) ((p)->limit)
#define get_curr_wdev(ad,i) ((i)<2?&ports[i]:NULL)
'''
main = r'''
int main(int argc, char **argv) {
    struct _RTMP_CHIP_CAP caps = {7,atoi(argv[2])};
    RTMP_ADAPTER ad = {&caps};
    struct wlan_config cfg[2] = {0};
    char buf[4096], tmp[4096];
    for (int i=0;i<2;i++) ports[i]=(struct wifi_dev){atoi(argv[1]),&ad,&cfg[i]};
    snprintf(buf,sizeof(buf),"Default\nHT_BAWinSize=%s\n",argv[3]);
    read_ba_related(&ad,tmp,buf);
    for (int i=0;i<2;i++)
        printf("%u/%u ",cfg[i].ht_conf.ba_cfg.ba_tx_wsize,cfg[i].ht_conf.ba_cfg.ba_rx_wsize);
}
'''
with tempfile.TemporaryDirectory() as directory:
    base = Path(directory)
    source = base / 'parser.c'
    source.write_text(fixture + function(profile, 'RTMPFindSection') +
                      function(profile, 'read_profile_key') +
                      function(profile, 'RTMPGetKeyParameter') +
                      function(driver / 'common/ba_action.c', 'ba_get_default_max_ba_wsize') +
                      function(driver / 'protocol/leagcy/config_ht.c', 'wlan_config_set_ba_txrx_wsize') +
                      function(profile, 'read_ba_related') + main)
    exe = base / 'parser'
    subprocess.run(['cc', '-fsanitize=undefined,bounds', '-fno-sanitize-recover=all',
                    '-o', exe, source], check=True)
    script = Path('tests/lifecycle.lua').read_text()
    script = re.sub(r'assert\(fields\(target\).HT_BAWinSize == (.+)\)',
                    r'\g<0>; print("DAT", fields(target).HT_BAWinSize)', script)
    result = subprocess.check_output(['lua5.1', '-'], input=script, text=True)
    rows = re.findall(r'^DAT\t([0-9;]+)$', result, re.M)
    assert len(rows) >= 14 and '1024;1024' in rows and '32' in rows
    for row in sorted(set(rows)):
        for mode, limit in [(7,1024), (7,512), (6,256), (5,64)]:
            actual = subprocess.check_output([exe, str(mode), str(limit if mode == 7 else 1024), row], text=True)
            expected = [min(int(n), limit) for n in row.split(';')]
            if len(expected) == 1:
                expected.append(0)
            assert actual.split() == [f'{n}/{n}' for n in expected], (row, mode, actual)
            print('PASS', mode, limit, row, 'TX/RX', actual.strip())
