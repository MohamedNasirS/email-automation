"""Makes the reusable demo sign-in QR for Google Play's reviewers (see app/mobile_demo.py).

    python scripts/make_demo_qr.py                 # a new code
    python scripts/make_demo_qr.py --code <code>   # the QR of a code already in use

Writes demo-signin-qr.png and prints the MOBILE_DEMO_CODE line for the server's
environment. Touches no server and no database.
"""
import argparse
import secrets

import segno

parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
parser.add_argument("--code", default="")
parser.add_argument("--out", default="demo-signin-qr.png")
args = parser.parse_args()

code = args.code.strip() or secrets.token_urlsafe(24)
if len(code) < 24:
    parser.error("the code must be at least 24 characters")
# No server named: the app then uses its own, api.placedesk.in.
segno.make("placedesk-pair:" + code, error="m").save(args.out, scale=12, border=4)
print(f"MOBILE_DEMO_CODE={code}")
print(f"QR written to {args.out}")
