"""Django 基础配置。

设计对照 PHP 原版（Laravel）：
- 环境变量命名沿用原版 .env（DB_CONNECTION / DB_HOST / DB_*），
  PHP 部署上的旧 .env 可直接复用，降低迁移成本；
- .env 文件自动加载，真实环境变量优先（与 Laravel dotenv 同语义）；
  加载位置可经 ENV_FILE 环境变量重定向；
- 生产模式（DEBUG=False）缺少 SECRET_KEY 直接拒绝启动，
  等价于 Laravel 缺少 APP_KEY 时的报错；
- 默认数据库 SQLite（本地开发与测试约定），MySQL / PgSQL 按需切换。

原版 DB_PREFIX（表前缀）不再支持：新 schema 全新设计，
旧表前缀由迁移脚本在搬运时剥除。
"""

import os
import secrets
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent.parent

# .env 自动加载；真实环境变量优先（override=False）
ENV_FILE = Path(os.environ.get("ENV_FILE", str(BASE_DIR / ".env")))
load_dotenv(ENV_FILE, override=False)


def env_bool(name: str, default: bool) -> bool:
    """解析布尔环境变量，兼容 1/true/yes/on 与 0/false/no/off。"""
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


DEBUG = env_bool("DEBUG", True)


def env_int(name: str, default: int) -> int:
    """解析整数环境变量；缺失/非法回落默认值。"""
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


# 可信直连代理白名单（IP/CIDR，逗号分隔）；默认空，不信任任何代理头。
# 只有 REMOTE_ADDR 命中时才采信 XFF 与 X-Forwarded-Proto。
TRUSTED_PROXY_IPS = [
    item.strip()
    for item in os.environ.get("TRUSTED_PROXY_IPS", "").split(",")
    if item.strip()
]

# 客户端 IP 识别的可信代理层数（Django 直连代理链：反代/CDN 各算一层）。
# get_client_ip 取 XFF 右起第 N 跳：默认 1（单层反代=末跳）；
# 前置 CDN 时设 2（末跳是 CDN 节点 IP，真实客户端在倒数第二跳）。
# 宁少勿多——多配会采信客户端自带的可伪造段。
CLIENT_IP_PROXY_DEPTH = max(1, env_int("CLIENT_IP_PROXY_DEPTH", 1))

# SECRET_KEY：环境变量优先；开发模式缺失时生成进程内临时密钥（重启即失效）
_secret_key = os.environ.get("SECRET_KEY", "")
if not _secret_key:
    if DEBUG:
        _secret_key = secrets.token_urlsafe(48)
    else:
        raise ImproperlyConfigured("生产环境（DEBUG=false）必须设置 SECRET_KEY 环境变量")
SECRET_KEY = _secret_key

ALLOWED_HOSTS = [h.strip() for h in os.environ.get("ALLOWED_HOSTS", "").split(",") if h.strip()]

# ---- HTTPS 反向代理部署（Nginx / 1Panel OpenResty 等）----
# Django 4+ 对不安全方法的 Origin 校验：经反代进来的 https 站点
# 必须显式信任，否则登录等 POST 一律 403（CSRF verification failed）。
# 从 ALLOWED_HOSTS 自动派生信任源；同时收 http 供本地调试。
CSRF_TRUSTED_ORIGINS = [
    f"{scheme}://{host}"
    for host in ALLOWED_HOSTS
    for scheme in ("https", "http")
]
# 识别反代传递的 X-Forwarded-Proto（无该头的部署不受影响）
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
# Secure Cookie：全站 HTTPS 后建议 COOKIE_SECURE=1（防 cookie 明文泄漏）；
# 默认关闭以兼容 http 部署与首次调试
_cookie_secure = env_bool("COOKIE_SECURE", False)
SESSION_COOKIE_SECURE = _cookie_secure
CSRF_COOKIE_SECURE = _cookie_secure

# 登录跳转闭环：login_required 弹到本站登录页（Django 默认 /accounts/login/
# 会 404）；登录成功默认回用户中心，next 参数优先生效
LOGIN_URL = "/auth/login"
LOGIN_REDIRECT_URL = "/user"


def _databases() -> dict:
    """按 DB_CONNECTION（sqlite/mysql/pgsql）构建数据库配置。"""
    connection = os.environ.get("DB_CONNECTION", "sqlite").strip().lower()
    match connection:
        case "sqlite":
            name = os.environ.get("DB_DATABASE", "")
            return {
                "default": {
                    "ENGINE": "django.db.backends.sqlite3",
                    "NAME": Path(name) if name else BASE_DIR / "db.sqlite3",
                }
            }
        case "mysql":
            return {
                "default": {
                    "ENGINE": "django.db.backends.mysql",
                    "HOST": os.environ.get("DB_HOST", "127.0.0.1"),
                    "PORT": os.environ.get("DB_PORT", "3306"),
                    "NAME": os.environ.get("DB_DATABASE", "blessing"),
                    "USER": os.environ.get("DB_USERNAME", "root"),
                    "PASSWORD": os.environ.get("DB_PASSWORD", ""),
                }
            }
        case "pgsql":
            return {
                "default": {
                    "ENGINE": "django.db.backends.postgresql",
                    "HOST": os.environ.get("DB_HOST", "127.0.0.1"),
                    "PORT": os.environ.get("DB_PORT", "5432"),
                    "NAME": os.environ.get("DB_DATABASE", "blessing"),
                    "USER": os.environ.get("DB_USERNAME", "postgres"),
                    "PASSWORD": os.environ.get("DB_PASSWORD", ""),
                }
            }
        case _:
            raise ImproperlyConfigured(
                f"不支持的 DB_CONNECTION：{connection}（可选 sqlite / mysql / pgsql）"
            )


DATABASES = _databases()

# mysql.W003（唯一 varchar 字段 max_length > 255）是 MySQL 5.6 时代
# 767 字节索引前缀限制的保守告警，检查不区分数据库版本：
# MariaDB 10.2+/MySQL 5.7.7+ 的 InnoDB 索引上限为 3072 字节，
# utf8mb4 下 512 字符 = 2048 字节，生产库建唯一索引实测正常。
# yggdrasil.YggdrasilToken.access_token 为纯 ASCII JWT（约 320 字符），
# 缩短会破坏令牌，故显式豁免该告警。
SILENCED_SYSTEM_CHECKS = ["mysql.W003"]

# 旧库迁移专用 alias（migrate_from_php 命令运行时覆盖为真实 DSN）
DATABASES["php_source"] = {
    "ENGINE": "django.db.backends.sqlite3",
    "NAME": ":memory:",
}

# 自定义用户模型（必须在首个迁移生成前指定）
AUTH_USER_MODEL = "accounts.User"

# 认证后端：email/角色名登录 + legacy 密码桥接
AUTHENTICATION_BACKENDS = ["accounts.backends.EmailOrPlayerNameBackend"]

# 密码校验链：新密码 Argon2 签发；历史 PHP 散列（bcrypt $2y$/无格式 MD5/SHA 系）兼容校验
PASSWORD_HASHERS = [
    "accounts.hashers.PhpCompatPasswordHasher",
    "django.contrib.auth.hashers.BCryptPasswordHasher",
    "django.contrib.auth.hashers.PBKDF2PasswordHasher",
]

# ---- OAuth2（DOT，对照原版 Laravel Passport 语义）----
OAUTH2_PROVIDER = {
    # 原版 Passport scope 模型（插件 + 核心默认）
    "SCOPES": {
        "User.Read": "读取用户信息",
        "Player.ReadWrite": "管理角色",
        "PlayerProfile.Read": "读取角色档案",
        "Closet.Read": "读取衣柜",
        "Closet.ReadWrite": "管理衣柜",
        "Notification.Read": "读取通知",
    },
    "DEFAULT_SCOPES": ["User.Read"],
    "ACCESS_TOKEN_EXPIRE_SECONDS": 3600 * 24 * 7,  # 与原版 token 有效期一致
    "REQUEST_APPROVAL_PROMPT": "auto",
    # password grant 已验证可用（Phase 0），保持默认启用；用户认证接入共享 IP 锁定
    "OAUTH2_VALIDATOR_CLASS": "config.oauth2_validators.LoginGuardOAuth2Validator",
    "APPLICATION_MODEL": "oauth2_provider.Application",
    "PKCE_REQUIRED": False,  # 原 Passport 无 PKCE 要求
    # RFC 9700 BCP：关闭本站未使用的 implicit grant（DOT 4.0 起的合规默认）
    "COMPLIANT_BCP_RFC9700_IMPLICIT_GRANT": True,
    # RFC 9700 §2.4 建议弃用 password grant；本站核心需求仍需保留
    # （对照原版 Passport 客户端生态），仅显式确认此决策
    "COMPLIANT_BCP_RFC9700_RESOURCE_OWNER_PKCE": False,
}

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    # ---- 项目包（管理命令等基础设施）----
    "config",
    # ---- 业务应用（Phase 1 起）----
    "options",
    "accounts",
    "players",
    "textures",
    "yggdrasil",
    "moderation",
    "notifications",
    "invitation",
    "teximport",
    "oauth_bridge",
    "setup",
    "panel",
    # ---- 第三方 ----
    "oauth2_provider",
]

MIDDLEWARE = [
    "config.clientip.ProxyHeaderTrustMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    # 全站 ALI 发现头（对照原版 AddApiIndicationHeader；放在响应链尾部）
    "yggdrasil.middleware.ApiIndicationMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
                "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "config.context_processors.site",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

# ---- 邮件 ----
# SMTP 参数（host/port/用户名等）存 Option 表，管理后台配置（Phase 6 表单），
# 运行时按 option 动态构建 EmailBackend（见 accounts/mailer.py）。
# settings 仅保留发件人默认值；未配置 SMTP 时用控制台后端（开发环境）。
EMAIL_BACKEND = "django.core.mail.backends.console.EmailBackend"
DEFAULT_FROM_EMAIL = "noreply@blessing-skin.local"

# ---- Yggdrasil ----
# 接口日志（yggdrasil_yggdrasillog 表）默认关闭，对照原版 ygg_log()
# 的 env('YGG_VERBOSE_LOG') 门控（helpers.php:47）：仅在显式开启时
# 才把各端点访问写入数据库，避免 hasJoined 高频轮询打满写入。
YGG_VERBOSE_LOG = env_bool("YGG_VERBOSE_LOG", False)

LANGUAGE_CODE = "en-us"
# 显示时区（IANA 名称，如 Asia/Shanghai）：从 .env 的 TIME_ZONE 读取，
# 未配置默认 UTC。仅影响渲染层（模板 |date、strftime）；USE_TZ=True 下
# 数据库恒存 UTC，改此值无迁移、不动存量数据。
# 写了非法时区名直接拒绝启动（zoneinfo 抛 KeyError），避免静默回落 UTC。
_raw_tz = (os.environ.get("TIME_ZONE") or "").strip()
if _raw_tz:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    try:
        ZoneInfo(_raw_tz)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ImproperlyConfigured(
            f"TIME_ZONE 配置的时区无效：{_raw_tz!r}（须为 IANA 名称，如 Asia/Shanghai）"
        ) from exc
    TIME_ZONE = _raw_tz
else:
    TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_DIRS = [BASE_DIR / "static"]

# multipart 解析内存上限（Django 默认 2.5MB，超限抛 RequestDataTooBig 500）。
# 放宽到 8MB 供 Yggdrasil/站内高清材质上传（4MiB 文件 + 编码开销），
# 应用层各自有更精确的上限（yggdrasil UPLOAD_MAX_FILE_BYTES / 站内校验管线）。
DATA_UPLOAD_MAX_MEMORY_SIZE = 8 * 1024 * 1024

# 容器内由 whitenoise 托管静态文件（生产可不用 Nginx）
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {
        "BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"
    },
}

# ---- 缓存（多 worker 共享）----
# gunicorn --workers 3 下默认 LocMemCache 是进程内存：state 写进 worker A
# 的内存、回调落到 worker B 时读不到——OAuth「授权状态已过期或无效」约 2/3
# 概率触发（首个跨 worker 强一致数据暴露）。必须换进程外共享后端：
# - REDIS_URL 配置时用 Redis（redis://host:port/db）
# - 缺省回落 DatabaseCache（零新依赖；cache 表由 createcachetable 建立，
#   启动命令 migrate 前自动执行，见 Dockerfile/启动链）
_redis_url = (os.environ.get("REDIS_URL") or "").strip()
if _redis_url:
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": _redis_url,
        }
    }
else:
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.db.DatabaseCache",
            "LOCATION": "django_cache_table",
        }
    }

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
