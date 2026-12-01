import hashlib
import logging
import os
from pathlib import Path

from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import User
from app.security import hash_password, verify_password

logger = logging.getLogger(__name__)

DEFAULT_USERNAME = "admin"
DEFAULT_PASSWORD = "admin123"

# 记录上次生效的 ADMIN_* 指纹，只有 .env 变化时才同步，避免重启覆盖界面里改过的密码
MARKER_NAME = ".admin_env.sha256"


def _env_value(name: str) -> str | None:
    """读取显式设置且非空的环境变量（空字符串视为未设置）。"""
    value = os.environ.get(name)
    if value is None:
        return None
    if name == "ADMIN_USERNAME":
        value = value.strip()
    return value or None


def _fingerprint(username: str | None, password: str | None) -> str | None:
    if not username and not password:
        return None
    raw = f"{username or ''}\x00{password or ''}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _marker_file() -> Path | None:
    settings = get_settings()
    try:
        url = make_url(settings.database_url or "")
    except Exception:  # noqa: BLE001
        return None
    if not url.drivername.startswith("sqlite") or not url.database or url.database == ":memory:":
        return None
    return Path(url.database).with_name(MARKER_NAME)


def _read_marker(path: Path | None) -> str | None:
    if path is None:
        return None
    try:
        return path.read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def _write_marker(path: Path | None, value: str | None) -> None:
    if path is None or not value:
        return
    try:
        path.write_text(value, encoding="utf-8")
    except OSError:
        logger.warning("无法写入管理员配置指纹文件 %s，下次启动会再次尝试同步", path)


def seed_admin(db: Session) -> None:
    """确保管理员账号存在，并在 .env 的管理员配置发生变化时同步。

    - 首次启动（用户表为空）：用 ADMIN_USERNAME / ADMIN_PASSWORD 创建管理员；
    - .env 中的 ADMIN_* 与上次启动不同：同步更新数据库中的管理员用户名和密码；
    - .env 未变化：不覆盖在“用户管理”页面改过的密码。
    """
    settings = get_settings()
    env_username = _env_value("ADMIN_USERNAME")
    env_password = _env_value("ADMIN_PASSWORD")
    fingerprint = _fingerprint(env_username, env_password)
    marker = _marker_file()
    last_fingerprint = _read_marker(marker)
    admin = db.query(User).filter(User.is_admin.is_(True)).order_by(User.id.asc()).first()

    if admin is None:
        username = env_username or settings.admin_username or DEFAULT_USERNAME
        password = env_password or settings.admin_password or DEFAULT_PASSWORD
        if db.query(User).filter(User.username == username).first() is not None:
            logger.error("无法创建管理员：用户名 %s 已被普通用户占用", username)
            return
        db.add(User(username=username, password_hash=hash_password(password), is_admin=True))
        db.commit()
        _write_marker(marker, fingerprint)
        logger.warning("已创建管理员账号 username=%s（请尽快修改密码）", username)
        return

    if fingerprint is None or fingerprint == last_fingerprint:
        return

    # 首次启用本逻辑时，如果 .env 仍是默认值，不覆盖已有账号（可能已在界面改过密码）
    username_is_default = (env_username or DEFAULT_USERNAME) == DEFAULT_USERNAME
    password_is_default = (env_password or DEFAULT_PASSWORD) == DEFAULT_PASSWORD
    if last_fingerprint is None and username_is_default and password_is_default:
        _write_marker(marker, fingerprint)
        return

    changed = False
    if env_username and admin.username != env_username:
        occupied = (
            db.query(User)
            .filter(User.username == env_username, User.id != admin.id)
            .first()
        )
        if occupied is not None:
            logger.error("无法把管理员用户名改为 %s：该用户名已被占用", env_username)
        else:
            admin.username = env_username
            changed = True

    if env_password and not verify_password(env_password, admin.password_hash):
        admin.password_hash = hash_password(env_password)
        changed = True

    if changed:
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            logger.exception("更新管理员账号失败")
            return
        logger.warning("已按环境变量同步管理员账号 username=%s", admin.username)
    _write_marker(marker, fingerprint)
