"""center 的本地签名密钥（`08` §三/§九、`specs/R4-P4.md` 注 11）。

`/etc/coglink/secret_key` 是 center 安装时生成的一次性密钥，用于会话 cookie 签名。
它**不在数据库里**，因此：

- 换机只搬三个 `.db` 时，新机必须有自己的密钥；旧浏览器会话随之失效（DB-008）；
- 备份 `/etc/coglink` 会把它一起带走，整机迁移后旧会话仍然有效（DB-007）；
- 文件缺失时**启动失败**并给出明确路径，绝不静默生成新密钥：静默生成会让全部
  在线会话无声失效，且排障时无从解释「为什么大家都被登出了」。
"""

from __future__ import annotations

from pathlib import Path

__all__ = ["SecretKeyError", "load_secret_key"]


class SecretKeyError(Exception):
    """启动期缺少或读到空 `secret_key`。消息直接面向运维。"""

    def __init__(self, path: Path, reason: str) -> None:
        self.path = path
        self.reason = reason
        if path == Path("/data/secret_key") and reason == "文件不存在":
            hint = "重跑 ./install.sh 会补齐 data/secret_key（已有则保留），或从备份恢复原密钥"
        else:
            hint = f"请从备份恢复 {path}，或按安装文档准备密钥"
        super().__init__(
            f"center 启动失败：签名密钥不可用（{path}）：{reason}。"
            f"{hint}。Center 不会自动生成新密钥"
        )


def load_secret_key(path: str | Path) -> bytes:
    """读取密钥字节；缺失或空文件都抛 `SecretKeyError`。"""
    key_path = Path(path)
    try:
        data = key_path.read_bytes()
    except FileNotFoundError as exc:
        raise SecretKeyError(key_path, "文件不存在") from exc
    except OSError as exc:
        raise SecretKeyError(key_path, f"无法读取：{exc}") from exc
    if not data.strip():
        raise SecretKeyError(key_path, "文件为空")
    return data
