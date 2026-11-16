CogLink - what is in this folder
===============================

Two kinds of package share this layout:

  CogLink-Client-<version>-<platform>   control side (MCP tools for your agent)
  CogLink-Edge-<version>-<platform>     managed endpoint (registers this machine)

Files are shared; use the ones that match your package:

  bin/                the executable (no Python needed)
  client.yaml         client config (token + center address)
  edge.yaml           edge config (center address, state/log dirs)
  mcp/                MCP entry fragment; the agent merges it (client)
  skills/             Skills; the agent copies them to its own dir (client)
  workspace/          working copy used by sync_submit (client)
  install.sh          client installer (Linux/macOS)
  install.ps1         client installer (Windows)
  uninstall.sh        client uninstaller (Linux/macOS)
  uninstall.ps1       client uninstaller (Windows)
  try-client.sh       client self-check without installing (Linux/macOS)
  try-client.cmd      client self-check without installing (Windows)
  start-edge.sh       edge launcher (Linux/macOS)
  start-edge.cmd      edge launcher (Windows)
  AGENT-INSTALL.md    install protocol written for an agent
  LICENSE, THIRD-PARTY-NOTICES.md

CLIENT - quick test (no installation)
  Linux/macOS:  bash ./try-client.sh
  Windows:      double-click try-client.cmd
  Expect: "MCP tool surface: 17 tools" and "result: ok"

CLIENT - install
  Linux/macOS:  bash ./install.sh
  Windows:      powershell -ExecutionPolicy Bypass -File .\install.ps1
  Options:      --skills-dir <path>  --mcp-target <name>  --force-config
  Windows:      -SkillsDir <path> -McpTarget <name> -ForceConfig
  Re-running is safe: same version reports mode=uptodate, a newer package
  reports mode=upgrade. An existing client.yaml is kept unless --force-config.
  The installer creates ~/.coglink-client/workspace and logs, runs
  `coglink-client doctor`, then prints AGENT ACTION REQUIRED. It does NOT copy
  skills into any agent directory and does NOT write any agent MCP config:
  the agent applies skills/ and mcp/coglink.mcp.json itself, following its own
  directory conventions. If a coglink-client process is running the binary is
  not replaced and the status line says PARTIAL (binary not replaced).

EDGE - run
  Linux/macOS:  bash ./start-edge.sh
  Windows:      double-click start-edge.cmd
  Keep the window open. The first run enrolls the device and prints a
  DEVICE CODE; send that code to the agent. Closing the window = offline.

FILES USED BY EACH KIND
  Client: bin/, client.yaml, mcp/, skills/, workspace/, install.*, uninstall.*,
          try-client.*
  Edge:   bin/, edge.yaml, start-edge.*
  install.*/uninstall.* only apply to the client package. If you run them from
  an edge package they stop with "package is incomplete: client.yaml is missing".
