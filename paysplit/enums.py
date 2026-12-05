from __future__ import annotations

import enum

class UserRole(str, enum.Enum):
    USER = "user"
    ADMIN = "admin"


class KycStatus(str, enum.Enum):
    NOT_STARTED = "not_started"
    IN_PROGRESS = "in_progress"
    PENDING_REVIEW = "pending_review"
    ACTION_REQUIRED = "action_required"
    APPROVED = "approved"
    REJECTED = "rejected"


class KycIdType(str, enum.Enum):
    BVN = "bvn"
    NIN = "nin"
    PASSPORT = "passport"


class AccountType(str, enum.Enum):
    SALARY_COLLECTION = "salary_collection"
    SAVINGS_WALLET = "savings_wallet"
    EXTERNAL_CLEARING = "external_clearing"
    SYSTEM_FUNDING = "system_funding"


class WalletCategory(str, enum.Enum):
    SAVINGS = "Savings"
    EMERGENCY = "Emergency"
    RENT = "Rent"
    BILLS = "Bills"
    EDUCATION = "Education"
    TRAVEL = "Travel"
    INVESTMENT = "Investment"
    OTHER = "Other"


class BeneficiaryCategory(str, enum.Enum):
    FAMILY = "Family"
    PERSONAL = "Personal"
    RENT = "Rent"
    UTILITIES = "Utilities"
    EDUCATION = "Education"
    BILLS = "Bills"
    OTHER = "Other"


class DestinationType(str, enum.Enum):
    WALLET = "wallet"
    BENEFICIARY = "beneficiary"


class AllocationMethod(str, enum.Enum):
    FIXED = "fixed"
    PERCENTAGE = "percentage"


class RuleStatus(str, enum.Enum):
    DRAFT = "draft"
    ACTIVE = "active"
    PAUSED = "paused"


class EntryDirection(str, enum.Enum):
    DEBIT = "DEBIT"
    CREDIT = "CREDIT"


class TxType(str, enum.Enum):
    SALARY_PAYIN = "salary_payin"
    SPLIT_WALLET_ALLOCATION = "split_wallet_allocation"
    SPLIT_BENEFICIARY_PAYOUT = "split_beneficiary_payout"
    WALLET_TO_SALARY_MOVE = "wallet_to_salary_move"


class TxStatus(str, enum.Enum):
    PENDING = "pending"
    SUCCESS = "success"
    FAILED = "failed"
    RETRYING = "retrying"
