"""settings 模块契约测试（TDD 先行）。

对照 PHP 原版定义配置契约：
- 环境变量命名沿用原版 .env（DB_CONNECTION/DB_HOST/...），
  便于从 PHP 部署迁移时直接复用旧 .env；
- .env 文件加载且真实环境变量优先（等价于 Laravel dotenv 语义）；
- 生产模式（DEBUG=False）缺少 SECRET_KEY 必须拒绝启动；
- 默认数据库为 SQLite（本地开发约定）。
"""

import importlib

import pytest
from django.core.exceptions import ImproperlyConfigured

# base 模块读取的全部环境变量（测试前统一清空保证每次 reload 结果只取决于用例注入）
MANAGED_ENV_VARS = [
    "ENV_FILE",
    "DEBUG",
    "SECRET_KEY",
    "ALLOWED_HOSTS",
    "CLIENT_IP_PROXY_DEPTH",
    "TRUSTED_PROXY_IPS",
    "TIME_ZONE",
    "DB_CONNECTION",
    "DB_HOST",
    "DB_PORT",
    "DB_DATABASE",
    "DB_USERNAME",
    "DB_PASSWORD",
    "REDIS_URL",
]


def load_base(monkeypatch, tmp_path, **env):
    """清空相关环境变量后按需注入，再重新加载 base 模块。

    base 在 import 时读取环境变量，因此用 importlib.reload 驱动；
    ENV_FILE 默认指向不存在的临时路径，屏蔽开发者本机 .env 的干扰。
    特殊参数 __env_file 用于测试 .env 加载本身。
    """
    env_file = env.pop("__env_file", None)
    for key in MANAGED_ENV_VARS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv(
        "ENV_FILE", str(env_file) if env_file else str(tmp_path / "no-such.env")
    )
    for key, value in env.items():
        monkeypatch.setenv(key, value)

    import config.settings.base as base

    return importlib.reload(base)


class TestDatabase:
    def test_default_is_sqlite(self, monkeypatch, tmp_path):
        base = load_base(monkeypatch, tmp_path)
        db = base.DATABASES["default"]
        assert db["ENGINE"] == "django.db.backends.sqlite3"
        assert str(db["NAME"]).endswith("db.sqlite3")

    def test_sqlite_name_overridable_via_db_database(self, monkeypatch, tmp_path):
        base = load_base(monkeypatch, tmp_path, DB_DATABASE=str(tmp_path / "custom.sqlite3"))
        assert str(base.DATABASES["default"]["NAME"]).endswith("custom.sqlite3")

    def test_mysql_full_mapping(self, monkeypatch, tmp_path):
        base = load_base(
            monkeypatch,
            tmp_path,
            DB_CONNECTION="mysql",
            DB_HOST="db.internal",
            DB_PORT="3307",
            DB_DATABASE="blessing",
            DB_USERNAME="bss",
            DB_PASSWORD="secret",
        )
        db = base.DATABASES["default"]
        assert db["ENGINE"] == "django.db.backends.mysql"
        assert db["HOST"] == "db.internal"
        assert db["PORT"] == "3307"
        assert db["NAME"] == "blessing"
        assert db["USER"] == "bss"
        assert db["PASSWORD"] == "secret"

    def test_pgsql_mapping_with_default_port(self, monkeypatch, tmp_path):
        base = load_base(monkeypatch, tmp_path, DB_CONNECTION="pgsql")
        db = base.DATABASES["default"]
        assert db["ENGINE"] == "django.db.backends.postgresql"
        assert db["HOST"] == "127.0.0.1"
        assert db["PORT"] == "5432"

    def test_mysql_default_host_port(self, monkeypatch, tmp_path):
        base = load_base(monkeypatch, tmp_path, DB_CONNECTION="mysql")
        db = base.DATABASES["default"]
        assert db["HOST"] == "127.0.0.1"
        assert db["PORT"] == "3306"

    def test_unknown_connection_rejected(self, monkeypatch, tmp_path):
        with pytest.raises(ImproperlyConfigured, match="DB_CONNECTION"):
            load_base(monkeypatch, tmp_path, DB_CONNECTION="oracle")


class TestSecretKey:
    def test_read_from_environment(self, monkeypatch, tmp_path):
        base = load_base(monkeypatch, tmp_path, SECRET_KEY="from-env")
        assert base.SECRET_KEY == "from-env"

    def test_ephemeral_key_in_debug_when_missing(self, monkeypatch, tmp_path):
        # reload 返回同一模块对象，必须在下次加载前捕获值
        first_key = load_base(monkeypatch, tmp_path).SECRET_KEY
        second_key = load_base(monkeypatch, tmp_path).SECRET_KEY
        # 开发模式生成进程内临时密钥，两次加载不同
        assert first_key
        assert second_key != first_key

    def test_missing_key_rejected_in_production(self, monkeypatch, tmp_path):
        with pytest.raises(ImproperlyConfigured, match="SECRET_KEY"):
            load_base(monkeypatch, tmp_path, DEBUG="false")

    def test_production_key_from_env_accepted(self, monkeypatch, tmp_path):
        base = load_base(monkeypatch, tmp_path, DEBUG="false", SECRET_KEY="prod-key")
        assert base.SECRET_KEY == "prod-key"


class TestEnvFile:
    def test_env_file_loaded(self, monkeypatch, tmp_path):
        env_file = tmp_path / ".env"
        env_file.write_text("SECRET_KEY=from-file\nDB_CONNECTION=mysql\n", encoding="utf-8")
        base = load_base(monkeypatch, tmp_path, __env_file=str(env_file))
        assert base.SECRET_KEY == "from-file"
        assert base.DATABASES["default"]["ENGINE"] == "django.db.backends.mysql"

    def test_real_environment_takes_precedence_over_env_file(self, monkeypatch, tmp_path):
        env_file = tmp_path / ".env"
        env_file.write_text("SECRET_KEY=from-file\n", encoding="utf-8")
        base = load_base(monkeypatch, tmp_path, SECRET_KEY="from-env", __env_file=str(env_file))
        assert base.SECRET_KEY == "from-env"


class TestBooleanParsing:
    def test_missing_debug_defaults_true(self, monkeypatch, tmp_path):
        base = load_base(monkeypatch, tmp_path, SECRET_KEY="x")
        assert base.DEBUG is True

    @pytest.mark.parametrize("raw", ["1", "true", "TRUE", "yes", "on"])
    def test_truthy_values(self, monkeypatch, tmp_path, raw):
        base = load_base(monkeypatch, tmp_path, DEBUG=raw, SECRET_KEY="x")
        assert base.DEBUG is True

    # 空串语义为「未设置」，走默认值（见 test_missing_debug_defaults_true）
    @pytest.mark.parametrize("raw", ["0", "false", "FALSE", "no", "off"])
    def test_falsy_values(self, monkeypatch, tmp_path, raw):
        base = load_base(monkeypatch, tmp_path, DEBUG=raw, SECRET_KEY="x")
        assert base.DEBUG is False


class TestAllowedHosts:
    def test_unset_yields_empty_list(self, monkeypatch, tmp_path):
        base = load_base(monkeypatch, tmp_path)
        assert base.ALLOWED_HOSTS == []

    def test_comma_separated_parsing(self, monkeypatch, tmp_path):
        base = load_base(monkeypatch, tmp_path, ALLOWED_HOSTS="skin.example.com, cdn.example.com")
        assert base.ALLOWED_HOSTS == ["skin.example.com", "cdn.example.com"]


class TestTrustedProxySettings:
    def test_default_is_empty(self, monkeypatch, tmp_path):
        base = load_base(monkeypatch, tmp_path)
        assert base.TRUSTED_PROXY_IPS == []

    def test_comma_separated_ips_and_networks(self, monkeypatch, tmp_path):
        base = load_base(
            monkeypatch, tmp_path,
            TRUSTED_PROXY_IPS="127.0.0.1, 10.0.0.0/8, ::1",
        )
        assert base.TRUSTED_PROXY_IPS == ["127.0.0.1", "10.0.0.0/8", "::1"]

    def test_header_filter_runs_before_security_middleware(self, monkeypatch, tmp_path):
        base = load_base(monkeypatch, tmp_path)
        assert base.MIDDLEWARE[0] == "config.clientip.ProxyHeaderTrustMiddleware"


class TestModeModules:
    def test_dev_defaults_to_debug(self, monkeypatch, tmp_path):
        import config.settings.dev as dev

        module = importlib.reload(dev)
        assert module.DEBUG is True

    def test_prod_forces_debug_false(self, monkeypatch, tmp_path):
        import config.settings.prod as prod

        monkeypatch.setenv("SECRET_KEY", "prod-test")
        monkeypatch.setenv("DEBUG", "true")
        module = importlib.reload(prod)
        assert module.DEBUG is False

    def test_test_module_uses_in_memory_sqlite_and_fixed_key(self):
        import config.settings.test as test_mod

        module = importlib.reload(test_mod)
        assert module.DATABASES["default"]["NAME"] == ":memory:"
        assert module.SECRET_KEY.startswith("test-only-fixed-secret-key")
        assert len(module.SECRET_KEY) >= 32  # PyJWT HMAC 推荐最小长度


class TestSystemCheckSilence:
    def test_mysql_w003_silenced(self, monkeypatch, tmp_path):
        """唯一 JWT 字段 512 字符在现代 MariaDB 可用，显式豁免保守告警。"""
        base = load_base(monkeypatch, tmp_path)
        assert "mysql.W003" in base.SILENCED_SYSTEM_CHECKS


class TestTimeZone:
    def test_default_utc_when_unset(self, monkeypatch, tmp_path):
        base = load_base(monkeypatch, tmp_path)
        assert base.TIME_ZONE == "UTC"
        assert base.USE_TZ is True
    def test_env_override_accepted(self, monkeypatch, tmp_path):
        base = load_base(monkeypatch, tmp_path, TIME_ZONE="Asia/Shanghai")
        assert base.TIME_ZONE == "Asia/Shanghai"
        assert base.USE_TZ is True  # DB 恒存 UTC，仅显示层变化

    def test_blank_falls_back_to_utc(self, monkeypatch, tmp_path):
        base = load_base(monkeypatch, tmp_path, TIME_ZONE="   ")
        assert base.TIME_ZONE == "UTC"

    def test_invalid_zone_rejects_startup(self, monkeypatch, tmp_path):
        """非法 IANA 名直接拒绝启动，而非静默回落 UTC。"""
        with pytest.raises(ImproperlyConfigured, match="时区无效"):
            load_base(monkeypatch, tmp_path, TIME_ZONE="Mars/Olympus")


class TestCaches:
    """cache 后端选择（多 worker 共享，OAuth state 跨进程存活的前提。"""

    def test_default_falls_back_to_database_cache(self, monkeypatch, tmp_path):
        """未配置 REDIS_URL：DatabaseCache（零依赖回落），定位 django_cache_table。"""
        base = load_base(monkeypatch, tmp_path)
        assert base.CACHES["default"]["BACKEND"] == (
            "django.core.cache.backends.db.DatabaseCache"
        )
        assert base.CACHES["default"]["LOCATION"] == "django_cache_table"

    def test_redis_url_selects_redis_cache(self, monkeypatch, tmp_path):
        base = load_base(monkeypatch, tmp_path, REDIS_URL="redis://127.0.0.1:6379/1")
        assert base.CACHES["default"]["BACKEND"] == (
            "django.core.cache.backends.redis.RedisCache"
        )
        assert base.CACHES["default"]["LOCATION"] == "redis://127.0.0.1:6379/1"

    def test_blank_redis_url_ignored(self, monkeypatch, tmp_path):
        """REDIS_URL 留空/纯空白视同未配置（回落数据库）。"""
        base = load_base(monkeypatch, tmp_path, REDIS_URL="   ")
        assert base.CACHES["default"]["BACKEND"] == (
            "django.core.cache.backends.db.DatabaseCache"
        )
