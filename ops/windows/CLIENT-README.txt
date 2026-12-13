CogLink Client (Windows)
========================

WHAT THIS IS
  The control side. It gives any MCP-capable agent (WorkBuddy, Trae, Pi,
  Claude Desktop, Cursor...) 17 tools: knowledge search + remote devices.

QUICK TEST (no agent needed)
  1. Unzip this folder.
  2. Double-click  try-client.cmd
  3. You should see:  MCP 工具面：17 个工具  and  结论：ok

CONNECT IT TO YOUR AGENT
  Merge the "coglink" entry from mcp\coglink.mcp.json into your agent's MCP
  config, and point it at:
      bin\coglink-client.exe mcp
  Common config locations:
      WorkBuddy   settings -> MCP servers
      Trae        %APPDATA%\Trae\User\mcp.json
      Claude      %APPDATA%\Claude\claude_desktop_config.json
      Cursor      %USERPROFILE%\.cursor\mcp.json
      Pi          %USERPROFILE%\.pi\agent\mcp.json
  Or let the binary write it:
      bin\coglink-client.exe install-mcp --target pi
  Then restart the agent.

FIRST USE
  Ask the agent to run sync_download (pulls knowledge V1.0, 741 files),
  then kb_reindex, then kb_search. After that search is fully local.

FILES
  bin\coglink-client.exe    binary (no Python needed)
  client.yaml               config: token + center https://center.example.com:10083
  mcp\                      MCP entry fragments
  skills\                   four optional skills for skill-aware agents
  workspace\                working copy (sync_submit reads from here)
  try-client.cmd            self check

TROUBLESHOOTING
  "配置无效" / invalid config
      try-client.cmd sets HOME to this folder. If you run the exe by hand,
      copy client.yaml to %USERPROFILE%\.config\coglink\client.yaml
  "凭据无效" / invalid credentials
      client_token was revoked. Ask admin for a new node token.
  kb_search returns nothing
      Run sync_download, then kb_reindex. Both need the workspace\ folder.

KNOWN LIMITATIONS (1.0)
  - The connect password is NOT verified; device code alone is enough.
  - ljb_exec / ljb_ssh_exec / ljb_http_request are NOT implemented:
    the agent can connect and inspect devices but cannot run commands.
