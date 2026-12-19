#!/usr/bin/env python3
"""Read the BMI30 hardware revision and relay routing from its STM32 over USB."""

import argparse
import errno
import json
import sys


def read_board_info(transfer, *, timeout=500):
    try:
        raw = bytes(transfer(0xC0, 0x51, 0, 0, 12, timeout=timeout))
    except OSError as exc:
        # Firmware before BHW1 stalls this request on either hardware revision.
        if exc.errno != errno.EPIPE and getattr(exc, 'backend_error_code', None) != -9:
            raise
        return dict(protocol=None, hardware_revision='unknown', mcp4261_detected=None,
                    relay_available=None, relay_gpio=None)

    if len(raw) != 12 or raw[:5] != b'BHW1\x01' or raw[9:] != bytes(3):
        raise ValueError('Invalid BHW1 hardware information')
    revision, flags, port, pin = raw[5:9]
    layouts = {
        0: ('unknown', 0, 255, 255),
        1: ('legacy', 2, 2, 1),
        2: ('v1.1', 3, 4, 0),
    }
    layout = layouts.get(revision)
    if layout is None or layout[1:] != (flags, port, pin):
        raise ValueError('Invalid BHW1 hardware revision, flags or relay routing')
    relay = bool(flags & 2)
    return dict(protocol='BHW1', hardware_revision=layout[0], mcp4261_detected=bool(flags & 1),
                relay_available=relay, relay_gpio=f'P{chr(ord("A") + port)}{pin}' if relay else None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--serial', help='STM32 USB serial, required when several boards are present')
    args = parser.parse_args()
    try:
        import usb.core
        import usb.util
        devices = list(usb.core.find(find_all=True, idVendor=0xCAFE, idProduct=0x4001))
        try:
            matches = devices if args.serial is None else [
                dev for dev in devices if dev.serial_number == args.serial]
            if len(matches) != 1:
                raise ValueError('No matching BMI30' if not matches else 'Several matching BMI30s; select --serial')
            dev = matches[0]
            result = dict(usb_serial=dev.serial_number, **read_board_info(dev.ctrl_transfer))
            print(json.dumps(result, indent=2))
        finally:
            for dev in devices:
                usb.util.dispose_resources(dev)
    except (ImportError, OSError, ValueError, RuntimeError) as exc:
        print(f'BMI30 hardware query failed: {exc}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
