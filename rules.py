#!/usr/bin/env python3
"""The decision described in rules.md: bid, manual check or skip.

Only client figures are used: total spend and the average hourly rate the client has paid decide
first; then a client who rarely hires is a skip, once they have posted enough jobs to tell.
"""
import re

BID = 'bid'
MANUAL = 'manual check'
SKIP = 'skip'
SPEND_LIMIT = 100_000
HIGH_RATE = 20.0
LOW_RATE = 10.0
LOW_HIRE_RATE = 16.0       # % of posted jobs that ended in a hire
FEW_POSTED = 5             # fewer posted jobs than this: too few to judge a hire rate by


def amount(text):
    """'$301701' or '$2 037 596' -> 301701.0; None when there is no figure."""
    if not text:
        return None
    digits = re.sub(r'[^\d.]', '', str(text))
    try:
        return float(digits) if digits else None
    except ValueError:
        return None


def decide(client):
    """(result, why) for one client block: the money rules, then the hire rate."""
    client = client or {}
    result, why = by_money(client)
    if result == SKIP:
        return result, why
    hire = amount(client.get('Hire rate'))
    posted = amount(client.get('Posted job'))
    # no hire rate or no count shown: nothing to go on, the money decision stands
    if hire is not None and posted is not None and hire < LOW_HIRE_RATE:
        if posted >= FEW_POSTED:
            return SKIP, 'hires on %.0f%% of jobs (< %.0f%%) over %.0f posted; otherwise %s: %s' % (
                hire, LOW_HIRE_RATE, posted, result, why)
        why += '; hire rate %.0f%% kept aside: only %.0f job(s) posted' % (hire, posted)
    return result, why


def by_money(client):
    """(result, why) from total spend and average hourly rate."""
    spent = amount(client.get('total spent'))
    rate = amount(client.get('avg hourly rate'))

    if spent is None and rate is None:
        return BID, 'new client: Vollna shows no spend and no hourly rate'
    if spent is None or rate is None:
        return MANUAL, 'half-missing figures: spend=%s, rate=%s' % (client.get('total spent'),
                                                                   client.get('avg hourly rate'))
    # $20/hr or more is a bid whatever the spend
    if rate >= HIGH_RATE:
        return BID, 'spent $%.0f and pays $%.2f/hr (>= $20)' % (spent, rate)
    if spent >= SPEND_LIMIT:
        if rate < LOW_RATE:
            return SKIP, 'spent $%.0f (>= $100K) but pays $%.2f/hr (< $10)' % (spent, rate)
        return MANUAL, 'spent $%.0f (>= $100K) and pays $%.2f/hr ($10 to $20)' % (spent, rate)
    return MANUAL, 'spent $%.0f (< $100K) and pays $%.2f/hr (< $20)' % (spent, rate)
