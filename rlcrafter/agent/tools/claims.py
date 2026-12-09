from __future__ import annotations

from typing import Mapping
from ...rulebase.repository import RepositoryError


class ClaimTools:
    """The track's roster entry (CLAIMS.json): republished at a restart, read by the trigger."""

    def _publish_claim_state(self, last_trial: Mapping[str, object] | None = None) -> None:
        """Publish current intent and clear obsolete private-stack metadata."""

        trial = dict(last_trial) if last_trial is not None else None
        try:
            entry = self.repository.claims().get(self.track) or {}
            claimed = str(entry.get("claimed") or "")
            assigned = str(entry.get("assigned") or "")
            legacy = str(entry.get("substep") or "")
            if claimed or (not assigned and legacy):
                # Republished as the claim it already is.  The value is the one
                # the roster holds, so nothing moves except the two fields this
                # is here to refresh.
                self.repository.claim_substep(
                    claimed or legacy,
                    pending_count=0,
                    last_trial=trial,
                )
            elif assigned:
                # Dealt a substep and never moved off it: republished as the
                # assignment, because writing it as a claim would erase the
                # drift between what the launcher dealt and where the pool went
                # -- which is the one thing the roster must not be wrong about.
                self.repository.claim_substep(
                    assigned,
                    assigned=True,
                    pending_count=0,
                    last_trial=trial,
                )
            # Otherwise there is nothing to attach it to yet; the launcher
            # publishes the assignment at round start, and a claim of "" would
            # delete one rather than leave it alone.
        except (RepositoryError, OSError, TypeError, ValueError):
            return
