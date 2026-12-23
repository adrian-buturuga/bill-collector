"""The connectors this installation offers."""

from bill_collector.connectors.base import Connector
from bill_collector.connectors.simulated import SimulatedConnector, SimulatedSmsConnector


class Registry:
    """Connectors by ID. Real providers are added here as their connectors are written."""

    def __init__(self, *, enable_simulated: bool) -> None:
        """The simulated providers are only offered when asked for."""
        connectors: list[Connector] = []
        if enable_simulated:
            connectors += [SimulatedConnector(), SimulatedSmsConnector()]
        self._connectors = {connector.manifest.id: connector for connector in connectors}

    def get(self, connector_id: str) -> Connector:
        """Return the connector with this ID; raise ``KeyError`` if there is none."""
        return self._connectors[connector_id]

    def all(self) -> tuple[Connector, ...]:
        """Every connector on offer."""
        return tuple(self._connectors.values())
