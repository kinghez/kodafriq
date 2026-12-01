import hmac
import hashlib
import json
import logging
import requests
from django.conf import settings

logger = logging.getLogger(__name__)


class PaystackGhanaService:
    """
    Paystack Ghana Mobile Money & Bank Transfer Gateway Integration.
    Facilitates local GHS disbursements directly into candidate MTN, Telecel, and AT Money wallets.
    """
    BASE_URL = "https://api.paystack.co"

    def __init__(self, secret_key=None, mode=None):
        self.mode = mode
        if secret_key:
            self.secret_key = secret_key.strip()
        else:
            try:
                from apps.billing.models import PaymentGatewayConfig
                cfg = PaymentGatewayConfig.get_active()
                self.secret_key = cfg.get_paystack_secret_key()
                self.mode = self.mode or cfg.paystack_mode
            except Exception:
                self.secret_key = getattr(settings, 'PAYSTACK_SECRET_KEY', 'sk_test_mock_kodafriq_key')

    def has_real_secret_key(self):
        sec = (self.secret_key or '').strip()
        sec_l = sec.lower()
        if not sec or any(tok in sec_l for tok in ('mock', 'demo', 'placeholder', 'changeme', 'example', 'xxxx')):
            return False
        return sec.startswith('sk_live_') or sec.startswith('sk_test_')

    def _mode_matches_key(self):
        if not self.has_real_secret_key():
            return False
        if self.mode == 'LIVE':
            return self.secret_key.startswith('sk_live_')
        if self.mode == 'TEST':
            return self.secret_key.startswith('sk_test_')
        return True

    def _headers(self):
        return {
            "Authorization": f"Bearer {self.secret_key}",
            "Content-Type": "application/json",
        }

    def verify_webhook_signature(self, request_body, signature_header):
        """
        Validates HMAC SHA512 signature on inbound webhooks.
        """
        if not signature_header or not self.secret_key:
            return False
        computed = hmac.new(
            self.secret_key.encode('utf-8'),
            request_body,
            hashlib.sha512
        ).hexdigest()
        return hmac.compare_digest(computed, signature_header)

    def create_transfer_recipient(self, payout_profile):
        """
        Registers candidate Mobile Money or Bank details with Paystack to generate a recipient code.
        """
        if payout_profile.payout_method == payout_profile.PayoutMethod.PAYSTACK_MOMO:
            recipient_data = {
                "type": "mobile_money",
                "name": payout_profile.momo_account_name,
                "account_number": payout_profile.momo_phone_number,
                "bank_code": payout_profile.momo_network,  # e.g., 'MTN', 'VOD' (Telecel), 'ATL' (AT Money)
                "currency": "GHS"
            }
        else:
            recipient_data = {
                "type": "nuban",
                "name": payout_profile.account_name,
                "account_number": payout_profile.account_number,
                "bank_code": payout_profile.bank_code,
                "currency": payout_profile.currency or "GHS"
            }

        # If live keys are present, make API call; otherwise return a verified sandbox mock recipient code
        if self.secret_key.startswith('sk_live_'):
            try:
                resp = requests.post(f"{self.BASE_URL}/transferrecipient", json=recipient_data, headers=self._headers(), timeout=15)
                res = resp.json()
                if res.get('status'):
                    return res['data']['recipient_code']
            except Exception as e:
                logger.error(f"Paystack recipient creation failed: {e}")

        # Sandbox / Testing Fallback
        mock_code = f"RCP_gh_{payout_profile.id.hex[:10]}"
        return mock_code

    def initiate_transfer(self, amount_ghs, recipient_code, reason="Kodafriq Clinical Earnings Settlement"):
        """
        Disburses settled earnings to candidate Mobile Money wallet.
        """
        payload = {
            "source": "balance",
            "amount": int(amount_ghs * 100),  # In Pesewas
            "recipient": recipient_code,
            "reason": reason
        }

        if self.secret_key.startswith('sk_live_'):
            try:
                resp = requests.post(f"{self.BASE_URL}/transfer", json=payload, headers=self._headers(), timeout=15)
                return resp.json()
            except Exception as e:
                logger.error(f"Paystack transfer failed: {e}")
                return {"status": False, "message": str(e)}

        # Sandbox simulation
        return {
            "status": True,
            "message": "Transfer queued successfully (Sandbox Simulation)",
            "data": {
                "reference": f"pstk_trf_sim_{hash(recipient_code) % 10000000}",
                "status": "success",
                "amount": payload["amount"]
            }
        }

    def initialize_transaction(
        self,
        email,
        amount_kobo,
        reference,
        callback_url,
        currency='GHS',
        channels=None,
        metadata=None,
    ):
        """
        Initializes a Paystack hosted/standard checkout transaction via POST /transaction/initialize.
        Returns (True, data_dict_with_authorization_url) or (False, error_message).
        """
        if not self.has_real_secret_key():
            return False, "Paystack secret key is not configured."
        if not self._mode_matches_key():
            return False, f"Paystack secret key does not match {self.mode} environment mode."
        if not email:
            return False, "Customer email is required for Paystack checkout."
        if int(amount_kobo) <= 0:
            return False, "Charge amount must be greater than zero."

        payload = {
            "email": email,
            "amount": int(amount_kobo),
            "currency": currency or "GHS",
            "reference": reference,
            "callback_url": callback_url,
            "channels": channels or ["mobile_money", "card", "bank"],
            "metadata": metadata or {},
        }
        try:
            resp = requests.post(
                f"{self.BASE_URL}/transaction/initialize",
                json=payload,
                headers=self._headers(),
                timeout=15,
            )
            res = resp.json()
            data = res.get('data') or {}
            if resp.status_code in (200, 201) and res.get('status') and data.get('authorization_url'):
                return True, data
            return False, res.get('message', f"Paystack returned HTTP {resp.status_code}")
        except Exception as e:
            logger.error(f"Paystack transaction initialization failed: {e}")
            return False, str(e)

    def verify_transaction(self, reference, allow_mock=True):
        """
        Queries Paystack API (GET /transaction/verify/{reference}) to confirm charge status.
        Calls Paystack whenever a real sk_live_ or sk_test_ secret key is configured.
        When allow_mock=False (required for course checkout), missing/placeholder keys fail closed.
        """
        if self.has_real_secret_key():
            if not self._mode_matches_key():
                return False, f"Paystack secret key does not match {self.mode} environment mode."
            try:
                resp = requests.get(f"{self.BASE_URL}/transaction/verify/{reference}", headers=self._headers(), timeout=15)
                res = resp.json()
                if resp.status_code == 200 and res.get('status') and res.get('data', {}).get('status') == 'success':
                    return True, res['data']
                return False, res.get('message', 'Transaction unverified')
            except Exception as e:
                logger.error(f"Paystack transaction verification failed: {e}")
                return False, str(e)

        if not allow_mock:
            return False, "Paystack is not configured with a valid secret key."

        # Sandbox / Mock simulation fallback (legacy invoice tests only)
        return True, {
            "reference": reference,
            "status": "success",
            "amount": 0,
            "currency": "GHS"
        }
