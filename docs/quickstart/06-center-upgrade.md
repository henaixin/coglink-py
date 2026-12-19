# 06 · center 升级到 2.3.0

本篇适用于已在运行的 center。全新安装见 [01 · center 部署](01-center-deploy.md)。升级时保留实例配置和完整数据目录，用 `docker load` 和 Compose 手工启动新镜像。带 schema 变更的后续版本以 **2.3.x 补丁版本**发布，现场沿用同一流程，无需下发手写 SQL 补丁。

## `data/` 里到底有什么

| 文件 | 用途 |
|---|---|
| `center.yaml` | 实例配置和凭据。较早的部署可能把生效的配置放在实例根目录。 |
| `secret_key` | 管理员会话 cookie 的 HMAC 签名密钥，独立于三个数据库。 |
| `admin.db`、`admin.db-wal`、`admin.db-shm` | 管理员及管理平台数据。 |
| `forward.db`、`forward.db-wal`、`forward.db-shm` | 转发和任务数据。 |
| `knowledge.db`、`knowledge.db-wal`、`knowledge.db-shm` | 知识库数据。 |
| `logs/` | 实例日志。 |

**`secret_key` 必须始终为 `0600`。** center 找不到密钥时会启动失败，进程不会静默生成。替换密钥会让所有已登录管理员退出，泄露密钥则可被用来伪造登录态。不要覆盖、删除或从别的实例搬入密钥。原机升级随 `data/` 搬原件，换机迁移从该实例的备份取原件。原件意外缺失时，从该实例的备份找回。读取逻辑见 `src/coglink/common/secret_key.py`。

**2.3.0 安装器行为。** 包含 CORE-105 修订的安装器会在首次安装时自动生成 32 字节、权限为 `0600` 的 `data/secret_key`，已有文件会保留。`--check` 校验配置并提示密钥缺失，不写实例文件。最初发布的 2.3.0 ZIP 早于这项修订，全新安装请按 [部署手册 §6.1](../deployment/交付与部署手册.md#61-包与解压布局)预置密钥。已有实例升级使用原密钥，跳过 `install.sh`。

## 设置本次升级的变量

在 center 宿主机上用 Bash 执行，后续命令块共用这里定义的变量和函数。示例为 site-b，默认目标是 2.3.0。先把 `OLD` 改成旧实例实际目录。若从 2.3.0 升到 2.3.1，再将 `TARGET` 改为 `2.3.1`，对应的新目录为 `/srv/coglink/center-2.3.1`。`NEW` 必须尚不存在，`BACKUPS` 必须在两个实例目录之外。

```bash
ROOT=/srv/coglink
OLD="$ROOT/center-2.3.0"              # 改成实际旧实例目录
TARGET=2.3.0
NEW="$ROOT/center-$TARGET"
BACKUPS="$ROOT/backups"
COMPOSE="docker compose"             # 无插件的机器用 docker-compose
OLD_COMPOSE=compose.yaml             # 旧实例用安装器端口覆盖时，可能是 data/.compose.runtime.yaml
SITE_IP=42.4.50.11
SITE_PORT=8083
HOST_PORT=18080
SITE_CA=~/coglink-secrets/site-b-center-ca.crt
CONTAINER=coglink-center
DATA_DIR=/data
CONTAINER_CONFIG=/etc/coglink/center.yaml
REPO=henaixin/coglink-py

old_compose() {
  $COMPOSE --project-directory "$OLD" -f "$OLD/$OLD_COMPOSE" "$@"
}
new_compose() {
  $COMPOSE --project-directory "$NEW" -f "$NEW/compose.yaml" "$@"
}
read_counts() {
  docker exec -i "$CONTAINER" python - "$DATA_DIR" <<'PY'
import sqlite3
import sys
from pathlib import Path

for db, table in (("admin", "admin_user"), ("forward", "task"), ("knowledge", "kb_node")):
    path = Path(sys.argv[1]) / f"{db}.db"
    with sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True) as conn:
        count = conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
    print(f"{db}.db.{table} = {count}")
PY
}

if [ "$OLD" != "$NEW" ] && [ -f "$OLD/compose.yaml" ] && [ ! -e "$NEW" ]; then
  RUN=$(umask 077; mkdir -p "$BACKUPS" && mktemp -d "$BACKUPS/center-preupgrade-$(date +%Y%m%d)-XXXXXXXX") &&
    printf '本次备份目录 %s\n' "$RUN"
else
  printf '请确认 OLD 指向现有实例，且 NEW 是尚不存在的新目录。\n' >&2
fi
```

记下输出的 `RUN` 路径。另开终端回滚时，复用本节的站点变量和函数，把 `RUN` 指向原来那次升级的备份目录。命令按默认数据路径和容器名编写，自定义存储路径或挂载的实例须先按实际配置调整。每步验证通过后再继续。

## 第 0 步：记录基线

挑低峰期并暂停业务写入，直到验收结束，便于对照行数。记录版本、容器状态和三个代表表的行数。若当前镜像标签已等于目标标签，先确认实际部署版本，避免载入目标镜像时覆盖同名回滚镜像。

```bash
(
  set -eu -o pipefail
  docker inspect "$CONTAINER" --format '{{.Config.Image}}' | tee "$RUN/old-image.txt"
  test "$(cat "$RUN/old-image.txt")" != "coglink-center:$TARGET"
  compose_file=$(docker inspect "$CONTAINER" --format \
    '{{index .Config.Labels "com.docker.compose.project.config_files"}}')
  printf '旧实例使用的 Compose 文件 %s\n' "$compose_file"
  if [ "$compose_file" != "$OLD/$OLD_COMPOSE" ]; then
    printf '请将 OLD_COMPOSE 改为旧实例使用的文件，再重跑本步骤。\n' >&2
    exit 1
  fi
  old_compose ps
  docker inspect "$CONTAINER" --format \
    '{{range .Mounts}}{{if eq .Destination "'"$CONTAINER_CONFIG"'"}}{{println .Source}}{{end}}{{end}}'
  read_counts > "$RUN/rows-before.txt"
  cat "$RUN/rows-before.txt"
)
```

## 第 1 步：两种备份，缺一不可

三个库都使用 WAL（`src/coglink/common/db.py` 的 `PRAGMA journal_mode = WAL`）。运行中直接 `cp` `.db` 会漏掉仍在 `-wal` 里的已提交页，复制出来的库能打开，数据却可能停留在几分钟前。`src/coglink/center/backup.py` 因此要求在线备份使用 SQLite backup API。

### 在线逻辑备份（不停服）

备份归档含 `manifest.json`、`databases/` 和 `etc/`。用 `--config` 指定正在使用的配置，用 `--etc-dir` 只归档暂存的 `center.yaml` 和原 `secret_key`，避免默认把整个数据目录连同备份工作文件一起归档。归档从容器拷到本次备份目录，再检查清单、三库、配置和密钥是否齐全。备份含凭据，请限制访问。

```bash
(
  set -eu
  umask 077
  docker exec "$CONTAINER" sh -eu -c '
    umask 077
    etc=$(mktemp -d)
    trap '\''rm -f -- "$etc/center.yaml" "$etc/secret_key"; rmdir "$etc"'\'' EXIT
    install -m 600 "$2" "$etc/center.yaml"
    install -m 600 "$1/secret_key" "$etc/secret_key"
    python -m coglink.center backup "$1/backups/pre-$3/online.tar.gz" \
      --config "$2" --etc-dir "$etc"
  ' sh "$DATA_DIR" "$CONTAINER_CONFIG" "$TARGET"
  docker cp "$CONTAINER:$DATA_DIR/backups/pre-$TARGET/online.tar.gz" "$RUN/online.tar.gz"
  chmod 600 "$RUN/online.tar.gz"
  tar -tzf "$RUN/online.tar.gz" > "$RUN/online-files.txt"
  for member in manifest.json databases/admin.db databases/forward.db databases/knowledge.db \
      etc/center.yaml etc/secret_key; do
    grep -Fx "coglink-backup/$member" "$RUN/online-files.txt"
  done
)
```

### 停机冷备份（用于整机回滚）

先 `down`，待所有连接正常关闭后，SQLite 通常会把 WAL checkpoint 回主库，`-wal`、`-shm` 通常会消失或归零。若它们仍在，随目录归档。不要逐个手抄三个主库、六个 WAL/SHM 文件和密钥。冷备份保留整个 `data/`，以及旧版可能放在根目录的 `center.yaml`。失败时用 `old_compose up -d` 恢复旧服务，修正问题后再备份。

```bash
(
  set -eu
  old_compose down
  containers=$(old_compose ps -q)
  test -z "$containers"
  paths=(data)
  if [ -f "$OLD/center.yaml" ]; then paths+=(center.yaml); fi
  sudo bash -c 'umask 077; tar -czf "$1" -C "$2" "${@:3}"' bash \
    "$RUN/cold.tar.gz" "$OLD" "${paths[@]}"
  sudo tar -tzf "$RUN/cold.tar.gz" > "$RUN/cold-files.txt"
  grep -Ex '(data/)?center\.yaml' "$RUN/cold-files.txt"
  for member in admin.db forward.db knowledge.db secret_key; do
    grep -Fx "data/$member" "$RUN/cold-files.txt"
  done
)
```

## 第 2 步：解包并校验

按本机架构下载 ZIP，只校验 `SHA256SUMS` 中与该 ZIP 对应的条目。校验通过后解压，再校验包内文件。包的布局见[交付与部署手册 §6.1](../deployment/交付与部署手册.md#61-包与解压布局)。

```bash
(
  set -eu -o pipefail
  case $(uname -m) in
    x86_64) arch=amd64 ;;
    aarch64|arm64) arch=arm64 ;;
    *) printf '不支持的架构\n' >&2; exit 1 ;;
  esac
  package="CogLink-Center-$TARGET-linux-$arch"
  test ! -e "$NEW"
  stage=$(mktemp -d "$RUN/release-XXXXXXXX")
  cd "$stage"
  gh release download "center-v$TARGET" --repo "$REPO" \
    --pattern SHA256SUMS --pattern "$package.zip"
  awk -v zip="$package.zip" '$2 == zip || $2 == "*" zip {print; count++}
    END {exit count != 1}' SHA256SUMS > selected.sha256
  sha256sum -c selected.sha256
  unzip -q "$package.zip"
  (cd "$package" && sha256sum -c SHA256SUMS)
  mv -T --no-clobber "$package" "$NEW"
  test ! -e "$package" && test -f "$NEW/compose.yaml"
)
```

## 第 3 步：搬配置与数据

`cp -a "$OLD/data/." "$NEW/data/"` 的点号不能省，隐藏文件也要搬。新包 Compose 挂载 `data/center.yaml`。命令优先复制旧目录中的 `data/center.yaml`，缺少时再复制根目录的 `center.yaml`。如果两处都有配置且第 0 步显示实际挂载的是根目录文件，执行后用该文件覆盖新目录的 `data/center.yaml`，权限保持 `0600`。新目录使用包内的 `compose.yaml` 和镜像。

```bash
(
  set -eu
  sudo cp -a "$OLD/data/." "$NEW/data/"
  if sudo test -f "$OLD/data/center.yaml"; then
    sudo install -m 600 "$OLD/data/center.yaml" "$NEW/data/center.yaml"
  else
    sudo install -m 600 "$OLD/center.yaml" "$NEW/data/center.yaml"
  fi
  sudo test -s "$NEW/data/secret_key"
  sudo cmp "$OLD/data/secret_key" "$NEW/data/secret_key"
  test "$(sudo stat -c '%a' "$NEW/data/secret_key")" = 600
  sudo stat -c '%a %n' "$NEW/data/center.yaml" "$NEW/data/secret_key"
)
```

在宿主机对照 `NEW` 下的 `center.yaml.example`，仅补齐所需的新键。若令牌配置键名变化，将原值移到模板对应的键并去掉旧键。保留 `tokens.edge_enroll` 的原值、实际 `server.public_url` 和原实例的凭据。确认三库、日志和密钥的配置指向 `data/` 的容器内挂载位置。若密钥权限校验失败，确认它是原件后将权限设为 `0600` 再继续。不要把包含凭据的配置差异贴到工单。

## 第 4 步：启动并自动迁移

升级**不跑 `install.sh`**，按交付与部署手册 §6.2 手工 `docker load` 并启动。下例用站点端口替换新包默认的 `8080:8080`，沿用现有 nginx 回源。

```bash
(
  set -eu
  set -- "$NEW"/images/coglink-center-"$TARGET"-linux-*.tar
  test "$#" -eq 1
  test -f "$1"
  docker load -i "$1"
  sed -i "s/ports: \[\"8080:8080\"\]/ports: [\"$HOST_PORT:8080\"]/" "$NEW/compose.yaml"
  grep -F "ports: [\"$HOST_PORT:8080\"]" "$NEW/compose.yaml"
  new_compose up -d
  new_compose ps
)
```

### 数据库结构变更怎么升级

- 容器启动时，`src/coglink/center/runtime.py` 依次对 forward、admin、knowledge 三库执行 `migrate()`，运维无需执行迁移 SQL。
- 开发者在 `migrations/center_admin/`、`migrations/center_forward/` 或 `migrations/center_knowledge/` 添加 `000N_描述.sql`。版本前缀必须是四位数字，命名不合规时 `discover_migrations()` 会报错。
- 每个库本次待执行的迁移共用一个 `BEGIN IMMEDIATE` 事务。库内任一语句失败，整个事务回滚，该库的 `schema_version` 不前进。脚本内不要写 `BEGIN` 或 `COMMIT`。三个库分别提交，启动失败时前面的库可能已经迁移成功。
- 修改列类型按 [SQLite 十二步法](https://www.sqlite.org/lang_altertable.html#making_other_kinds_of_table_schema_changes)在迁移中重建表。先建新表，再搬数据，最后删旧表并把新表改成原名，同时按需重建索引、触发器和视图。事务由迁移框架管理。

## 第 5 步：验收

等容器就绪后检查 HTTPS 登录页、容器状态和行数。`ps` 应显示 center 持续运行，日志里应无 `Traceback`、`no such table`、`database is locked`。行数减少先查日志并按第 6 步回滚。

```bash
(
  set -eu
  new_compose ps
  new_compose logs --tail 100 center
  test "$(docker inspect "$CONTAINER" --format '{{.Config.Image}}')" = "coglink-center:$TARGET"
  code=$(curl -sS --max-time 10 --cacert "$SITE_CA" -o /dev/null -w '%{http_code}' \
    "https://$SITE_IP:$SITE_PORT/admin/login")
  printf '站点登录页 HTTP %s\n' "$code"
  test "$code" = 200
  read_counts > "$RUN/rows-after.txt"
  diff -u "$RUN/rows-before.txt" "$RUN/rows-after.txt" && cat "$RUN/rows-after.txt"
)
```

在浏览器打开同一登录页，确认原管理员账号能登录，客户列表、设备列表和任务列表有数据，设备在线状态正常。若确实更换了 edge 登记令牌，按 [03 · edge 令牌与重打包](03-edge-token-and-rebuild.md)同步；若更换了 CA，按 [07 · client 升级](07-client-upgrade.md)同步。仍通过 `data/center-info.yaml` 导出下游包的站点，验收后单独更新其中的版本。回滚窗口内保留旧目录、旧镜像和两份备份。

## 第 6 步：迁移失败时回滚

**没有降级保护。** `src/coglink/common/db.py` 只跳过版本号 `<= current` 的迁移，旧镜像连到新版迁过的库时，迁移框架不会报错。**回滚必须恢复升级前的备份，不能只换回旧镜像。** 升级后写入的数据会随回滚丢失。

新容器迟迟未就绪或反复重启时，先看第一条 `Traceback`。迁移报错，或确认行数减少、核心功能异常时，停下新版，用冷备份恢复旧实例。先移走旧目录里的 `data/` 再解包，避免归档里没有的文件（如残留 WAL）混入恢复目录。

```bash
new_compose logs --tail 100 center
new_compose ps
```

```bash
(
  set -eu
  sudo tar -tzf "$RUN/cold.tar.gz" >/dev/null
  new_compose down
  old_compose down
  parked=$(sudo mktemp -d "$OLD/data-before-restore-XXXXXXXX")
  if [ -d "$OLD/data" ]; then sudo mv "$OLD/data" "$parked/data"; fi
  sudo tar -xzf "$RUN/cold.tar.gz" -C "$OLD"
  old_compose up -d
  for attempt in {1..15}; do
    code=$(curl -s --max-time 2 -o /dev/null -w '%{http_code}' \
      "http://127.0.0.1:$HOST_PORT/admin/login" || true)
    if [ "$code" = 200 ]; then break; fi
    sleep 2
  done
  printf '旧实例登录页 HTTP %s\n' "$code"
  test "$code" = 200
)
```

确认返回 `200` 后，用 `old_compose ps`、`old_compose logs --tail 50 center` 和 `read_counts` 对照基线。若回滚后仍返回 `500`，先查日志定位原因。如确认只有某个库损坏，可从升级前的在线备份恢复该库。内置 `restore` 会恢复三个库和 `etc/`，单库恢复时仅提取对应的数据库文件。下面以 `forward` 为例，确认故障库后将 `db` 改为 `admin` 或 `knowledge`。该库会回到在线备份的时点。

```bash
(
  set -eu
  db=forward
  case $db in admin|forward|knowledge) ;; *) exit 1 ;; esac
  old_compose down
  parked=$(sudo mktemp -d "$OLD/$db-before-restore-XXXXXXXX")
  sudo sh -c 'umask 077; tar -xOzf "$1" "$2" > "$3"' sh \
    "$RUN/online.tar.gz" "coglink-backup/databases/$db.db" "$parked/restored.db"
  sudo python3 - "$parked/restored.db" "$RUN/online.tar.gz" "$db" <<'PY'
import json
import sqlite3
import sys
import tarfile
from pathlib import Path

path, archive, db = sys.argv[1:]
with tarfile.open(archive, "r:gz") as bundle:
    manifest = json.load(bundle.extractfile("coglink-backup/manifest.json"))
with sqlite3.connect(f"{Path(path).as_uri()}?mode=ro", uri=True) as conn:
    if conn.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
        raise SystemExit("数据库完整性校验失败")
    row = conn.execute("SELECT value FROM schema_meta WHERE key = 'schema_version'").fetchone()
    if row is None or int(row[0]) != manifest["databases"][db]["schema_version"]:
        raise SystemExit("schema_version 与备份清单不一致")
PY
  target="$OLD/data/$db.db"
  sudo chown --reference="$target" "$parked/restored.db"
  sudo chmod --reference="$target" "$parked/restored.db"
  sudo cp -a "$target" "$parked/$db.db"
  for suffix in -wal -shm; do
    if sudo test -e "$target$suffix"; then sudo mv "$target$suffix" "$parked/$db.db$suffix"; fi
  done
  sudo mv -f "$parked/restored.db" "$target"
  old_compose up -d
  old_compose ps
)
```

待服务就绪后，重新检查登录页返回 `200` 并核对该库的业务数据。另两个库和 `secret_key` 继续使用冷备份中恢复的版本。
