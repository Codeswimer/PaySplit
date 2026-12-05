from __future__ import annotations

import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Optional

import httpx
from fastapi import HTTPException, status

from ..config import (
    _json_or_empty,
    logger,
    mask_id_number,
    provider_mocks_allowed,
    settings,
    strip_data_uri,
)
from ..enums import KycIdType, KycStatus
from ..models import User

@dataclass
class VerificationOutcome:
    status: KycStatus
    reference: str
    masked_id: str
    message: str
    raw_provider_status: str


class VerificationProvider(ABC):
    @abstractmethod
    async def verify_identity_and_liveness(
        self,
        *,
        user: User,
        id_type: KycIdType,
        id_number: str,
        selfie_base64: Optional[str] = None,
    ) -> VerificationOutcome:
        raise NotImplementedError


class DojahNigeriaAdapter(VerificationProvider):
    """Nigerian NIN/BVN lookup plus liveness check through Dojah."""

    def __init__(self) -> None:
        self.base_url = settings.DOJAH_BASE_URL.rstrip("/")
        self.headers = {
            "AppId": settings.DOJAH_APP_ID,
            "Authorization": settings.DOJAH_SECRET_KEY,
            "Content-Type": "application/json",
        }

    @property
    def configured(self) -> bool:
        return bool(settings.DOJAH_APP_ID and settings.DOJAH_SECRET_KEY)

    async def verify_identity_and_liveness(
        self,
        *,
        user: User,
        id_type: KycIdType,
        id_number: str,
        selfie_base64: Optional[str] = None,
    ) -> VerificationOutcome:
        masked = mask_id_number(id_number)
        ref = f"dojah_{uuid.uuid4().hex[:12]}"

        if id_type not in (KycIdType.NIN, KycIdType.BVN):
            return VerificationOutcome(
                status=KycStatus.ACTION_REQUIRED,
                reference=ref,
                masked_id=masked,
                message="Dojah verifies Nigerian NIN or BVN numbers, not passports.",
                raw_provider_status="unsupported_id_type",
            )

        if not selfie_base64 or len(selfie_base64.strip()) < 10:
            return VerificationOutcome(
                status=KycStatus.ACTION_REQUIRED,
                reference=ref,
                masked_id=masked,
                message="Liveness selfie image payload is required to complete Nigerian KYC.",
                raw_provider_status="missing_liveness",
            )

        if not self.configured:
            if not provider_mocks_allowed():
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Dojah credentials are not configured, so KYC cannot be submitted.",
                )
            logger.info("Dojah mock mode: approving %s for user %s", masked, user.id)
            return VerificationOutcome(
                status=KycStatus.APPROVED,
                reference=ref,
                masked_id=masked,
                message="Sandbox KYC approved without contacting Dojah (ALLOW_PROVIDER_MOCKS).",
                raw_provider_status="mock_approved",
            )

        is_bvn = id_type == KycIdType.BVN
        endpoint = f"{self.base_url}/api/v1/kyc/bvn/full" if is_bvn else f"{self.base_url}/api/v1/kyc/nin"
        params = {"bvn": id_number} if is_bvn else {"nin": id_number}

        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.get(endpoint, headers=self.headers, params=params)
                data = _json_or_empty(resp)
                logger.info("Dojah identity response status=%s", resp.status_code)

                if resp.status_code != 200 or not ("entity" in data or data.get("status") is True):
                    return VerificationOutcome(
                        status=KycStatus.REJECTED,
                        reference=ref,
                        masked_id=masked,
                        message=str(data.get("error") or "Identity verification failed."),
                        raw_provider_status=f"http_{resp.status_code}",
                    )

                liveness = await client.post(
                    f"{self.base_url}/api/v1/ml/liveness",
                    headers=self.headers,
                    json={"image": strip_data_uri(selfie_base64)},
                )
                logger.info("Dojah liveness response status=%s", liveness.status_code)
                if liveness.status_code != 200:
                    return VerificationOutcome(
                        status=KycStatus.PENDING_REVIEW,
                        reference=ref,
                        masked_id=masked,
                        message="Identity matched but liveness is still awaiting provider confirmation.",
                        raw_provider_status=f"liveness_http_{liveness.status_code}",
                    )

                return VerificationOutcome(
                    status=KycStatus.APPROVED,
                    reference=ref,
                    masked_id=masked,
                    message="Nigerian identity and liveness verification approved.",
                    raw_provider_status="verified",
                )
        except httpx.HTTPError as exc:
            logger.warning("Dojah request failed: %s", exc)
            return VerificationOutcome(
                status=KycStatus.PENDING_REVIEW,
                reference=ref,
                masked_id=masked,
                message="Verification submitted and queued for provider confirmation.",
                raw_provider_status="network_retry_pending",
            )


class InternationalKycAdapter(VerificationProvider):
    """Non-Nigerian KYC. No vendor is wired up yet, so submissions go to manual review."""

    async def verify_identity_and_liveness(
        self,
        *,
        user: User,
        id_type: KycIdType,
        id_number: str,
        selfie_base64: Optional[str] = None,
    ) -> VerificationOutcome:
        masked = mask_id_number(id_number)
        ref = f"intl_kyc_{uuid.uuid4().hex[:12]}"
        if not selfie_base64 or len(id_number.strip()) < 6:
            return VerificationOutcome(
                status=KycStatus.REJECTED,
                reference=ref,
                masked_id=masked,
                message="Valid document number and liveness selfie are required.",
                raw_provider_status="invalid_submission",
            )
        if not provider_mocks_allowed():
            return VerificationOutcome(
                status=KycStatus.PENDING_REVIEW,
                reference=ref,
                masked_id=masked,
                message="No international verification provider is configured; queued for manual review.",
                raw_provider_status="provider_not_configured",
            )
        logger.info("International KYC mock mode: approving %s for user %s", masked, user.id)
        return VerificationOutcome(
            status=KycStatus.APPROVED,
            reference=ref,
            masked_id=masked,
            message="Sandbox international KYC approved (ALLOW_PROVIDER_MOCKS).",
            raw_provider_status="mock_approved",
        )


def get_verification_provider(country_code: Optional[str]) -> VerificationProvider:
    if (country_code or "NG").upper() == "NG":
        return DojahNigeriaAdapter()
    return InternationalKycAdapter()
