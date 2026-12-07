"""Replaceable data provider protocols, synthetic Phase 4 providers, and Phase 5 MCP adapters."""

from app.skills.providers.mcp import (
    MCPAPIDataProvider,
    MCPDatabaseDataProvider,
    MCPDocumentDataProvider,
)
from app.skills.providers.protocols import (
    APIDataProvider,
    DatabaseDataProvider,
    DocumentDataProvider,
)
from app.skills.providers.synthetic import (
    SyntheticAPIDataProvider,
    SyntheticDatabaseDataProvider,
    SyntheticDocumentDataProvider,
)

__all__ = [
    "APIDataProvider",
    "DatabaseDataProvider",
    "DocumentDataProvider",
    "MCPAPIDataProvider",
    "MCPDatabaseDataProvider",
    "MCPDocumentDataProvider",
    "SyntheticAPIDataProvider",
    "SyntheticDatabaseDataProvider",
    "SyntheticDocumentDataProvider",
]
