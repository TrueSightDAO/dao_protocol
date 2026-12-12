#!/usr/bin/env python3
"""Submit [SALES EVENT] to Edgar.

Browser equivalent: dapp.truesight.me/report_sales.html

Run from the dao_client repo root:
    python -m truesight_dao_client.modules.report_sales --help

Note on name fields:
  "Sold by" and "Cash proceeds collected by" in the DApp are populated from
  the Agroverse QR codes sheet (Column U = Manager Name). The CLI does not
  yet validate against that live list; the operator is responsible for using
  the canonical manager name.

Note on optional buyer fields:
  "Owner email", "Buyer Name" and "Buyer Email" are OPTIONAL. A cash sale at
  a market often has none of them. When supplied they land in the "QR Code
  Sales" tab as L = Owner email, S = Buyer Name, T = Buyer Email; on the
  "Agroverse QR codes" tab, "Owner email" lands in column L and "Buyer Name"
  in column AD. When omitted, those cells stay blank -- nothing is invented.
"""
import sys
import warnings

from ..edgar_client import build_event_cli
from ..validators import qr_code_registered, strip_email_addresses

_inner_main = build_event_cli(
    event_name='SALES EVENT',
    canonical_labels=['Item', 'Sales price', 'Sold by', 'Cash proceeds collected by', 'Owner email', 'Buyer Name', 'Buyer Email', 'Stripe Session ID', 'Shipping Provider', 'Tracking number', 'Attached Filename', 'Submission Source'],
    dapp_page='report_sales.html',
    validators={
        'Item': qr_code_registered,
    },
    normalizers={
        'Sold by': strip_email_addresses,
        'Cash proceeds collected by': strip_email_addresses,
    },
    defaults={'Submission Source': 'CLI'},
    # Mirror Edgar's catalog floor EXACTLY (events_catalog.json ->
    # events["SALES EVENT"].required_fields). 'Owner email' and 'Buyer Name' are
    # deliberately NOT here: most walk-in cacao buyers give neither, and the GAS
    # writer is write-if-supplied for both, so an omitted field leaves the ledger
    # cell blank instead of writing a placeholder. Keeping this list aligned with
    # the catalog is what stops the two sides drifting apart again (KAN-261).
    required_labels=['Item', 'Sales price', 'Sold by'],
)


def main(argv=None):
    if argv is None:
        argv = sys.argv[1:]

    qr_code_value = None
    item_present = False
    filtered = []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == '--qr-code':
            if i + 1 >= len(argv) or argv[i + 1].startswith('--'):
                print("error: --qr-code requires a value", file=sys.stderr)
                return 2
            qr_code_value = argv[i + 1]
            i += 2
        elif a.startswith('--item='):
            item_present = True
            filtered.append(a)
            i += 1
        elif a == '--item':
            item_present = True
            filtered.append(a)
            i += 1
            if i < len(argv) and not argv[i].startswith('--'):
                filtered.append(argv[i])
                i += 1
        else:
            filtered.append(a)
            i += 1

    if qr_code_value is not None:
        # --qr-code takes precedence over --item
        cleaned = []
        j = 0
        while j < len(filtered):
            a = filtered[j]
            if a.startswith('--item='):
                j += 1
            elif a == '--item':
                j += 1
                if j < len(filtered) and not filtered[j].startswith('--'):
                    j += 1
            else:
                cleaned.append(a)
                j += 1
        cleaned.extend(['--item', qr_code_value])
        filtered = cleaned
    elif item_present:
        warnings.warn(
            "The --item flag is deprecated; use --qr-code to specify the QR code identifier.",
            DeprecationWarning,
            stacklevel=2,
        )

    return _inner_main(filtered)


if __name__ == "__main__":
    sys.exit(main())
