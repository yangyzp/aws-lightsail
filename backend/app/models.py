from datetime import datetime, timezone

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    monthly_limit_gb: Mapped[float | None] = mapped_column(Float, nullable=True)
    # 用户级默认：新建实例设置时的默认勾选，不强制所有实例
    auto_stop_on_limit_default: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    credentials: Mapped[list["AwsCredential"]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )
    instance_settings: Mapped[list["InstanceSetting"]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )
    traffic_usages: Mapped[list["TrafficUsage"]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )
    operation_logs: Mapped[list["OperationLog"]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )
    region_traffic_settings: Mapped[list["RegionTrafficSetting"]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )

    @property
    def has_credentials(self) -> bool:
        return bool(self.credentials)

    @property
    def default_credential(self) -> "AwsCredential | None":
        if not self.credentials:
            return None
        for c in self.credentials:
            if c.is_default:
                return c
        return self.credentials[0]


class AwsCredential(Base):
    __tablename__ = "aws_credentials"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    access_key_id_enc: Mapped[str] = mapped_column(Text, nullable=False)
    secret_access_key_enc: Mapped[str] = mapped_column(Text, nullable=False)
    account_label: Mapped[str | None] = mapped_column(String(128), nullable=True)
    account_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    is_default: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    last_validated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Lightsail Service Quotas：Instances 配额单位为 vCPU/Region（社区常称 5V/8V/32V）
    vcpu_quota: Mapped[float | None] = mapped_column(Float, nullable=True)
    vcpu_tier: Mapped[str | None] = mapped_column(String(32), nullable=True)
    static_ip_quota: Mapped[float | None] = mapped_column(Float, nullable=True)
    used_vcpu: Mapped[float | None] = mapped_column(Float, nullable=True)
    used_instance_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    quota_region: Mapped[str | None] = mapped_column(String(32), nullable=True)
    quota_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    quota_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    user: Mapped[User] = relationship(back_populates="credentials")
    # 删除凭证时由数据库外键 ON DELETE CASCADE 清理关联数据；
    # 若不带 passive_deletes，ORM 会尝试把子表 credential_id 置 NULL（NOT NULL 约束 -> 500）。
    instance_settings: Mapped[list["InstanceSetting"]] = relationship(
        back_populates="credential", cascade="all, delete-orphan", passive_deletes=True
    )
    traffic_usages: Mapped[list["TrafficUsage"]] = relationship(
        back_populates="credential", cascade="all, delete-orphan", passive_deletes=True
    )


class InstanceSetting(Base):
    __tablename__ = "instance_settings"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "credential_id", "region", "instance_name", name="uq_instance_setting"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    credential_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("aws_credentials.id", ondelete="CASCADE"), nullable=False, index=True
    )
    region: Mapped[str] = mapped_column(String(32), nullable=False)
    instance_name: Mapped[str] = mapped_column(String(128), nullable=False)
    monthly_limit_gb: Mapped[float | None] = mapped_column(Float, nullable=True)
    # 勾选后超限才自动关机；默认 False 仅告警
    auto_stop_on_limit: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    note: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    user: Mapped[User] = relationship(back_populates="instance_settings")
    credential: Mapped[AwsCredential] = relationship(back_populates="instance_settings")


class TrafficUsage(Base):
    __tablename__ = "traffic_usage"
    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "credential_id",
            "region",
            "instance_name",
            "year_month",
            name="uq_traffic_usage",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    credential_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("aws_credentials.id", ondelete="CASCADE"), nullable=False, index=True
    )
    region: Mapped[str] = mapped_column(String(32), nullable=False)
    instance_name: Mapped[str] = mapped_column(String(128), nullable=False)
    year_month: Mapped[str] = mapped_column(String(7), nullable=False)  # YYYY-MM
    network_in_bytes: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    network_out_bytes: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    last_synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    user: Mapped[User] = relationship(back_populates="traffic_usages")
    credential: Mapped[AwsCredential] = relationship(back_populates="traffic_usages")


class InstanceLifecycle(Base):
    """实例生命周期片段：用于把「已删除实例」在本月产生的费用计入预计月费用。

    每次采集看到实例就更新 last_seen_at；实例消失时写 terminated_at，形成一段
    [first_seen_at, terminated_at] 记录。同一名称被删除后重建会产生新片段，
    因此历史片段不会被覆盖。
    """

    __tablename__ = "instance_lifecycle"
    __table_args__ = (
        Index(
            "ix_instance_lifecycle_lookup",
            "user_id",
            "credential_id",
            "region",
            "instance_name",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    credential_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("aws_credentials.id", ondelete="CASCADE"), nullable=False, index=True
    )
    region: Mapped[str] = mapped_column(String(32), nullable=False)
    instance_name: Mapped[str] = mapped_column(String(128), nullable=False)
    bundle_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # 记录首次见到该实例时的套餐月价，删除后仍可用它估算。
    monthly_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    terminated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )

    user: Mapped[User] = relationship()
    credential: Mapped[AwsCredential] = relationship()


class RegionTrafficSetting(Base):
    __tablename__ = "region_traffic_settings"
    __table_args__ = (
        UniqueConstraint("user_id", "credential_id", "region", name="uq_region_traffic_setting"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    credential_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("aws_credentials.id", ondelete="CASCADE"), nullable=False, index=True
    )
    region: Mapped[str] = mapped_column(String(32), nullable=False)
    monthly_limit_gb: Mapped[float | None] = mapped_column(Float, nullable=True)
    auto_stop_on_limit: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    note: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    user: Mapped[User] = relationship(back_populates="region_traffic_settings")
    credential: Mapped[AwsCredential] = relationship()


class AwsCredit(Base):
    __tablename__ = "aws_credits"
    __table_args__ = (
        UniqueConstraint("user_id", "account_id", "credit_id", name="uq_aws_credit"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    credential_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("aws_credentials.id", ondelete="CASCADE"), nullable=False, index=True
    )
    account_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    credit_id: Mapped[str] = mapped_column(String(128), nullable=False)
    # AWS GetCredits 返回的 creditId；为空表示手动录入、尚未与 AWS 同步。
    aws_credit_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    total_amount: Mapped[float] = mapped_column(Float, nullable=False, default=0)
    remaining_amount: Mapped[float] = mapped_column(Float, nullable=False, default=0)
    # AWS estimatedAmount：含未出账（在途）账单的预计剩余；None 表示未同步。
    estimated_remaining: Mapped[float | None] = mapped_column(Float, nullable=True)
    # AWS GetCreditAllocationHistory：已结算账单（isEstimatedBill=False）的累计抵扣金额与结算月份。
    settled_used: Mapped[float | None] = mapped_column(Float, nullable=True)
    settled_through: Mapped[str | None] = mapped_column(String(7), nullable=True)
    status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    applicable_products: Mapped[str | None] = mapped_column(Text, nullable=True)
    synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    note: Mapped[str | None] = mapped_column(String(255), nullable=True)
    last_applied_year_month: Mapped[str | None] = mapped_column(String(7), nullable=True)
    last_applied_amount: Mapped[float | None] = mapped_column(Float, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    user: Mapped[User] = relationship()


class OperationLog(Base):
    __tablename__ = "operation_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    region: Mapped[str | None] = mapped_column(String(32), nullable=True)
    target: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="success")
    message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    user: Mapped[User] = relationship(back_populates="operation_logs")
