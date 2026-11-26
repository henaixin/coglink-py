"""设备登记（`POST /api/v1/edge/enroll`）的线上模型（`05` §3.1.1）。

纯模型，无处理逻辑：入参校验在这里，落库与判定在 `center.forward.enroll`。
`install_id` 只进 center 库与审计，**不进响应**；`device_secret` 只在这个响应里出现一次。
"""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, SecretStr

__all__ = [
    "ClientEnrollRequest",
    "ClientEnrollResponse",
    "EnrollRequest",
    "EnrollResponse",
    "EnrollStatus",
]

#: `05` §3.1.1：`install_id` 是 32 位 UUID 文本；这里只限长度，不强制 UUID 格式——
#: 客户端换一种合法生成方式不该被 center 判死（`09` §九.2 最简实现）。
INSTALL_ID_MAX_LENGTH = 64
#: `05` §3.2 的 `client_version` 是自报字段，只用于排障展示。
CLIENT_VERSION_MAX_LENGTH = 64
#: R21：管理员签发的一次性客户端登记码。
CLIENT_ENROLL_CODE_PATTERN = r"^client_enroll-[0-9a-f]{32}$"


class EnrollStatus(StrEnum):
    """`05` §3.1.1：`status` 只有两个值。"""

    REGISTERED = "registered"
    ALREADY_REGISTERED = "already_registered"


class EnrollRequest(BaseModel):
    """enroll 请求体。凭据在 body 里（`05` §3.1.1 的请求样例），不在 `Authorization`。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    edge_token: SecretStr = Field(min_length=1)
    install_id: str = Field(min_length=1, max_length=INSTALL_ID_MAX_LENGTH)
    client_version: str | None = Field(default=None, max_length=CLIENT_VERSION_MAX_LENGTH)
    rotate_identity: bool = False


class EnrollResponse(BaseModel):
    """enroll 响应体。`device_secret` 用 `SecretStr` 承载，避免被 `model_dump` 直接带出去。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: EnrollStatus
    device_id: str
    device_code: str
    device_secret: SecretStr
    center_time: str

    def to_wire(self) -> dict[str, str]:
        """传输形态：唯一一处会把 `device_secret` 取明文的地方（只写进 201/200 响应）。"""
        return {
            "status": str(self.status),
            "device_id": self.device_id,
            "device_code": self.device_code,
            "device_secret": self.device_secret.get_secret_value(),
            "center_time": self.center_time,
        }


class ClientEnrollRequest(BaseModel):
    """R21 客户端登记码兑换请求。`code` 是 bearer secret，不写日志与错误。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    code: str = Field(pattern=CLIENT_ENROLL_CODE_PATTERN)
    client_version: str | None = Field(default=None, max_length=CLIENT_VERSION_MAX_LENGTH)


class ClientEnrollResponse(BaseModel):
    """R21 成功兑换结果；`client_token` 只在这个响应里出现一次。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    node_id: str
    client_token: SecretStr
    name: str

    def to_wire(self) -> dict[str, str]:
        return {
            "node_id": self.node_id,
            "client_token": self.client_token.get_secret_value(),
            "name": self.name,
        }
