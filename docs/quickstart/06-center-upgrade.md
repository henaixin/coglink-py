# 06 · center 升级到 2.2.0

已经在跑 2.0.0、要换成 2.2.0 时看这篇。**全新安装看 01 篇**，不要两篇混用。

核心原则只有一条：**数据目录 `data/` 和实例配置 `center.yaml` 原样搬过去，
镜像换新，schema 由程序启动时做加法迁移。** 不要重跑初始化、不要删 `data/`。

## 升级前先记录「升级前长什么样」

```bash
OLD=/home/corerain/naixin/coglink-center-2.0.0
NEW=/home/corerain/naixin/coglink-center-2.2.0
mkdir -p /home/corerain/naixin/backups

cd "$OLD"
docker compose -f compose.yaml ps
docker inspect coglink-center --format '当前镜像：{{.Config.Image}}'
```

把当前版本、容器状态、下面这条命令输出的行数**复制到工单/记事本**，升级后要对照：

```bash
docker exec -i coglink-center python - <<'PY'
import sqlite3
for db, tables in (
    ("admin.db", ["admin_user"]),
    ("forward.db", ["task"]),
    ("knowledge.db", ["principal"]),
):
    conn = sqlite3.connect(f"/data/{db}")
    for table in tables:
        count = conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        print(f"{db}.{table} = {count}")
PY
```

预期形如：

```
admin.db.admin_user = 1
forward.db.task = 12
knowledge.db.principal = 3
```

具体数字不重要，**升级前后一致**才重要。

## 第 1 步：备份（可回滚的前提）

先做一次**在线逻辑备份**（不中断服务，SQLite 用备份 API 保证一致）：

```bash
docker exec coglink-center python -m coglink.center backup /data/backups/pre-2.2.0
```

然后停容器，再做一次**冷备份**（整个 `data/` + `center.yaml`）：

```bash
cd "$OLD"
docker compose -f compose.yaml down

sudo tar -czf /home/corerain/naixin/backups/center-2.0.0-preupgrade.tar.gz \
  -C "$OLD" center.yaml data
sudo chown "$USER":"$USER" /home/corerain/naixin/backups/center-2.0.0-preupgrade.tar.gz
ls -lh /home/corerain/naixin/backups/
```

两个备份缺一不可：

- 在线备份：粒度细，用于「只想恢复某张表」
- 冷备份：目录级，用于「整机回滚」

> `data/secret_key` 在 `data/` 里，会一起备份。它决定登录会话是否有效，
> **不要单独替换或删除**。

## 第 2 步：下载并校验 2.2.0

```bash
cd /home/corerain/naixin
gh release download center-v2.2.0 --repo henaixin/coglink-py

sha256sum -c SHA256SUMS
```

全部 `OK` 才继续；出现 `FAILED` 重新下载。

```bash
if [ -e "$NEW" ]; then
  echo "$NEW 已存在，先改名或移走再继续"
else
  unzip -q CogLink-Center-2.2.0-linux-arm64.zip
  mv CogLink-Center-2.2.0-linux-arm64 "$NEW"
fi
```

x86_64 机器把文件名换成 `CogLink-Center-2.2.0-linux-amd64.zip`。

## 第 3 步：把配置和数据搬进新目录

```bash
sudo cp -a "$OLD/data/." "$NEW/data/"
if [ ! -f "$NEW/data/center.yaml" ]; then
  install -m 600 "$OLD/center.yaml" "$NEW/data/center.yaml"
fi
```

**只搬这两样**：`center.yaml` 和 `data/`。新包的 `compose.yaml`、`install.sh`、
镜像都用新目录里的，不要从旧目录复制。

对照新模板补键（**不要整份覆盖**）：

```bash
diff -u "$NEW/center.yaml.example" "$NEW/data/center.yaml" || true
```

- 只有新模板里**多出来**的键才补进 `center.yaml`
- 两边都有的键，以 `center.yaml` 的现值为准
- `tokens.edge_enroll` 必须保留原值，否则现场 edge 全部掉线
- 2.2.0 更改了令牌相关键名时，按模板把旧键的值搬到新键，旧键删掉；
  升级后立刻用新值同步 edge（见 03 篇）

确认权限：

```bash
chmod 600 "$NEW/data/center.yaml"
ls -l "$NEW/data/center.yaml" "$NEW/data/secret_key"
```

两者都应是 `-rw-------`。

## 第 4 步：启动 2.2.0

```bash
cd "$NEW"
COGLINK_CENTER_HOST_PORT=18080 bash install.sh
```

它做的是：

1. 检查 Docker / compose v2
2. 校验新包
3. 载入 2.2.0 镜像（旧镜像仍在，回滚要用，**先别 `docker image prune`**）
4. 复用 `data/secret_key`（已存在就不重建）
5. `docker compose up -d` 并等 `/admin/login` 返回 200
6. 站点包安装构建期清单。通用包校验已有 `data/center-info.yaml` 后，在服务就绪时刷新版本并保留站点身份

数据库 schema 的加法迁移在**容器启动时**执行；日志里能看到 migration 记录。
迁移失败时容器不会进入就绪状态，`install.sh` 会因等待超时报错——这时直接走第 6 步回滚。

## 第 5 步：逐项验收

**5.1 入口返回 200**

```bash
curl -s -o /dev/null -w '%{http_code}\n' https://42.4.50.11:8083/admin/login
```

`200` 即通。这次**不需要改 nginx**。

**5.2 容器与日志**

```bash
cd "$NEW"
docker compose -f compose.yaml ps
docker compose -f compose.yaml logs --tail 100 center
```

- `ps` 里 center 是 `Up`，没有反复重启
- 日志里没有 `Traceback`、`no such table`、`database is locked`

**5.3 行数与升级前一致**

```bash
docker exec -i coglink-center python - <<'PY'
import sqlite3
for db, tables in (
    ("admin.db", ["admin_user"]),
    ("forward.db", ["task"]),
    ("knowledge.db", ["principal"]),
):
    conn = sqlite3.connect(f"/data/{db}")
    for table in tables:
        count = conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        print(f"{db}.{table} = {count}")
PY
```

和第 0 步记录的数字逐行对照。**少了就是迁移出问题，立即回滚。**

**5.4 登录与功能**

浏览器打开 `https://42.4.50.11:8083/admin/login`：

- 用原账号密码能登录（`secret_key` 保留，旧会话也应仍然有效）
- 客户端列表、设备列表、任务列表都有数据
- 设备在线状态正常

**5.5 版本落位**

```bash
docker inspect coglink-center --format '{{.Config.Image}}'
grep -n "version" "$NEW/data/center-info.yaml"
```

镜像 tag 应是 `coglink-center:2.2.0`，`center-info` 的 `version` 与包版本一致。

## 第 6 步：回滚（可执行）

触发条件：容器起不来、迁移报错、行数变少、登录不了。

```bash
# 1) 停掉 2.2.0
cd "$NEW"
docker compose -f compose.yaml down

# 2) 把冷备份解回旧目录（覆盖 data/ 与 center.yaml）
sudo tar -xzf /home/corerain/naixin/backups/center-2.0.0-preupgrade.tar.gz -C "$OLD"

# 3) 旧镜像还在本机，直接拉起 2.0.0
cd "$OLD"
docker compose -f compose.yaml up -d

# 4) 验证
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:18080/admin/login
docker compose -f compose.yaml logs --tail 50 center
```

预期返回 `200`，容器 `Up`。

回滚的代价：**2.2.0 运行期间写入的新数据会丢失**（回到升级前那个时点）。
所以升级要挑低峰期，且回滚决定要早——不要带着问题跑半天再回滚。

## 第 7 步：收尾

验收通过后再做（**回滚窗口内不要做**）：

```bash
docker image prune            # 清掉不再使用的旧镜像
```

旧目录 `/home/corerain/naixin/coglink-center-2.0.0` 建议保留到下一次升级前，
它和冷备份一起构成第二道保险。

现场 edge 若因令牌键名变化掉线，按 03 篇「换令牌」同步；client 若因 CA
变化连不上，按 07 篇换包。

## 排错对照表

| 现象 | 原因 | 处理 |
|---|---|---|
| `install.sh` 等 `/admin/login` 超时 | 迁移失败或端口被占 | `docker compose logs center` 看第一条 Traceback；修不了就回滚 |
| 日志 `no such table` | 把旧 `data/` 落下了，容器建了空库 | 停容器，按第 3 步重新 `cp -a` 旧 `data/` |
| 行数变少 | 备份/拷贝不完整，或指向了空库 | 立即回滚；检查 `data/*.db` 文件大小 |
| 登录后立刻退出 | `secret_key` 被换掉 | 从冷备份恢复 `data/secret_key` |
| edge 全掉线 | `tokens.edge_enroll` 没保留 | 恢复原值并重启 center |
| 8083 打不开但 18080 正常 | nginx 回源或证书问题 | 查 nginx error log；center 本身没事 |
| 回滚后仍 500 | 数据库已被新版本写坏 | 用在线备份恢复对应库，再起 2.0.0 |
