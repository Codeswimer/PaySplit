from __future__ import annotations

import hashlib
import hmac
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Optional

import httpx
from fastapi import HTTPException, status

from ..config import _json_or_empty, logger, provider_mocks_allowed, settings
from ..enums import TxStatus
from ..models import User

@dataclass
class VirtualAccountDetails:
    account_number: str
    account_name: str
    bank_name: str
    customer_code: str
    provider_account_id: str


@dataclass
class ResolvedBankAccount:
    account_number: str
    account_name: str
    bank_code: str


@dataclass
class TransferResult:
    status: TxStatus
    reference: str
    recipient_code: str
    message: str


class PaymentProvider(ABC):
    @abstractmethod
    async def provision_virtual_account(self, user: User) -> VirtualAccountDetails:
        raise NotImplementedError

    @abstractmethod
    async def resolve_bank_account(self, account_number: str, bank_code: str) -> ResolvedBankAccount:
        raise NotImplementedError

    @abstractmethod
    async def initiate_transfer(
        self,
        *,
        amount_kobo: int,
        recipient_name: str,
        account_number: str,
        bank_code: str,
        reason: str,
        reference: str,
        existing_recipient_code: Optional[str] = None,
    ) -> TransferResult:
        raise NotImplementedError

    @abstractmethod
    def verify_webhook_signature(self, raw_body: bytes, signature: Optional[str]) -> bool:
        raise NotImplementedError


TRANSFER_STATUS_MAP = {
    "success": TxStatus.SUCCESS,
    "otp": TxStatus.PENDING,
    "pending": TxStatus.PENDING,
    "failed": TxStatus.FAILED,
    "reversed": TxStatus.FAILED,
    "abandoned": TxStatus.FAILED,
}


class PaystackPaymentAdapter(PaymentProvider):
    def __init__(self) -> None:
        self.base_url = settings.PAYSTACK_BASE_URL.rstrip("/")
        self.headers = {
            "Authorization": f"Bearer {settings.PAYSTACK_SECRET_KEY}",
            "Content-Type": "application/json",
        }

    @property
    def configured(self) -> bool:
        return bool(settings.PAYSTACK_SECRET_KEY)

    def _require_credentials(self, action: str) -> None:
        if self.configured:
            return
        if not provider_mocks_allowed():
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=f"Paystack is not configured, so {action} is unavailable.",
            )
        logger.info("Paystack mock mode: %s handled locally for sandbox", action)

    @staticmethod
    def _sandbox_virtual_account(user: User, customer_code: str = "") -> VirtualAccountDetails:
        suffix = int(hashlib.sha256(user.id.encode()).hexdigest()[:8], 16) % 10**8
        return VirtualAccountDetails(
            account_number=f"90{suffix:08d}",
            account_name=f"PAYSPLIT/{user.first_name.upper()} {user.last_name.upper()}",
            bank_name="Paystack Mock Bank",
            customer_code=customer_code or f"CUS_mock_{user.id[:8]}",
            provider_account_id=f"dva_mock_{user.id[:8]}",
        )

    async def provision_virtual_account(self, user: User) -> VirtualAccountDetails:
        self._require_credentials("virtual account creation")
        if not self.configured:
            return self._sandbox_virtual_account(user)

        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                cust_resp = await client.post(
                    f"{self.base_url}/customer",
                    headers=self.headers,
                    json={
                        "email": user.email,
                        "first_name": user.first_name,
                        "last_name": user.last_name,
                        "phone": user.phone_number or "+2348000000000",
                    },
                )
                cust_data = _json_or_empty(cust_resp)
                customer_code = (cust_data.get("data") or {}).get("customer_code")
                if cust_resp.status_code not in (200, 201) or not customer_code:
                    raise HTTPException(
                        status_code=status.HTTP_502_BAD_GATEWAY,
                        detail=str(cust_data.get("message") or "Paystack customer creation failed."),
                    )

                dva_resp = await client.post(
                    f"{self.base_url}/dedicated_account",
                    headers=self.headers,
                    json={"customer": customer_code, "preferred_bank": settings.PAYSTACK_PREFERRED_BANK},
                )
                dva_data = _json_or_empty(dva_resp)
                logger.info("Paystack DVA response status=%s", dva_resp.status_code)
                info = dva_data.get("data") or {}
                if not (
                    dva_resp.status_code in (200, 201) and dva_data.get("status") and info.get("account_number")
                ):
                    message = str(dva_data.get("message") or "Paystack dedicated account creation failed.")
                    if settings.ENVIRONMENT == "sandbox" and 400 <= dva_resp.status_code < 500:
                        # Dedicated NUBANs are a Paystack add-on some sandbox businesses
                        # do not have, so the demo still needs a local account to pay into.
                        logger.warning(
                            "Paystack cannot issue a dedicated NUBAN (%s); using a sandbox virtual account instead.",
                            message,
                        )
                        return self._sandbox_virtual_account(user, customer_code)
                    raise HTTPException(
                        status_code=status.HTTP_502_BAD_GATEWAY,
                        detail=message,
                    )

                bank_info = info.get("bank") or {}
                return VirtualAccountDetails(
                    account_number=str(info["account_number"]),
                    account_name=str(info.get("account_name") or f"PaySplit / {user.first_name} {user.last_name}"),
                    bank_name=str(bank_info.get("name") or ""),
                    customer_code=customer_code,
                    provider_account_id=str(info.get("id") or ""),
                )
        except httpx.HTTPError as exc:
            logger.warning("Paystack DVA request failed: %s", exc)
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Paystack did not respond while creating the virtual account. Try again shortly.",
            ) from exc

    async def resolve_bank_account(self, account_number: str, bank_code: str) -> ResolvedBankAccount:
        self._require_credentials("bank account resolution")
        if not self.configured:
            # Sandbox has no real NUBAN lookup, so echo the number back unverified.
            return ResolvedBankAccount(
                account_number=account_number,
                account_name=f"SANDBOX UNVERIFIED ACCOUNT ({account_number[-4:]})",
                bank_code=bank_code,
            )

        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.get(
                    f"{self.base_url}/bank/resolve",
                    headers=self.headers,
                    params={"account_number": account_number, "bank_code": bank_code},
                )
                data = _json_or_empty(resp)
                if resp.status_code == 200 and data.get("status"):
                    resolved = data["data"]
                    return ResolvedBankAccount(
                        account_number=str(resolved["account_number"]),
                        account_name=str(resolved["account_name"]),
                        bank_code=bank_code,
                    )
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=str(data.get("message") or "Unable to resolve bank account number."),
                )
        except httpx.HTTPError as exc:
            logger.warning("Paystack resolve request failed: %s", exc)
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Paystack did not respond while resolving the account. Try again shortly.",
            ) from exc

    async def initiate_transfer(
        self,
        *,
        amount_kobo: int,
        recipient_name: str,
        account_number: str,
        bank_code: str,
        reason: str,
        reference: str,
        existing_recipient_code: Optional[str] = None,
    ) -> TransferResult:
        self._require_credentials("payouts")
        if not self.configured:
            return TransferResult(
                status=TxStatus.SUCCESS,
                reference=reference,
                recipient_code=existing_recipient_code or f"RCP_mock_{uuid.uuid4().hex[:10]}",
                message="Sandbox payout recorded without contacting Paystack (ALLOW_PROVIDER_MOCKS).",
            )

        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                recipient_code = existing_recipient_code
                if not recipient_code:
                    rec_resp = await client.post(
                        f"{self.base_url}/transferrecipient",
                        headers=self.headers,
                        json={
                            "type": "nuban",
                            "name": recipient_name,
                            "account_number": account_number,
                            "bank_code": bank_code,
                            "currency": "NGN",
                        },
                    )
                    rec_data = _json_or_empty(rec_resp)
                    if rec_resp.status_code in (200, 201) and rec_data.get("status"):
                        recipient_code = rec_data["data"]["recipient_code"]
                    else:
                        return TransferResult(
                            status=TxStatus.FAILED,
                            reference=reference,
                            recipient_code="",
                            message=str(rec_data.get("message") or "Paystack recipient creation failed."),
                        )

                tx_resp = await client.post(
                    f"{self.base_url}/transfer",
                    headers=self.headers,
                    json={
                        "source": "balance",
                        "amount": amount_kobo,
                        "recipient": recipient_code,
                        "reason": reason,
                        "reference": reference,
                    },
                )
                tx_data = _json_or_empty(tx_resp)
                logger.info("Paystack transfer response status=%s", tx_resp.status_code)

                if tx_resp.status_code in (200, 201) and tx_data.get("status"):
                    raw_status = str((tx_data.get("data") or {}).get("status") or "pending")
                    return TransferResult(
                        status=TRANSFER_STATUS_MAP.get(raw_status, TxStatus.PENDING),
                        reference=reference,
                        recipient_code=recipient_code,
                        message=str(tx_data.get("message") or "Transfer initiated."),
                    )

                return TransferResult(
                    status=TxStatus.FAILED,
                    reference=reference,
                    recipient_code=recipient_code,
                    message=str(tx_data.get("message") or "Paystack transfer failed."),
                )
        except httpx.HTTPError as exc:
            logger.warning("Paystack transfer request failed: %s", exc)
            return TransferResult(
                status=TxStatus.FAILED,
                reference=reference,
                recipient_code=existing_recipient_code or "",
                message="Paystack did not respond while sending the payout.",
            )

    def verify_webhook_signature(self, raw_body: bytes, signature: Optional[str]) -> bool:
        if not signature or not settings.PAYSTACK_SECRET_KEY:
            return False
        computed = hmac.new(
            settings.PAYSTACK_SECRET_KEY.encode("utf-8"),
            raw_body,
            hashlib.sha512,
        ).hexdigest()
        return hmac.compare_digest(computed, signature)


def get_payment_provider() -> PaymentProvider:
    return PaystackPaymentAdapter()
