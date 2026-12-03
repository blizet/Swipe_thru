"""Vendor clients shared by the control plane and Unified MCP.

``vendors.predexon`` (markets, smart money, wallets), ``vendors.opennews`` and
``vendors.opentwitter`` (the 6551 API), and ``vendors.exa`` (web search) each
return the standard tool envelope; ``vendors.catalog`` names them all and
``vendors.transport`` is what their requests share. Must never import ``app/``.
"""
