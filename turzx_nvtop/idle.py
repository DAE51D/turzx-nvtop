"""Idle blanking: the panel goes dark while the GPU is quiet and comes back the
moment it does work.

The decision mirrors nvstats-service's idle mode (the same hysteresis idea,
with its own copy of the logic: the two processes only share the sample
stream). At or below ``below_pct`` counts as quiet, above ``above_pct`` counts
as working, and the band in between holds the current state so a hovering card
cannot make the panel flicker. Quiet for ``after_seconds`` at once -> blank;
waking is immediate, so the panel is back within a sample of work starting.

Data we do not have holds whatever is shown: no sample yet (the NO DATA screen
stays visible and diagnosable), or one older than ``stale_seconds`` (nvstats
is down). A dark panel is the burn-in-safe resting state, so once blank we
stay blank until fresh data says otherwise."""


class IdlePolicy:
    """Decides whether the panel should be blank, from recent GPU activity."""

    def __init__(self, below_pct, above_pct, after_seconds, stale_seconds):
        self.below = below_pct
        self.above = above_pct
        self.after = after_seconds
        self.stale = stale_seconds
        self.quiet_since = None
        self.idle = False

    def update(self, now, util, age):
        """Feed one reading; returns whether the panel should be blank.

        ``util``: the busiest accelerator's utilisation (0-100), or None when
        nothing is readable. ``age``: seconds since that sample arrived, or
        None when there is none."""
        if util is None or (age is not None and age > self.stale):
            return self.idle
        if util > self.above:
            self.idle = False
            self.quiet_since = None
        elif util <= self.below:
            if self.quiet_since is None:
                self.quiet_since = now
            if now - self.quiet_since >= self.after:
                self.idle = True
        # between below and above: hysteresis band, hold the current state
        return self.idle
