"""Monthly API USD spend circuit breaker (`EC-13`) backed by `StoragePort`."""

from __future__ import annotations

import logging
import math
import re

from src.curation.exceptions import BudgetExceededError, StorageError
from src.ports.storage_port import StoragePort

logger = logging.getLogger(__name__)
# Fullmatch rejects trailing newlines so malformed billing months cannot bypass caps.
_BILLING_MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


class MonthlyBudgetGuard:
    """Soft-stop and hard-cap monthly USD spend circuit breaker (`EC-13`)."""

    def __init__(
        self, storage: StoragePort, *, soft_stop_usd: float = 25.0, hard_cap_usd: float = 30.0
    ) -> None:
        """Initialize budget guard caps against a `StoragePort` ledger.

        Args:
            storage: Persistence port queried for cumulative `YYYY-MM` spend.
            soft_stop_usd: Default circuit-breaker stop (USD).
            hard_cap_usd: Absolute spend ceiling (USD) even with soft override.

        Raises:
            ValueError: If limits are non-finite, `<= 0`, or `soft_stop_usd > hard_cap_usd`.
        """
        # Reject NaN/Inf and inverted caps before any paid LLM/TTS RPC can run.
        if not all(math.isfinite(x) and x > 0.0 for x in (soft_stop_usd, hard_cap_usd)):
            raise ValueError("Budget caps must be finite and > 0.0.")
        if soft_stop_usd > hard_cap_usd:
            raise ValueError("soft_stop_usd must be <= hard_cap_usd.")
        self._storage, self._soft_stop_usd, self._hard_cap_usd = (
            storage,
            soft_stop_usd,
            hard_cap_usd,
        )

    def check_can_spend(
        self,
        billing_month: str,
        *,
        estimated_next_usd: float = 0.0,
        allow_soft_override: bool = False,
    ) -> float:
        """Verify projected monthly spend remains within soft/hard caps.

        Args:
            billing_month: Billing period (`YYYY-MM`).
            estimated_next_usd: Non-negative finite USD estimate for the next RPC.
            allow_soft_override: Permit spend up to `hard_cap_usd`.

        Returns:
            Remaining USD budget under the active cap.

        Raises:
            ValueError: If arguments are invalid.
            StorageError: If underlying storage returns corrupt non-finite or negative spend.
            BudgetExceededError: If current or projected spend breaches the active cap.
        """
        # Validate period format and non-negative finite increment before querying storage.
        if _BILLING_MONTH_RE.fullmatch(billing_month) is None:
            raise ValueError(f"Invalid billing_month {billing_month!r}; expected YYYY-MM.")
        if not math.isfinite(estimated_next_usd) or estimated_next_usd < 0.0:
            raise ValueError("estimated_next_usd must be finite and >= 0.0.")
        current = self._storage.get_monthly_spend_usd(billing_month)
        # Fail closed if underlying storage returns NaN or negative spend.
        if not math.isfinite(current) or current < 0.0:
            raise StorageError(f"Corrupt monthly spend {current!r} for {billing_month}.")
        projected = current + estimated_next_usd
        # Hard cap always blocks; soft stop yields only on explicit override.
        hit_hard = current >= self._hard_cap_usd or projected > self._hard_cap_usd
        cap, label = (
            (self._hard_cap_usd, "hard cap")
            if allow_soft_override or hit_hard
            else (self._soft_stop_usd, "soft stop")
        )
        # Emit lazy structured warning before halting paid LLM/TTS calls.
        if current >= cap or projected > cap:
            logger.warning(
                "Monthly %s hit for %s: %.2f -> %.2f", label, billing_month, current, projected
            )
            raise BudgetExceededError(
                f"Monthly {label} (USD {cap:.2f}) exceeded for {billing_month}."
            )
        return cap - projected
