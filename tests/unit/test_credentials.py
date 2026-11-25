"""P1-03：凭据存储抽象、secret 哈希/校验、三模式与内存回退。

判据来源：
- `11` §2.1：`token_store` 三值（`keyring` | `file` | `inline`）与各自的存放位置、权限要求。
- `11` §一「密钥」：只存哈希或系统安全存储引用；不存明文。
- `05` §3.1：`device_secret` 是 32 字节随机数的 base64url；center 只存哈希，恒定时间比较。
- `11` §2.1「旧字段门禁」（由 `tests/unit/test_config.py` 覆盖，随本包一起验收）。
"""

from __future__ import annotations

import base64
import os
import re
import stat
from pathlib import Path

import pytest

from coglink.common.config import ClientCredentials
from coglink.common.credentials import (
    CredentialError,
    FileTokenStore,
    InlineTokenStore,
    KeyringTokenStore,
    MemoryTokenStore,
    Secret,
    generate_secret,
    hash_secret,
    load_client_token,
    open_token_store,
    verify_secret,
)

TOKEN = "s3cr3t-client-token-value"
REF = "keyring:coglink/client-token"


def _creds(**kwargs: object) -> ClientCredentials:
    payload: dict[str, object] = {"token_store": "keyring", "client_token_ref": REF}
    payload.update(kwargs)
    return ClientCredentials.model_validate(payload)


# ------------------------------------------------------------------ Secret


def test_secret_never_shows_plaintext() -> None:
    """`11` §一：不存明文，更不能在日志里漏出来。"""
    secret = Secret(TOKEN)
    assert TOKEN not in repr(secret)
    assert TOKEN not in str(secret)
    assert TOKEN not in f"{secret}"
    assert TOKEN not in "{}".format(secret)  # noqa: UP032 - 显式检查 format 协议
    assert secret.reveal() == TOKEN


def test_secret_repr_is_stable_for_logs() -> None:
    assert repr(Secret("a")) == repr(Secret("b"))
    assert "Secret(" in repr(Secret("a"))


def test_secret_equality_is_value_based() -> None:
    assert Secret(TOKEN) == Secret(TOKEN)
    assert Secret(TOKEN) != Secret(TOKEN + "x")


def test_secret_does_not_equal_plain_string() -> None:
    """避免 `secret == "明文"` 在比较时被意外放宽。"""
    assert Secret(TOKEN) != TOKEN


def test_secret_rejects_empty_value() -> None:
    with pytest.raises(ValueError, match="不能为空"):
        Secret("")


def test_secret_is_not_hashable() -> None:
    """值相等但不可哈希：防止被塞进 set/dict 当键后泄露或撞键。"""
    with pytest.raises(TypeError):
        {Secret(TOKEN): 1}


# ------------------------------------------------------------ 生成与哈希


def test_generate_secret_is_32_bytes_base64url() -> None:
    """`05` §3.1.1：`device_secret` = 32 字节随机数的 base64url。"""
    secret = generate_secret()
    raw = secret.reveal()
    assert re.fullmatch(r"[A-Za-z0-9_-]+", raw)
    assert len(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))) == 32


def test_generate_secret_is_unique() -> None:
    assert len({generate_secret().reveal() for _ in range(100)}) == 100


def test_hash_secret_is_argon2id() -> None:
    digest = hash_secret(Secret(TOKEN))
    assert digest.startswith("$argon2id$v=19$")
    assert TOKEN not in digest


def test_hash_secret_uses_fresh_salt() -> None:
    assert hash_secret(Secret(TOKEN)) != hash_secret(Secret(TOKEN))


def test_hash_secret_accepts_plain_string() -> None:
    assert verify_secret(hash_secret(TOKEN), TOKEN) is True


def test_verify_secret_accepts_correct_value() -> None:
    assert verify_secret(hash_secret(Secret(TOKEN)), Secret(TOKEN)) is True


def test_verify_secret_rejects_wrong_value() -> None:
    assert verify_secret(hash_secret(Secret(TOKEN)), Secret(TOKEN + "x")) is False


def test_verify_secret_rejects_empty_candidate() -> None:
    assert verify_secret(hash_secret(Secret(TOKEN)), "") is False


@pytest.mark.parametrize(
    "bad_hash",
    ["", "not-a-hash", "$argon2id$v=19$broken", "$2b$12$" + "x" * 53, "$argon2id$"],
)
def test_verify_secret_returns_false_on_corrupt_hash(bad_hash: str) -> None:
    """库里的哈希被写坏时返回 False，不抛异常——否则登录路径会 500。"""
    assert verify_secret(bad_hash, Secret(TOKEN)) is False


def test_verify_secret_handles_unicode() -> None:
    secret = Secret("密码-🔑-ünïcode")
    assert verify_secret(hash_secret(secret), secret) is True


# --------------------------------------------------------------- 文件存储


def _write_mode(path: Path, mode: int) -> None:
    path.chmod(mode)


def test_file_store_saves_with_0600(tmp_path: Path) -> None:
    """`11` §2.1：`file` 模式的 `client.token` 权限必须是 0600。"""
    store = FileTokenStore(tmp_path)
    store.save(REF, Secret(TOKEN))
    path = tmp_path / "client.token"
    assert path.read_text(encoding="utf-8").strip() == TOKEN
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_file_store_failed_replace_keeps_old_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FileTokenStore(tmp_path)
    store.save(REF, Secret(TOKEN))
    path = tmp_path / "client.token"

    def fail_replace(source: object, target: object) -> None:
        raise OSError("injected replace failure")

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(OSError, match="injected"):
        store.save(REF, Secret("replacement-token"))

    assert path.read_text(encoding="utf-8").strip() == TOKEN
    assert not list(tmp_path.glob(".client.token.*"))


def test_file_store_loads_back(tmp_path: Path) -> None:
    store = FileTokenStore(tmp_path)
    store.save(REF, Secret(TOKEN))
    loaded = store.load(REF)
    assert loaded is not None
    assert loaded.reveal() == TOKEN


def test_file_store_missing_file_returns_none(tmp_path: Path) -> None:
    assert FileTokenStore(tmp_path).load(REF) is None


def test_file_store_rejects_loose_permissions(tmp_path: Path) -> None:
    path = tmp_path / "client.token"
    path.write_text(TOKEN, encoding="utf-8")
    _write_mode(path, 0o644)

    with pytest.raises(CredentialError, match="0600"):
        FileTokenStore(tmp_path).load(REF)


def test_file_store_accepts_symlink_to_0600_file(tmp_path: Path) -> None:
    """软链本身不检查权限，检查的是它指向的文件。"""
    target = tmp_path / "real.token"
    target.write_text(TOKEN, encoding="utf-8")
    _write_mode(target, 0o600)
    link = tmp_path / "client.token"
    link.symlink_to(target)

    loaded = FileTokenStore(tmp_path).load(REF)
    assert loaded is not None
    assert loaded.reveal() == TOKEN


def test_file_store_rejects_empty_file(tmp_path: Path) -> None:
    path = tmp_path / "client.token"
    path.write_text("   \n", encoding="utf-8")
    _write_mode(path, 0o600)

    with pytest.raises(CredentialError, match="为空"):
        FileTokenStore(tmp_path).load(REF)


def test_file_store_delete_is_idempotent(tmp_path: Path) -> None:
    store = FileTokenStore(tmp_path)
    store.save(REF, Secret(TOKEN))
    store.delete(REF)
    assert not (tmp_path / "client.token").exists()
    store.delete(REF)  # 再删一次不报错


def test_file_store_does_not_leak_in_repr(tmp_path: Path) -> None:
    store = FileTokenStore(tmp_path)
    store.save(REF, Secret(TOKEN))
    assert TOKEN not in repr(store)


def test_file_store_ignores_ref(tmp_path: Path) -> None:
    """`11` §2.1：文件固定叫 `client.token`，与 ref 无关。"""
    store = FileTokenStore(tmp_path)
    store.save("anything", Secret(TOKEN))
    assert store.load("another-ref") is not None


# --------------------------------------------------------------- inline 模式


def test_inline_store_reads_config_token() -> None:
    store = InlineTokenStore(Secret(TOKEN))
    loaded = store.load(REF)
    assert loaded is not None
    assert loaded.reveal() == TOKEN


def test_inline_store_without_token_returns_none() -> None:
    assert InlineTokenStore(None).load(REF) is None


def test_inline_store_refuses_write() -> None:
    """inline 的值来自配置文件；在运行期回写配置等于绕过 0600 检查。"""
    with pytest.raises(CredentialError, match="inline"):
        InlineTokenStore(Secret(TOKEN)).save(REF, Secret("new"))


def test_inline_store_never_leaks_in_repr() -> None:
    assert TOKEN not in repr(InlineTokenStore(Secret(TOKEN)))


# --------------------------------------------------------------- 内存回退


def test_memory_store_round_trip() -> None:
    store = MemoryTokenStore()
    store.save(REF, Secret(TOKEN))
    loaded = store.load(REF)
    assert loaded is not None
    assert loaded.reveal() == TOKEN
    store.delete(REF)
    assert store.load(REF) is None


def test_memory_store_does_not_persist_across_instances() -> None:
    first = MemoryTokenStore()
    first.save(REF, Secret(TOKEN))
    assert MemoryTokenStore().load(REF) is None


def test_memory_store_never_leaks_in_repr() -> None:
    store = MemoryTokenStore()
    store.save(REF, Secret(TOKEN))
    assert TOKEN not in repr(store)


# --------------------------------------------------------------- keyring 模式


def test_keyring_store_parses_entry_name(monkeypatch: pytest.MonkeyPatch) -> None:
    """`11` §2.1 只给条目名 `coglink/client-token`；keyring 需要 (service, user) 两段。"""
    seen: dict[str, str] = {}

    def fake_get(service: str, user: str) -> str | None:
        seen["service"] = service
        seen["user"] = user
        return TOKEN

    monkeypatch.setattr("coglink.common.credentials.keyring.get_password", fake_get)
    loaded = KeyringTokenStore().load(REF)
    assert loaded is not None
    assert loaded.reveal() == TOKEN
    assert seen == {"service": "coglink", "user": "client-token"}


def test_keyring_store_accepts_ref_without_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "coglink.common.credentials.keyring.get_password", lambda service, user: TOKEN
    )
    assert KeyringTokenStore().load("coglink/client-token") is not None


def test_keyring_store_without_slash_uses_whole_ref(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, str] = {}

    def fake_get(service: str, user: str) -> str | None:
        seen["service"] = service
        seen["user"] = user
        return None

    monkeypatch.setattr("coglink.common.credentials.keyring.get_password", fake_get)
    KeyringTokenStore().load("plain-entry")
    assert seen["service"] == "plain-entry"
    assert seen["user"] == "client-token"


def test_keyring_store_save_and_delete(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(
        "coglink.common.credentials.keyring.set_password",
        lambda service, user, value: calls.append(("set", service, user, value)),
    )
    monkeypatch.setattr(
        "coglink.common.credentials.keyring.delete_password",
        lambda service, user: calls.append(("delete", service, user)),
    )

    store = KeyringTokenStore()
    store.save(REF, Secret(TOKEN))
    store.delete(REF)
    assert calls == [
        ("set", "coglink", "client-token", TOKEN),
        ("delete", "coglink", "client-token"),
    ]


def test_keyring_store_wraps_backend_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    import keyring.errors

    def boom(service: str, user: str) -> str | None:
        raise keyring.errors.KeyringError("dbus 不可用")

    monkeypatch.setattr("coglink.common.credentials.keyring.get_password", boom)
    with pytest.raises(CredentialError, match="钥匙串"):
        KeyringTokenStore().load(REF)


def test_keyring_store_empty_value_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("coglink.common.credentials.keyring.get_password", lambda service, user: "")
    assert KeyringTokenStore().load(REF) is None


# ------------------------------------------------------------ store 选择


def test_open_store_file_mode(tmp_path: Path) -> None:
    store = open_token_store(_creds(token_store="file", client_token_ref=None), config_dir=tmp_path)
    assert isinstance(store, FileTokenStore)


def test_open_store_inline_mode(tmp_path: Path) -> None:
    """`11` §2.1：inline 是临时排障手段，启动时必须打 warnings。"""
    with pytest.warns(UserWarning, match="明文"):
        store = open_token_store(
            _creds(token_store="inline", client_token_ref=None, token=TOKEN), config_dir=tmp_path
        )
    assert isinstance(store, InlineTokenStore)


def test_open_store_keyring_mode(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    class _Backend:
        pass

    monkeypatch.setattr("coglink.common.credentials.keyring.get_keyring", lambda: _Backend())
    store = open_token_store(_creds(), config_dir=tmp_path)
    assert isinstance(store, KeyringTokenStore)


def test_open_store_falls_back_to_memory_when_keyring_unavailable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`11` §2.1：无钥匙串的机器不能因此起不来，但要显式告警。"""
    from keyring.backends import fail

    monkeypatch.setattr("coglink.common.credentials.keyring.get_keyring", lambda: fail.Keyring())
    with pytest.warns(UserWarning, match="内存"):
        store = open_token_store(_creds(), config_dir=tmp_path)
    assert isinstance(store, MemoryTokenStore)


def test_open_store_rewarns_on_keyring_exception(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def boom() -> object:
        raise RuntimeError("no backend")

    monkeypatch.setattr("coglink.common.credentials.keyring.get_keyring", boom)
    with pytest.warns(UserWarning, match="内存"):
        assert isinstance(open_token_store(_creds(), config_dir=tmp_path), MemoryTokenStore)


def test_inline_without_token_cannot_even_be_loaded(tmp_path: Path) -> None:
    """`token_store=inline` 却没有 `token` 时，P0-03 的配置校验就先挡住了。"""
    with pytest.raises(ValueError, match="credentials.token_store=inline"):
        ClientCredentials.model_validate({"token_store": "inline"})


# ------------------------------------------------------- 取用 client_token


def test_load_client_token_from_file(tmp_path: Path) -> None:
    FileTokenStore(tmp_path).save(REF, Secret(TOKEN))
    token = load_client_token(
        _creds(token_store="file", client_token_ref=None), config_dir=tmp_path
    )
    assert token.reveal() == TOKEN


def test_load_client_token_from_inline(tmp_path: Path) -> None:
    credentials = _creds(token_store="inline", client_token_ref=None, token=TOKEN)
    with pytest.warns(UserWarning, match="明文"):
        token = load_client_token(credentials, config_dir=tmp_path)
    assert token.reveal() == TOKEN


def test_load_client_token_missing_points_at_init(tmp_path: Path) -> None:
    """缺 token 时给出可执行的下一步，而不是「unauthorized」。"""
    with pytest.raises(CredentialError) as exc:
        load_client_token(_creds(token_store="file", client_token_ref=None), config_dir=tmp_path)
    message = str(exc.value)
    assert "client.token" in message
    assert "init" in message


def test_load_client_token_keyring_miss(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("coglink.common.credentials.keyring.get_password", lambda s, u: None)
    monkeypatch.setattr("coglink.common.credentials.keyring.get_keyring", lambda: object())
    with pytest.raises(CredentialError, match="client_token_ref"):
        load_client_token(_creds(), config_dir=tmp_path)


def test_credential_error_is_not_a_bare_exception_message() -> None:
    error = CredentialError("x", hint="先执行 init")
    assert "先执行 init" in str(error)


def test_inline_store_refuses_delete() -> None:
    with pytest.raises(CredentialError, match="inline"):
        InlineTokenStore(Secret(TOKEN)).delete(REF)


def test_keyring_store_repr_has_no_secret() -> None:
    assert repr(KeyringTokenStore()) == "KeyringTokenStore()"


def test_keyring_store_save_wraps_backend_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    import keyring.errors

    def boom(service: str, user: str, value: str) -> None:
        raise keyring.errors.KeyringError("只读后端")

    monkeypatch.setattr("coglink.common.credentials.keyring.set_password", boom)
    with pytest.raises(CredentialError, match="写入"):
        KeyringTokenStore().save(REF, Secret(TOKEN))


def test_keyring_store_delete_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    import keyring.errors

    def missing(service: str, user: str) -> None:
        raise keyring.errors.PasswordDeleteError("没有这条")

    monkeypatch.setattr("coglink.common.credentials.keyring.delete_password", missing)
    KeyringTokenStore().delete(REF)  # 不抛


def test_keyring_store_delete_wraps_backend_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    import keyring.errors

    def boom(service: str, user: str) -> None:
        raise keyring.errors.KeyringError("后端挂了")

    monkeypatch.setattr("coglink.common.credentials.keyring.delete_password", boom)
    with pytest.raises(CredentialError, match="删除"):
        KeyringTokenStore().delete(REF)


def test_open_store_inline_without_token_is_guarded(tmp_path: Path) -> None:
    """配置校验已挡住这种组合；这里验证即便绕过校验也不会拿到空 Secret。"""
    broken = ClientCredentials.model_construct(
        token_store="inline", client_token_ref=None, token=None
    )
    with pytest.warns(UserWarning):
        store = open_token_store(broken, config_dir=tmp_path)
    assert store.load(REF) is None


def test_load_client_token_inline_missing_hint(tmp_path: Path) -> None:
    """绕过配置校验时，缺 token 的提示必须指向配置文件本身。"""
    broken = ClientCredentials.model_construct(
        token_store="inline", client_token_ref=None, token=None
    )
    with pytest.warns(UserWarning), pytest.raises(CredentialError) as exc:
        load_client_token(broken, config_dir=tmp_path)
    assert "client.yaml" in str(exc.value)
