from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.models import User
from app.security import hash_password, verify_password
from app.seed import MARKER_NAME, seed_admin


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    yield db
    db.close()


def _settings(tmp_path) -> SimpleNamespace:
    return SimpleNamespace(
        admin_username="admin",
        admin_password="admin123",
        database_url=f"sqlite:///{tmp_path.as_posix()}/test.db",
    )


def _patch_settings(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr("app.seed.get_settings", lambda: _settings(tmp_path))


@pytest.fixture(autouse=True)
def clear_admin_env(monkeypatch):
    monkeypatch.delenv("ADMIN_USERNAME", raising=False)
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)


def test_creates_admin_when_table_empty(session, monkeypatch, tmp_path):
    _patch_settings(monkeypatch, tmp_path)
    seed_admin(session)
    admin = session.query(User).one()
    assert admin.username == "admin"
    assert admin.is_admin
    assert verify_password("admin123", admin.password_hash)


def test_creates_admin_from_env(session, monkeypatch, tmp_path):
    monkeypatch.setenv("ADMIN_USERNAME", "boss")
    monkeypatch.setenv("ADMIN_PASSWORD", "s3cret!")
    _patch_settings(monkeypatch, tmp_path)
    seed_admin(session)
    admin = session.query(User).one()
    assert admin.username == "boss"
    assert verify_password("s3cret!", admin.password_hash)
    assert (tmp_path / MARKER_NAME).exists()


def test_updates_existing_admin_from_env(session, monkeypatch, tmp_path):
    session.add(User(username="admin", password_hash=hash_password("admin123"), is_admin=True))
    session.commit()
    monkeypatch.setenv("ADMIN_USERNAME", "boss")
    monkeypatch.setenv("ADMIN_PASSWORD", "s3cret!")
    _patch_settings(monkeypatch, tmp_path)
    seed_admin(session)
    admin = session.query(User).one()
    assert admin.username == "boss"
    assert verify_password("s3cret!", admin.password_hash)


def test_leaves_existing_admin_when_env_absent(session, monkeypatch, tmp_path):
    session.add(User(username="admin", password_hash=hash_password("oldpass"), is_admin=True))
    session.commit()
    _patch_settings(monkeypatch, tmp_path)
    seed_admin(session)
    admin = session.query(User).one()
    assert admin.username == "admin"
    assert verify_password("oldpass", admin.password_hash)


def test_default_env_does_not_reset_existing_password(session, monkeypatch, tmp_path):
    """首次启用指纹逻辑时，.env 还是默认值时不应覆盖界面改过的密码。"""
    session.add(User(username="admin", password_hash=hash_password("ui-pass"), is_admin=True))
    session.commit()
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "admin123")
    _patch_settings(monkeypatch, tmp_path)
    seed_admin(session)
    admin = session.query(User).one()
    assert verify_password("ui-pass", admin.password_hash)


def test_syncs_only_when_env_fingerprint_changes(session, monkeypatch, tmp_path):
    monkeypatch.setenv("ADMIN_USERNAME", "boss")
    monkeypatch.setenv("ADMIN_PASSWORD", "s3cret!")
    _patch_settings(monkeypatch, tmp_path)
    seed_admin(session)
    admin = session.query(User).one()

    # 模拟用户在页面里改了密码
    admin.password_hash = hash_password("ui-pass")
    session.add(admin)
    session.commit()
    seed_admin(session)
    assert verify_password("ui-pass", admin.password_hash)

    # .env 再次修改后才会重新同步
    monkeypatch.setenv("ADMIN_PASSWORD", "newpass")
    seed_admin(session)
    assert verify_password("newpass", admin.password_hash)


def test_username_conflict_keeps_password_update(session, monkeypatch, tmp_path):
    session.add(User(username="admin", password_hash=hash_password("admin123"), is_admin=True))
    session.add(User(username="boss", password_hash=hash_password("x"), is_admin=False))
    session.commit()
    monkeypatch.setenv("ADMIN_USERNAME", "boss")
    monkeypatch.setenv("ADMIN_PASSWORD", "newpass")
    _patch_settings(monkeypatch, tmp_path)
    seed_admin(session)
    admin = session.query(User).filter(User.is_admin.is_(True)).one()
    assert admin.username == "admin"
    assert verify_password("newpass", admin.password_hash)
