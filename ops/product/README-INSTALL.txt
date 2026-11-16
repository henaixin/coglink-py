CogLink - what is in this folder
===============================

Two kinds of package share this layout:

  CogLink-Client-<version>-<platform>   control side (MCP tools for your agent)
  CogLink-Edge-<version>-<platform>     managed endpoint (registers this machine)

Files are shared; use the ones that match your package:

  bin/                the executable (no Python needed)
  client.yaml         client config (token + center address)
  edge.yaml           edge config (center address, state/log dirs)
  mcp/                MCP entry fragments (client)
  skills/             optional Skills for skill-aware agents (client)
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
  Options:      --skills-dir <path>  --force-config  --no-mcp
  Windows:      -SkillsDir <path> -ForceConfig -NoMcp
  Re-running is safe: same version reports mode=uptodate, a newer package
  reports mode=upgrade. An existing client.yaml is kept unless --force-config.
  The installer also creates ~/.coglink-client/workspace and logs, runs
  `coglink-client doctor`, and registers every detected agent client.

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
