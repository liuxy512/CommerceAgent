from datetime import datetime


def demo_now():
    # Orders stay in the simulated shop month. Approval expiry uses the real clock.
    return datetime.fromisoformat("2026-12-12T12:00:00+08:00")
