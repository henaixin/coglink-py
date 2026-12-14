# CogLink Center 1.0.0

> Deprecated on 2026-12-14. Use the v2 center package's `./install.sh` for new deployments.
> Keep this v1 installer for troubleshooting and rollback of existing v1 deployments.

Self-contained deployment package. Copy this folder anywhere and run ./install.sh.
No network access is required: the container image is inside images/.

## Contents

| Path | What |
|---|---|
| install.sh | one-command deploy (load image, prepare data, start, health check) |
| uninstall.sh | stop the service; `./uninstall.sh --purge` also removes data |
| compose.yaml | docker compose definition, uses the loaded image (never builds) |
| center.yaml.example | config template; copied to center.yaml on first install |
| images/coglink-center-1.0.0.tar | docker image (344 MB unpacked) |
| data/ | created on first install: admin/forward/knowledge DBs + blobs |

## Deploy

    ./install.sh

Expected: `== OK: http://127.0.0.1:8080/admin/login (HTTP 200)`

Default admin username: `admin`. Contact the person responsible for the original deployment to obtain the administrator password through a private channel. If you sign in with the initial password, change it immediately.
Session key is stored in data/secret_key (generated on first start).

## Move / backup

The whole folder is portable. To back up: stop the service, copy `data/`, start again.
Do not split `data/` from `secret_key`: all sessions become invalid without it.

## Ports

8080 is bound to 0.0.0.0 by compose.yaml. If you need TLS, put a reverse proxy
in front (this package does not ship one) and forward to 127.0.0.1:8080.

## Known limitations

- No built-in TLS: terminate it at a reverse proxy.
- Admin pages are server-rendered; there is no SPA build step to run.
