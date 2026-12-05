from __future__ import annotations

from datetime import datetime
from typing import List, Optional

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Enum as SAEnum,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base, new_uuid, utcnow
from .enums import (
    AccountType,
    AllocationMethod,
    BeneficiaryCategory,
    DestinationType,
    EntryDirection,
    KycIdType,
    KycStatus,
    RuleStatus,
    TxStatus,
    TxType,
    UserRole,
)

class User(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    first_name: Mapped[str] = mapped_column(String(100), nullable=False)
    last_name: Mapped[str] = mapped_column(String(100), nullable=False)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    # Bumped on every password change; tokens carrying an older value are rejected.
    token_version: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    role: Mapped[UserRole] = mapped_column(SAEnum(UserRole), default=UserRole.USER, nullable=False)

    is_email_verified: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    email_verification_code: Mapped[Optional[str]] = mapped_column(String(12), nullable=True)
    email_verification_expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    password_reset_code: Mapped[Optional[str]] = mapped_column(String(12), nullable=True)
    password_reset_expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    country: Mapped[Optional[str]] = mapped_column(String(10), default="NG", nullable=True)
    phone_number: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)
    expected_salary_day: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    kyc_status: Mapped[KycStatus] = mapped_column(SAEnum(KycStatus), default=KycStatus.NOT_STARTED, nullable=False)
    kyc_id_type: Mapped[Optional[KycIdType]] = mapped_column(SAEnum(KycIdType), nullable=True)
    kyc_id_masked: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    kyc_reference: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    kyc_rejection_reason: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    accounts: Mapped[List["Account"]] = relationship(back_populates="user", cascade="all, delete-orphan")
    beneficiaries: Mapped[List["Beneficiary"]] = relationship(back_populates="user", cascade="all, delete-orphan")
    split_rules: Mapped[List["SplitRule"]] = relationship(back_populates="user", cascade="all, delete-orphan")


class Account(Base):
    __tablename__ = "accounts"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    user_id: Mapped[Optional[str]] = mapped_column(ForeignKey("users.id"), index=True, nullable=True)
    account_type: Mapped[AccountType] = mapped_column(SAEnum(AccountType), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), default="NGN", nullable=False)

    name: Mapped[str] = mapped_column(String(120), nullable=False)
    category: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    description: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    target_amount_kobo: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)

    virtual_account_number: Mapped[Optional[str]] = mapped_column(String(30), unique=True, index=True, nullable=True)
    virtual_account_name: Mapped[Optional[str]] = mapped_column(String(150), nullable=True)
    virtual_bank_name: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    provider_customer_code: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    provider_account_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)

    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)

    user: Mapped[Optional["User"]] = relationship(back_populates="accounts")
    ledger_entries: Mapped[List["LedgerEntry"]] = relationship(back_populates="account")


class Beneficiary(Base):
    __tablename__ = "beneficiaries"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    category: Mapped[BeneficiaryCategory] = mapped_column(SAEnum(BeneficiaryCategory), nullable=False)
    bank_code: Mapped[str] = mapped_column(String(20), nullable=False)
    bank_name: Mapped[str] = mapped_column(String(120), nullable=False)
    account_number: Mapped[str] = mapped_column(String(30), nullable=False)
    account_name: Mapped[str] = mapped_column(String(150), nullable=False)
    narration: Mapped[Optional[str]] = mapped_column(String(140), nullable=True)
    provider_recipient_code: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)

    user: Mapped["User"] = relationship(back_populates="beneficiaries")


class SplitRule(Base):
    __tablename__ = "split_rules"
    __table_args__ = (
        UniqueConstraint("user_id", "destination_type", "destination_id", name="uq_one_rule_per_destination"),
        CheckConstraint("priority >= 1 AND priority <= 10", name="ck_priority_range"),
        CheckConstraint("allocation_value > 0", name="ck_positive_allocation"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    destination_type: Mapped[DestinationType] = mapped_column(SAEnum(DestinationType), nullable=False)
    destination_id: Mapped[str] = mapped_column(String(36), nullable=False)
    allocation_method: Mapped[AllocationMethod] = mapped_column(SAEnum(AllocationMethod), nullable=False)
    allocation_value: Mapped[int] = mapped_column(BigInteger, nullable=False)
    priority: Mapped[int] = mapped_column(Integer, default=5, nullable=False)
    status: Mapped[RuleStatus] = mapped_column(SAEnum(RuleStatus), default=RuleStatus.DRAFT, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    user: Mapped["User"] = relationship(back_populates="split_rules")


class SplitExecutionRun(Base):
    __tablename__ = "split_execution_runs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(150), unique=True, index=True, nullable=False)
    trigger_source: Mapped[str] = mapped_column(String(40), nullable=False)
    gross_salary_kobo: Mapped[int] = mapped_column(BigInteger, nullable=False)
    total_allocated_kobo: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    remainder_kobo: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    status: Mapped[str] = mapped_column(String(30), default="completed", nullable=False)
    summary_json: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class LedgerTransaction(Base):
    __tablename__ = "ledger_transactions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)
    split_run_id: Mapped[Optional[str]] = mapped_column(ForeignKey("split_execution_runs.id"), nullable=True)
    split_rule_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)

    idempotency_key: Mapped[str] = mapped_column(String(150), unique=True, index=True, nullable=False)
    tx_type: Mapped[TxType] = mapped_column(SAEnum(TxType), nullable=False)
    status: Mapped[TxStatus] = mapped_column(SAEnum(TxStatus), default=TxStatus.PENDING, nullable=False)
    amount_kobo: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), default="NGN", nullable=False)

    description: Mapped[str] = mapped_column(String(255), nullable=False)
    provider_reference: Mapped[Optional[str]] = mapped_column(String(150), index=True, nullable=True)
    failure_reason: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    metadata_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    entries: Mapped[List["LedgerEntry"]] = relationship(back_populates="transaction", cascade="all, delete-orphan")


class LedgerEntry(Base):
    __tablename__ = "ledger_entries"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    transaction_id: Mapped[str] = mapped_column(ForeignKey("ledger_transactions.id"), index=True, nullable=False)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), index=True, nullable=False)
    direction: Mapped[EntryDirection] = mapped_column(SAEnum(EntryDirection), nullable=False)
    amount_kobo: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), default="NGN", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)

    transaction: Mapped["LedgerTransaction"] = relationship(back_populates="entries")
    account: Mapped["Account"] = relationship(back_populates="ledger_entries")


class Notification(Base):
    __tablename__ = "notifications"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)
    event_type: Mapped[str] = mapped_column(String(60), nullable=False)
    title: Mapped[str] = mapped_column(String(150), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    is_read: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    actor_user_id: Mapped[Optional[str]] = mapped_column(String(36), index=True, nullable=True)
    action: Mapped[str] = mapped_column(String(100), index=True, nullable=False)
    resource_type: Mapped[str] = mapped_column(String(60), nullable=False)
    resource_id: Mapped[Optional[str]] = mapped_column(String(60), nullable=True)
    ip_address: Mapped[Optional[str]] = mapped_column(String(60), nullable=True)
    details_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
