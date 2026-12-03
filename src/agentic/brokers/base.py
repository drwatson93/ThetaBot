"""Read-only broker interface.

The Robinhood session implements ``ExecutionBroker``. The rest of the app depends
on this interface. ``capabilities()`` still reports order flags so existing status
routes can read them; this adapter sets both flags false.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass

from ..domain.models import EquityHolding, Position


@dataclass
class BrokerCapabilities:
    name: str
    supports_options_orders: bool
    is_paper: bool
    notes: str = ""
    supports_equity_orders: bool = False


class ExecutionBroker(ABC):
    @abstractmethod
    async def connect(self) -> None:
        """Establish session / probe capabilities. Safe to call once at startup."""

    @abstractmethod
    def capabilities(self) -> BrokerCapabilities:
        """Report what this broker can do (populated after connect())."""

    @abstractmethod
    async def get_open_positions(self) -> list[Position]:
        """Return current open OPTION positions from the broker (source of truth)."""

    # --- account reads; default empty so a quote-only session still type-checks ---
    async def get_buying_power(self) -> float:
        """Cash/buying power available for new cash-secured puts. Default: 0 (no entries)."""
        return 0.0

    async def get_account_value(self) -> float:
        """Total account value (for per-name % sizing). Default: falls back to buying power."""
        return await self.get_buying_power()

    async def get_equity_positions(self) -> list[EquityHolding]:
        """Long share positions (for covered calls + assignment detection). Default: none."""
        return []
