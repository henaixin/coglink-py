CogLink Edge (Windows)
======================

WHAT THIS IS
  A managed endpoint. It registers itself with the center and prints a
  DEVICE CODE. Send that code to your agent (WorkBuddy etc.) and it can
  connect to this machine.

HOW TO RUN
  1. Unzip this folder anywhere (e.g. C:\CogLink-Edge).
  2. Double-click  start-edge.cmd
  3. Keep the window open. Closing it = device offline.

WHAT YOU WILL SEE
  [1/2] Registering this device ...
  已登记：XXXX-XXXX-XXXX
  [2/2] Running. KEEP THIS WINDOW OPEN.

  The XXXX-XXXX-XXXX is the DEVICE CODE.

FIRST RUN vs LATER
  First run registers (uses the token compiled into the exe).
  Later runs reuse state\device.json and do NOT register again.

FILES
  bin\coglink-edge.exe   the binary (no Python needed)
  edge.yaml              config: center address, state dir, log dir
  start-edge.cmd         launcher
  state\device.json      identity file (0600). DO NOT DELETE unless resetting.
  logs\                  logs
  putty\                 PuTTY 0.85 tools used by ssh_exec (see below)

TROUBLESHOOTING
  一直连接中 / stuck connecting
      Check that https://center.example.com:10083/admin/login opens in a browser.
  缺少注册令牌 / missing enroll token
      The token inside the exe is used up or revoked. Ask admin for a new build.
  device.json 已损坏 / corrupted
      Delete state\device.json and run start-edge.cmd again (re-registers).
  端口/证书错误
      edge.yaml has tls_verify: false for the self-signed center certificate.

BUNDLED SSH (PuTTY / plink)
  The package ships PuTTY 0.85 under putty\: plink.exe, pscp.exe,
  puttygen.exe and LICENSE.txt (MIT). ssh_exec uses plink by default, so
  this machine does not need the Windows OpenSSH optional feature.
  If plink is missing or cannot run, ssh_exec falls back to the system
  OpenSSH client on PATH (ssh.exe).
  Check:    bin\coglink-edge-console.exe doctor --json   (see ssh_client)
  Version:  putty\plink.exe -V     ->     Release 0.85
  Password: read from a temporary file (-pwfile), deleted right after.
  Keys:     plink only reads PPK; the bundled puttygen converts and caches.

  Transfer files with pscp through "exec" (there is no scp tool):
    putty\pscp.exe -batch -pwfile "%TEMP%\coglink-pw.txt" ^
      -hostkey SHA256:xxxx user@host:C:/data/a.log C:\Temp\a.log
  Put the password in a temp file readable only by the current user and
  delete it in the same command. plink/pscp read PuTTY's own host-key
  store (HKCU\Software\SimonTatham\PuTTY\SshHostKeys), NOT
  ~/.ssh/known_hosts; pin a fingerprint with -hostkey instead.

  Override: COGLINK_SSH_ENGINE=openssh forces the system OpenSSH client;
            COGLINK_SSH_BIN, COGLINK_PLINK_BIN, COGLINK_PSCP_BIN and
            COGLINK_PUTTYGEN_BIN point at specific binaries.

KNOWN LIMITATIONS (1.0)
  - The connect password is NOT verified yet; the device code alone is enough.
  - ljb_exec / ljb_ssh_exec / ljb_http_request are NOT implemented:
    the agent can connect and inspect, but cannot run commands on this machine.
  - No Windows service: it runs only while this window is open.
