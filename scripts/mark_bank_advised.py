"""
One-time repair: mark a month's payrolls as "already sent to the bank".

Use it when a month's Bank Payment Advice was e-mailed (banner shows SENT) but
the Payroll page still shows the yellow "send to bank" button on those
employees. Employees left out of that advice (missing bank details / zero
salary) are NOT marked and stay pending.

    python scripts/mark_bank_advised.py 11 2026
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import app  # noqa: E402
from bank_advice import mark_month_as_advised  # noqa: E402


def main():
    if len(sys.argv) != 3:
        print(__doc__)
        return 1
    month, year = int(sys.argv[1]), int(sys.argv[2])
    with app.app_context():
        names = mark_month_as_advised(month, year)
    if names:
        print(f"Marked as already sent to the bank ({len(names)}): " + ", ".join(names))
    else:
        print("Nothing to mark (no SENT advice for that month, or nobody pending with complete bank details).")
    return 0


if __name__ == '__main__':
    sys.exit(main())
