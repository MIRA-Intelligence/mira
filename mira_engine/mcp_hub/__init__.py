"""MCP servers the UI can browse, install and test (``/api/mcp``).

Installed servers are the ``tools.mcpServers`` entries in config.json; the
agent loop connects to them lazily on the next turn. The catalog is a short,
curated list of servers that work well for research.
"""
