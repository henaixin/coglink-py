# center 的 Docker 部署

本目录是 center 的容器化交付物（R5 · P5-PKG-05）：`Dockerfile` + `compose.yaml` + `center.yaml`。

## 一、构建与启动

在**宿主机**上（需要 docker + compose）：

```bash
cd /home/corerain/software/coglink-py-server
docker build --network=host \
  --build-arg HTTP_PROXY=http://127.0.0.1:7888 \
  --build-arg HTTPS_PROXY=http://127.0.0.1:7888 \
  --build-arg NO_PROXY=localhost,127.0.0.1,docker.m.daocloud.io \
  -t coglink-center:1.0.0 \
  -f /home/corerain/env/DevForge/products/coglink-py/ops/docker/Dockerfile \
  /home/corerain/env/DevForge/products/coglink-py

docker compose up -d
```

建首个管理员（非交互）：

```bash
printf '<你的密码>\n' | docker exec -i coglink-center \
  python -m coglink.center create-user --config /etc/coglink/center.yaml \
  --username admin --role admin --password-stdin
```

> `create-admin` 只认交互输入，非交互场景用 `create-user --password-stdin`。

打开 `http://<宿主机IP>:8080/admin` 登录。

## 二、构建时踩到的三个坑（按遇到顺序）

### 坑 1：Docker Hub 被墙，基础镜像拉不下来

**现象**：`docker pull python:3.12-slim` 超时；`docker build` 报 `DeadlineExceeded`。

**解法**：基础镜像走加速地址（Dockerfile 里的 `BASE_IMAGE` 默认值）：

```dockerfile
ARG BASE_IMAGE=docker.m.daocloud.io/library/python:3.12-slim
```

本机实测可用：`docker.m.daocloud.io`、`docker.1ms.run`。
用 `--build-arg BASE_IMAGE=...` 可临时切换。

### 坑 2：`# syntax=docker/dockerfile:1` 会去 Docker Hub 拉 frontend

**现象**：Dockerfile 第一行是 `# syntax=docker/dockerfile:1` 时，build 卡在第一步就 `DeadlineExceeded`，
报错指向的正是那一行。

**原因**：BuildKit 的 frontend 镜像（`docker/dockerfile:1`）也要从 Docker Hub 拉。

**解法**：**删掉那行**，用 Docker 内置的 frontend 就够（本项目的 Dockerfile 没有用到新语法）。

### 坑 3：容器内 `pip install` 超时

**现象**：`pip install -e .` 在构建中长时间无进展，最终超时退出。

**原因**：构建容器默认走 bridge 网络，访问不到宿主机上的代理（容器内的 `127.0.0.1` 是它自己）。

**解法**：`--network=host` 让构建容器共享宿主网络，再把代理指到 `127.0.0.1:7888`：

```bash
docker build --network=host \
  --build-arg HTTP_PROXY=http://127.0.0.1:7888 \
  --build-arg HTTPS_PROXY=http://127.0.0.1:7888 \
  --build-arg NO_PROXY=localhost,127.0.0.1,docker.m.daocloud.io ...
```

`NO_PROXY` 里必须放加速镜像域名，否则拉基础镜像也会走代理。

## 三、验证（部署后照着敲）

```bash
B=http://127.0.0.1:8080
curl -s -o /dev/null -w "登录页 %{http_code}\n" $B/admin/login

RESP=$(curl -s -c /tmp/cj -X POST $B/api/v1/admin/session \
  -H 'Content-Type: application/json' \
  -d '{"username":"admin","password":"<你的密码>"}')
CSRF=$(echo "$RESP" | python3 -c 'import sys,json;print(json.load(sys.stdin)["csrf_token"])')

curl -s -b /tmp/cj -H "X-CSRF-Token: $CSRF" $B/api/v1/admin/overview
# 期望：{"tasks":{...},"devices":{...},"connections":{...},"quota":{...}}

curl -s -o /dev/null -w "未登录 /admin/tasks %{http_code}\n" $B/admin/tasks
# 期望：302（跳登录）
```

数据落点：`./data/`（`admin.db` / `forward.db` / `knowledge.db` / `secret_key` / `logs/`）。

## 四、已知限制（重要）

1. **镜像用 `pip install -e .`（可编辑安装）**：这样 `src/coglink/common/db.py` 的
   `parents[3]` 才能解析到 `/app/migrations`。**这是绕过路径 bug 的临时办法，不是修复。**
   在 R5 的 `P5-PKG-01`（资源定位三态 + migrations 入包）完成前，**这个镜像只能从这个仓库路径构建**，
   换构建上下文会因找不到迁移目录而起不来。
2. **center 没有 `/healthz`**：`HEALTHCHECK` 用 `/admin/login` 探活；`08` §八 要求的健康端点尚未实现。
3. **没有 `init` 命令**：`secret_key` 与 `center.yaml` 需要手工准备（本目录的 `center.yaml` 可直接用）。
4. **systemd 不做**：center 只以容器方式运行，`--no-service` 场景不适用。
5. **镜像未打标签规范化**：当前是 `coglink-center:1.0.0` 本地标签，未推仓库、未生成 `.md5`（属 P5-PKG-09）。
