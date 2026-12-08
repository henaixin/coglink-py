CogLink for Apple Silicon (arm64), macOS 13.0 or later

Extract the archive to a user-writable directory. Run commands from the
extracted directory. For a v2 Edge ZIP, open "CogLink Edge.app" in Finder or
run ./coglink-edge in Terminal. For a development archive, run ./start-edge.sh.
Keep the Edge window open. Closing Terminal ends a Terminal-launched Edge
session and takes the device offline.

If Gatekeeper blocks a trusted download because it is quarantined, verify its
checksums, then clear quarantine from the extracted package directory:

    xattr -dr com.apple.quarantine .

For the v2 MCP client, use bin/coglink-client and config/client.yaml in the
extracted directory. Register the client and configure your MCP host using
AGENT-INSTALL.md from your client kit. For a development client archive, run
./try-client.sh to check the client with the bundled configuration.

Edge state and logs are under ~/Library/Application Support/CogLink/edge/.
Supported serial devices use the /dev/cu.* naming pattern.
