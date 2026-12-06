# RadioCheckMCP

A direct line from Claude (or any MCP client) to Arma Reforger's Enfusion Workbench, built as an MCP server.

It has two parts:
- `netapi.py` talks to Workbench's NET API, which is JSON sent over a local TCP socket.
- `server.py` exposes that connection, plus your mod's files and logs, as MCP tools.
## Setup

You need Arma Reforger Tools (Workbench, from Steam), [uv](https://docs.astral.sh/uv/) and git.

1. Get the code and install its dependencies. uv downloads a suitable Python by itself if you don't have one.

   ```
   git clone https://github.com/TrojanWin32-Stuxnet/radio-check-mcp.git
   cd radio-check-mcp
   uv sync
   ```

   The repository is private, so git needs to be signed in to a GitHub account that has access. `gh auth login` does that.
2. In Workbench, turn on **File > Options > General > Net API**. The default port is 5775.
3. Connect the server to Claude Code:

   ```
   claude mcp add radio-check -- uv run --directory "<path to this folder>" python server.py
   ```

   For Claude Desktop, add this to `claude_desktop_config.json`:

   ```json
   "mcpServers": {
     "radio-check": {
       "command": "uv",
       "args": ["run", "--directory", "<path to this folder>", "python", "server.py"]
     }
   }
   ```
