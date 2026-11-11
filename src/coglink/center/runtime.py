"""center 进程内的库句柄、单写者与在线连接表（`04` §8.5）。

`04` §8.5：三库都使用 WAL、单写者、`busy_timeout`；`04` §8.6：空库首次启动执行 schema v1。
因此启动时就建**三个**库：forward（身份与登记）、admin（凭据、审计与幂等）、knowledge。
knowledge 面本身属 P3，本轮只把库按 schema v1 建出来，不建写队列、不注册任何路由——
「建库」和「接入业务」是两件事，少建一个库会让 `--only=knowledge` 与备份脚本在 R3 开工
第一天就撞上一个空路径。

**两个库各自一条写队列**：`04` §八.5 要求逐库单写者，跨库共用一个队列会把两面的写互相阻塞，
也让「admin 失败不影响转发面」这条隔离失效。
"""

from __future__ import annotations

from pathlib import Path

from coglink.center.forward.registry import ConnectionRegistry
from coglink.common.config import CenterConfig
from coglink.common.db import Database, SingleWriter, default_migrations_dir
from coglink.common.log import configure_logging


class CenterRuntime:
    """一个 center 进程持有的运行期资源。"""

    def __init__(self, config: CenterConfig) -> None:
        self.config = config
        self.forward = Database(
            path=Path(config.storage.forward_db),
            migrations_dir=default_migrations_dir("center_forward"),
        )
        self.forward_writer = SingleWriter(self.forward, name="center-forward")
        self.admin = Database(
            path=Path(config.storage.admin_db),
            migrations_dir=default_migrations_dir("center_admin"),
        )
        self.admin_writer = SingleWriter(self.admin, name="center-admin")
        # knowledge 库只建不接：没有写队列（无写者即无写），R3 再按知识库面需要接入。
        self.knowledge = Database(
            path=Path(config.storage.knowledge_db),
            migrations_dir=default_migrations_dir("center_knowledge"),
        )
        self.registry = ConnectionRegistry()

    async def start(self) -> None:
        # 日志出口先于迁移就位：`08` §八 要的是「排障按 request_id 串联」，
        # 而第一条值得一看的日志正是「迁移到哪一版」。
        configure_logging(
            component="center",
            level=self.config.logging.level,
            log_dir=self.config.logging.dir,
        )
        self.forward.migrate()
        self.admin.migrate()
        self.knowledge.migrate()
        await self.forward_writer.start()
        await self.admin_writer.start()

    async def close(self) -> None:
        await self.forward_writer.close()
        await self.admin_writer.close()
