#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Print an inactive SQM queue for review. No device or configuration is modified."""
import argparse
import re


def profile(device, download, upload, percent=95):
    if (not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,14}', device)
            or device in ('lo', 'br-lan') or device.startswith('ifb')):
        raise ValueError('use the actual WAN device, e.g. pppoe-wan')
    if not 80 <= percent <= 99 or not all(100 <= rate <= 10000000 for rate in (download, upload)):
        raise ValueError('expected measured kbit/s (100..10000000) and percent (80..99)')
    return f"""config queue 'wan_cake'
	option enabled '0'
	option interface '{device}'
	option download '{download*percent//100}'
	option upload '{upload*percent//100}'
	option qdisc 'cake'
	option script 'piece_of_cake.qos'
	option qdisc_advanced '1'
	option qdisc_really_really_advanced '1'
	option iqdisc_opts 'besteffort triple-isolate no-ack-filter'
	option eqdisc_opts 'besteffort triple-isolate no-ack-filter'
	option linklayer 'none'"""


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('device')
    parser.add_argument('download', type=int, help='stable measured downstream kbit/s')
    parser.add_argument('upload', type=int, help='stable measured upstream kbit/s')
    parser.add_argument('--percent', type=int, default=95)
    try:
        print(profile(**vars(parser.parse_args())))
    except ValueError as error:
        parser.error(str(error))
