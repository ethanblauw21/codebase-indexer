"""The MCP tools, one module per intent (ADR-061, B-075).

Each module does `import MCPServer as srv` and reaches shared state as `srv.<name>`, at call
time. Importing this package first loads the server, so `import mcp_tools.search` works from a
fresh process too: the server's own import of the tool modules finds this package already
started, and the module it is waiting on gets the half-built server from `sys.modules`.
"""
import MCPServer as srv  # noqa: F401
