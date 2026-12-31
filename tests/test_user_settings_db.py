import database.user_settings_db as usd_mod


def test_settings_key_missing_generates_and_reuses_env_file(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    monkeypatch.setattr(usd_mod, "_ENV_PATH", str(env_file))
    monkeypatch.delenv("INSIGHTFORGE_SETTINGS_KEY", raising=False)

    f1 = usd_mod._get_fernet()
    content = env_file.read_text(encoding="utf-8")
    assert content.count("INSIGHTFORGE_SETTINGS_KEY=") == 1
    key = content.split("INSIGHTFORGE_SETTINGS_KEY=", 1)[1].strip()
    # 第二次调用（模拟新进程：清环境变量）复用 .env 中同一密钥
    monkeypatch.delenv("INSIGHTFORGE_SETTINGS_KEY", raising=False)
    f2 = usd_mod._get_fernet()
    token = f1.encrypt(b"secret")
    assert f2.decrypt(token) == b"secret"
    assert env_file.read_text(encoding="utf-8").count("INSIGHTFORGE_SETTINGS_KEY=") == 1
    assert key in env_file.read_text(encoding="utf-8")


def test_settings_key_empty_env_does_not_block_existing_env_file(tmp_path, monkeypatch):
    """compose 注入空字符串时，应读取 .env 已有密钥而不是重新生成。"""
    from cryptography.fernet import Fernet

    key = Fernet.generate_key().decode()
    env_file = tmp_path / ".env"
    env_file.write_text(f"INSIGHTFORGE_SETTINGS_KEY={key}\n", encoding="utf-8")
    monkeypatch.setattr(usd_mod, "_ENV_PATH", str(env_file))
    monkeypatch.setenv("INSIGHTFORGE_SETTINGS_KEY", "")

    fernet = usd_mod._get_fernet()
    assert fernet.decrypt(Fernet(key.encode()).encrypt(b"ok")) == b"ok"
    assert env_file.read_text(encoding="utf-8") == f"INSIGHTFORGE_SETTINGS_KEY={key}\n"


def test_settings_key_explicit_env_overrides_env_file(tmp_path, monkeypatch):
    from cryptography.fernet import Fernet

    env_key = Fernet.generate_key().decode()
    explicit_key = Fernet.generate_key().decode()
    env_file = tmp_path / ".env"
    env_file.write_text(f"INSIGHTFORGE_SETTINGS_KEY={env_key}\n", encoding="utf-8")
    monkeypatch.setattr(usd_mod, "_ENV_PATH", str(env_file))
    monkeypatch.setenv("INSIGHTFORGE_SETTINGS_KEY", explicit_key)

    fernet = usd_mod._get_fernet()
    token = Fernet(explicit_key.encode()).encrypt(b"x")
    assert fernet.decrypt(token) == b"x"


def test_settings_key_rotation_detects_old_ciphertext_and_reencrypts(tmp_path, monkeypatch):
    """轮换密钥：旧密文无法用新密钥解密（不崩溃），重新保存后以新密钥加密。"""
    import sqlite3

    from cryptography.fernet import Fernet

    key_old = Fernet.generate_key().decode()
    key_new = Fernet.generate_key().decode()
    monkeypatch.setattr(usd_mod, "_ENV_PATH", str(tmp_path / ".env"))
    monkeypatch.setenv("INSIGHTFORGE_SETTINGS_KEY", key_old)
    db = _fresh_db(tmp_path)
    db.upsert(
        "u1",
        {
            "llm_api_key": "fixture-old-key",
            "llm_model_name": "qwen-max",
            "llm_base_url": "https://old.example/v1",
        },
    )

    def _ciphertext():
        conn = sqlite3.connect(str(tmp_path / "user_settings.db"))
        row = conn.execute(
            "SELECT llm_api_key_enc FROM user_settings WHERE user_id=?", ("u1",)
        ).fetchone()
        conn.close()
        return row[0]

    old_cipher = _ciphertext()
    assert db.get("u1")["llm_api_key"] == "fixture-old-key"

    # 轮换到新密钥：旧密文解密失败，返回空 Key 且其余配置仍可读
    monkeypatch.setenv("INSIGHTFORGE_SETTINGS_KEY", key_new)
    rotated = db.get("u1")
    assert rotated["llm_api_key"] == ""
    assert rotated["llm_model_name"] == "qwen-max"
    assert rotated["llm_base_url"] == "https://old.example/v1"
    assert db.get_masked("u1")["llm_api_key"] == ""

    # 用新密钥重新保存后，新密文与旧密文不同且可被新密钥解密
    db.upsert(
        "u1",
        {
            "llm_api_key": "fixture-new-key",
            "llm_model_name": "qwen-max",
            "llm_base_url": "https://new.example/v1",
        },
    )
    new_cipher = _ciphertext()
    assert new_cipher != old_cipher
    assert Fernet(key_new.encode()).decrypt(new_cipher.encode()) == b"fixture-new-key"
    assert db.get("u1")["llm_api_key"] == "fixture-new-key"
    # 旧密钥反向解密新密文同样失败（轮换不可逆）
    try:
        Fernet(key_old.encode()).decrypt(new_cipher.encode())
        raise AssertionError("old key should not decrypt new ciphertext")
    except Exception:
        pass


def test_settings_key_rotation_via_env_file(tmp_path, monkeypatch):
    """无显式环境变量时，改写 .env 中的密钥模拟轮换：读取/写入均使用新密钥。"""
    from cryptography.fernet import Fernet

    key_old = Fernet.generate_key().decode()
    key_new = Fernet.generate_key().decode()
    env_file = tmp_path / ".env"
    env_file.write_text(f"INSIGHTFORGE_SETTINGS_KEY={key_old}\n", encoding="utf-8")
    monkeypatch.setattr(usd_mod, "_ENV_PATH", str(env_file))
    monkeypatch.delenv("INSIGHTFORGE_SETTINGS_KEY", raising=False)
    db = _fresh_db(tmp_path)
    db.upsert("u1", {"llm_api_key": "fixture-file-old"})
    assert db.get("u1")["llm_api_key"] == "fixture-file-old"

    # 模拟新进程：清掉进程环境变量并把 .env 密钥改为新密钥
    monkeypatch.delenv("INSIGHTFORGE_SETTINGS_KEY", raising=False)
    env_file.write_text(f"INSIGHTFORGE_SETTINGS_KEY={key_new}\n", encoding="utf-8")
    assert db.get("u1")["llm_api_key"] == ""
    assert usd_mod.os.environ["INSIGHTFORGE_SETTINGS_KEY"].strip() == key_new

    db.upsert("u1", {"llm_api_key": "fixture-file-new"})
    assert db.get("u1")["llm_api_key"] == "fixture-file-new"


def test_settings_key_unwritable_env_file_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(usd_mod, "_ENV_PATH", str(tmp_path))  # 指向目录，写入必失败
    monkeypatch.delenv("INSIGHTFORGE_SETTINGS_KEY", raising=False)
    try:
        usd_mod._get_fernet()
        raise AssertionError("should raise RuntimeError")
    except RuntimeError as e:
        assert "请配置持久化的用户设置加密密钥" in str(e)


def _fresh_db(tmp_path):
    """给模块换一个临时 DB_PATH，避免污染真实库。"""
    usd_mod.DB_PATH = str(tmp_path / "user_settings.db")
    usd_mod._ensure_db()
    usd_mod._init_db()
    return usd_mod.UserSettingsDB()


def test_upsert_get_roundtrip(tmp_path):
    db = _fresh_db(tmp_path)
    db.upsert(
        "u1",
        {
            "llm_api_key": "fixture-key-0001",
            "llm_model_name": "qwen-max",
            "embedding_model_name": "text-embedding-v2",
            "local_db_conn": "sqlite:///db.db",
        },
    )
    got = db.get("u1")
    assert got["llm_api_key"] == "fixture-key-0001"
    assert got["llm_model_name"] == "qwen-max"


def test_get_none_when_absent(tmp_path):
    db = _fresh_db(tmp_path)
    assert db.get("nope") is None
    assert db.has("nope") is False


def test_masked_hides_full_key(tmp_path):
    db = _fresh_db(tmp_path)
    db.upsert("u1", {"llm_api_key": "fixture-key-0001", "llm_model_name": "qwen-max"})
    masked = db.get_masked("u1")
    assert masked["llm_api_key"] == "fix****0001"


def test_storage_is_encrypted(tmp_path):
    db = _fresh_db(tmp_path)
    db.upsert("u1", {"llm_api_key": "fixture-key-0002", "llm_model_name": "qwen-max"})
    # 直接读 SQLite 文件，明文不应出现
    import sqlite3

    conn = sqlite3.connect(str(tmp_path / "user_settings.db"))
    row = conn.execute(
        "SELECT llm_api_key_enc FROM user_settings WHERE user_id=?", ("u1",)
    ).fetchone()
    conn.close()
    assert "fixture-key-0002" not in row[0]


def test_enable_thinking_roundtrip_and_preserve(tmp_path):
    """思考开关：未设置 -> None（回落 env/YAML）；显式保存 -> bool；None 不清掉已存值。"""
    db = _fresh_db(tmp_path)
    db.upsert("u1", {"llm_model_name": "qwen-max"})
    assert db.get("u1")["llm_enable_thinking"] is None  # 未设置回落默认层
    db.upsert("u1", {"llm_model_name": "qwen-max", "llm_enable_thinking": True})
    assert db.get("u1")["llm_enable_thinking"] is True
    # 再存一次但不带该键（前端未改动不上传）：COALESCE 保住已存 true，不清回 None
    db.upsert("u1", {"llm_model_name": "qwen2-max"})
    got = db.get("u1")
    assert got["llm_enable_thinking"] is True
    assert got["llm_model_name"] == "qwen2-max"
