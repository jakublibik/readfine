from datetime import datetime
from sqlalchemy import BigInteger, Boolean, DateTime, Integer, SmallInteger, String, Text, ForeignKey, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


class AppSettings(Base):
    __tablename__ = "app_settings"

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, default=1)
    registration_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    default_fetch_interval_min: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=60)
    min_fetch_interval_min: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=15)
    # Upper bound for the auto (adaptive) fetch interval. Caps how rarely a quiet feed
    # is polled; does not apply to explicit manual per-feed overrides.
    max_fetch_interval_min: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=360)
    max_feeds_per_user: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=200)
    # Days without activity after which an account stops keeping its feeds fetched
    # (services/dormancy_service.py). None = off.
    dormant_after_days: Mapped[int | None] = mapped_column(SmallInteger)
    # Email a warning a week before; only takes effect with SMTP configured.
    dormant_warning_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    default_purge_after_days: Mapped[int | None] = mapped_column(SmallInteger, default=60)
    default_purge_keep_count: Mapped[int | None] = mapped_column(SmallInteger, default=None)
    smtp_host: Mapped[str | None] = mapped_column(String(255))
    smtp_port: Mapped[int | None] = mapped_column(SmallInteger, default=587)
    smtp_user: Mapped[str | None] = mapped_column(String(255))
    smtp_password_encrypted: Mapped[str | None] = mapped_column(Text)
    smtp_from_email: Mapped[str | None] = mapped_column(String(255))
    smtp_use_tls: Mapped[bool] = mapped_column(Boolean, default=True)
    ai_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    feedback_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Briefings to addresses other than the account's own (briefing_service).
    briefing_extra_recipients_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )
    # Aggregated visit counts for the public pages. Deliberately independent of
    # registration_enabled: an invite-only instance is exactly the one that still
    # wants to see who lands on the landing page.
    traffic_stats_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Who may use the MCP endpoint: off / admins / all (app/auth/scopes.py). Off
    # answers 404 and keeps existing MCP tokens, which work again once it is on.
    mcp_access: Mapped[str] = mapped_column(String(10), nullable=False, default="off",
                                            server_default="off")
    legal_operator_name: Mapped[str | None] = mapped_column(String(255))
    legal_contact_email: Mapped[str | None] = mapped_column(String(255))
    legal_jurisdiction: Mapped[str | None] = mapped_column(String(100))
    legal_last_updated: Mapped[str | None] = mapped_column(String(20))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class AuditLog(Base):
    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    admin_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    action: Mapped[str] = mapped_column(String(50), nullable=False)
    target_type: Mapped[str | None] = mapped_column(String(30))
    target_id: Mapped[int | None] = mapped_column(Integer)
    detail: Mapped[dict | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    admin: Mapped["User"] = relationship(back_populates="audit_logs", foreign_keys=[admin_id])


from app.models.user import User  # noqa: E402
