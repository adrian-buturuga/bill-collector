"""The connectors this installation offers."""

from collections.abc import Callable, Collection

from bill_collector.connectors.base import Connector
from bill_collector.connectors.digi import DigiConnector
from bill_collector.connectors.engie import EngieConnector
from bill_collector.connectors.ppc import PpcConnector
from bill_collector.connectors.simulated import (
    SimulatedCodesConnector,
    SimulatedConnector,
    SimulatedPasteConnector,
    SimulatedSmsConnector,
)
from bill_collector.connectors.vodafone import VodafoneConnector

# The real providers by ID. Each is added here when its connector is written.
REAL: dict[str, Callable[[], Connector]] = {
    "digi": DigiConnector,
    "engie": EngieConnector,
    "ppc": PpcConnector,
    "vodafone": VodafoneConnector,
}


class Registry:
    """Connectors by ID."""

    def __init__(self, *, enable_simulated: bool, providers: Collection[str]) -> None:
        """``providers`` names the real ones to offer; the simulated ones are asked for apart."""
        connectors = [make() for name, make in REAL.items() if name in providers]
        if enable_simulated:
            connectors += [SimulatedConnector(), SimulatedSmsConnector()]
            connectors += [SimulatedCodesConnector(), SimulatedPasteConnector()]
        self._connectors = {connector.manifest.id: connector for connector in connectors}

    def get(self, connector_id: str) -> Connector:
        """Return the connector with this ID; raise ``KeyError`` if there is none."""
        return self._connectors[connector_id]

    def offers(self, connector_id: str) -> bool:
        """Whether there is such a connector; an account may name one that is switched off."""
        return connector_id in self._connectors

    def all(self) -> tuple[Connector, ...]:
        """Every connector on offer."""
        return tuple(self._connectors.values())
