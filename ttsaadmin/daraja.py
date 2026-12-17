"""
Daraja M-Pesa API service for TTSA tournament registration payments.

Ported from the Cusco SmartCampus implementation (accounts/daraja_service.py),
adapted to TTSA's singleton MpesaSettings model.
"""
import base64
import re
from datetime import datetime
from decimal import Decimal

import requests
from django.conf import settings as django_settings

from .models import MpesaSettings, TournamentPayment


class DarajaService:
    """Service for interacting with the Safaricom Daraja API (STK Push)."""

    def __init__(self, mpesa_settings=None, require_active=True):
        self.settings = mpesa_settings or MpesaSettings.get_settings()
        if require_active and not self.settings.is_active:
            raise ValueError('M-Pesa payments are not enabled')

        self.consumer_key = self.settings.get_consumer_key()
        self.consumer_secret = self.settings.get_consumer_secret()
        self.passkey = self.settings.get_passkey()
        self.shortcode = self.settings.shortcode

        missing = []
        if not self.consumer_key:
            missing.append('Consumer Key')
        if not self.consumer_secret:
            missing.append('Consumer Secret')
        if not self.passkey:
            missing.append('Passkey')
        if not self.shortcode:
            missing.append('Shortcode')
        if missing:
            raise ValueError(
                'M-Pesa configuration incomplete. Missing: ' + ', '.join(missing)
            )

    @classmethod
    def is_configured(cls):
        """True when M-Pesa is active and fully configured."""
        try:
            svc = cls()
            return bool(svc.consumer_key and svc.consumer_secret and svc.passkey and svc.shortcode)
        except Exception:
            return False

    def get_access_token(self):
        url = f"{self.settings.get_base_url()}/oauth/v1/generate?grant_type=client_credentials"
        credentials = f"{self.consumer_key}:{self.consumer_secret}"
        encoded = base64.b64encode(credentials.encode()).decode()
        headers = {
            'Authorization': f'Basic {encoded}',
            'Content-Type': 'application/json',
        }
        last_error = None
        for attempt in range(3):
            try:
                response = requests.get(url, headers=headers, timeout=30)
                if response.ok:
                    token = response.json().get('access_token')
                    if token:
                        return token
                    last_error = 'Empty access token in response'
                else:
                    last_error = f'{response.status_code} {response.text[:200]}'
            except requests.exceptions.RequestException as e:
                last_error = str(e)
            if attempt < 2:
                import time
                time.sleep(1)
        raise Exception(f'Failed to get access token: {last_error}')

    def generate_password(self):
        timestamp = datetime.now().strftime('%Y%m%d%H%M%S')
        data = f"{self.shortcode}{self.passkey}{timestamp}"
        return base64.b64encode(data.encode()).decode(), timestamp

    @staticmethod
    def normalize_phone(phone_number):
        """Normalize an M-Pesa phone number to 254XXXXXXXXX format."""
        phone = (phone_number or '').strip().replace(' ', '').replace('-', '')
        if phone.startswith('+'):
            phone = phone[1:]
        if phone.startswith('0'):
            phone = '254' + phone[1:]
        elif not phone.startswith('254'):
            phone = '254' + phone
        return phone

    def initiate_stk_push(self, amount, phone_number, account_reference, transaction_desc,
                          callback_url=None, payment=None):
        """
        Initiate an STK Push payment request.

        Returns dict with 'success' plus checkout/merchant request IDs on success.
        """
        phone = self.normalize_phone(phone_number)
        if len(phone) != 12 or not phone.startswith('254'):
            return {'success': False, 'error': 'Invalid phone number. Use e.g. 0712 345 678 or 254712345678.'}

        try:
            access_token = self.get_access_token()
        except Exception as e:
            return {'success': False, 'error': f'Failed to authenticate with M-Pesa: {str(e)}'}

        password, timestamp = self.generate_password()

        if not callback_url:
            callback_url = self.settings.callback_url or \
                f"{getattr(django_settings, 'SITE_URL', 'https://ttsa.co.ke')}/api/mpesa/callback/"

        # Daraja limits: AccountReference max 12 chars, TransactionDesc max 13 chars
        account_reference = re.sub(r'[^A-Za-z0-9-]', '', str(account_reference))[:12] or 'TTSA'
        transaction_desc = re.sub(
            r'\s+', ' ', re.sub(r'[^A-Za-z0-9 ]', '', str(transaction_desc))
        ).strip()[:13] or 'Tournament Fee'

        amount_str = str(int(round(float(amount), 0)))
        is_till = self.settings.account_type == 'till'
        payload = {
            'BusinessShortCode': str(self.shortcode),
            'Password': password,
            'Timestamp': timestamp,
            'TransactionType': 'CustomerBuyGoodsOnline' if is_till else 'CustomerPayBillOnline',
            'Amount': amount_str,
            'PartyA': phone,
            'PartyB': str(self.settings.party_b),
            'PhoneNumber': phone,
            'CallBackURL': callback_url,
            'TransactionDesc': transaction_desc,
        }
        if not is_till:
            payload['AccountReference'] = account_reference

        url = f"{self.settings.get_base_url()}/mpesa/stkpush/v1/processrequest"
        headers = {
            'Authorization': f'Bearer {access_token}',
            'Content-Type': 'application/json',
        }

        try:
            response = requests.post(url, json=payload, headers=headers, timeout=30)
            try:
                data = response.json()
            except Exception:
                data = {}
            if not response.ok:
                err = (data.get('errorMessage') or data.get('error_description')
                       or data.get('ResponseDescription') or response.text or response.reason)
                return {'success': False, 'error': f'M-Pesa API error ({response.status_code}): {err}'}

            if str(data.get('ResponseCode')) == '0':
                checkout_id = data.get('CheckoutRequestID')
                if payment is not None and checkout_id:
                    payment.checkout_request_id = checkout_id
                    payment.merchant_request_id = data.get('MerchantRequestID', '')
                    payment.status = 'processing'
                    payment.save(update_fields=[
                        'checkout_request_id', 'merchant_request_id', 'status', 'updated_at'
                    ])
                return {
                    'success': True,
                    'merchant_request_id': data.get('MerchantRequestID'),
                    'checkout_request_id': checkout_id,
                    'response_description': data.get('CustomerMessage', 'Payment request sent to your phone'),
                }

            return {
                'success': False,
                'error': data.get('errorMessage') or data.get('ResponseDescription', 'Payment request failed'),
                'response_code': data.get('ResponseCode'),
            }
        except requests.exceptions.RequestException as e:
            return {'success': False, 'error': f'Failed to initiate payment: {str(e)}'}

    def query_stk_status(self, checkout_request_id):
        """Query the status of an STK push request."""
        try:
            access_token = self.get_access_token()
        except Exception as e:
            return {'error': str(e)}

        password, timestamp = self.generate_password()
        url = f"{self.settings.get_base_url()}/mpesa/stkpushquery/v1/query"
        headers = {
            'Authorization': f'Bearer {access_token}',
            'Content-Type': 'application/json',
        }
        payload = {
            'BusinessShortCode': str(self.shortcode),
            'Password': password,
            'Timestamp': timestamp,
            'CheckoutRequestID': checkout_request_id,
        }
        try:
            response = requests.post(url, json=payload, headers=headers, timeout=30)
            response.raise_for_status()
            return response.json()
        except requests.exceptions.RequestException as e:
            return {'error': str(e)}

    def process_callback(self, callback_data):
        """
        Process the Daraja STK push callback.

        Verifies the payment against the stored transaction AND a live
        stkpushquery before marking anything paid. Idempotent: completed
        payments return early.
        """
        try:
            stk = callback_data.get('Body', {}).get('stkCallback', {})
            checkout_request_id = stk.get('CheckoutRequestID')
            result_code = stk.get('ResultCode')
            result_desc = stk.get('ResultDesc', '')

            payment = TournamentPayment.objects.select_related(
                'registration', 'tournament'
            ).filter(checkout_request_id=checkout_request_id).first()

            if not payment:
                return {'success': False, 'error': 'Unknown payment transaction'}

            if payment.status == 'completed':
                return {'success': True, 'message': 'Payment already processed'}

            # Extract callback metadata
            metadata = {}
            for item in stk.get('CallbackMetadata', {}).get('Item', []):
                metadata[item.get('Name')] = item.get('Value')

            if result_code == 0:
                # Verify with a live STK query - never trust the callback alone
                try:
                    query_result = self.query_stk_status(checkout_request_id)
                except Exception as exc:
                    query_result = {'error': str(exc)}
                if (not isinstance(query_result, dict)
                        or str(query_result.get('ResultCode')) != '0'
                        or 'error' in query_result):
                    payment.status = 'verification_failed'
                    payment.result_desc = f'Callback verification failed: {query_result}'
                    payment.callback_data = callback_data
                    payment.save(update_fields=['status', 'result_desc', 'callback_data', 'updated_at'])
                    return {'success': False, 'error': 'Payment could not be verified with M-Pesa'}

                from django.utils import timezone
                receipt = metadata.get('MpesaReceiptNumber', '')

                # Prevent duplicate records for the same M-Pesa receipt
                if receipt and TournamentPayment.objects.filter(
                    mpesa_receipt_number=receipt
                ).exclude(pk=payment.pk).exists():
                    payment.status = 'completed'
                    payment.mpesa_receipt_number = receipt
                    payment.result_code = result_code
                    payment.result_desc = result_desc
                    payment.paid_at = timezone.now()
                    payment.callback_data = callback_data
                    payment.save()
                    return {'success': True, 'message': 'Payment already recorded'}

                payment.status = 'completed'
                payment.mpesa_receipt_number = receipt or None
                payment.result_code = str(result_code)
                payment.result_desc = result_desc
                payment.paid_at = timezone.now()
                payment.callback_data = callback_data
                payment.save()

                # Activate the linked registration (only if still awaiting payment)
                registration = payment.registration
                if registration and registration.status == 'pending_payment':
                    registration.status = 'registered'
                    registration.payment_status = 'paid'
                    registration.save(update_fields=['status', 'payment_status', 'updated_at'])

                # SMS confirmation to the paying phone
                self._send_registration_sms(payment, receipt)

                return {
                    'success': True,
                    'message': 'Payment processed successfully',
                    'receipt_number': receipt,
                }

            # Payment failed / cancelled by user
            payment.status = 'failed' if result_code != 1032 else 'cancelled'
            payment.result_code = str(result_code)
            payment.result_desc = result_desc
            payment.callback_data = callback_data
            payment.save(update_fields=['status', 'result_code', 'result_desc', 'callback_data', 'updated_at'])

            registration = payment.registration
            if registration and registration.status == 'pending_payment':
                registration.status = 'withdrawn'
                registration.payment_status = 'unpaid'
                registration.save(update_fields=['status', 'payment_status', 'updated_at'])
                # Release the held slot
                tournament = payment.tournament
                if tournament.current_players > 0:
                    tournament.current_players -= 1
                    tournament.save(update_fields=['current_players'])

            return {'success': False, 'error': result_desc or 'Payment failed', 'result_code': result_code}

        except Exception as e:
            return {'success': False, 'error': f'Error processing callback: {str(e)}'}

    @staticmethod
    def _send_registration_sms(payment, receipt):
        """Send a short M-Pesa payment confirmation SMS. Never raises."""
        try:
            from .eleza_sms_service import get_eleza_sms_service
            amount = f"{payment.amount:,.0f}"
            tournament_name = payment.tournament.name if payment.tournament else 'the tournament'
            message = (
                f"TTSA: Payment of KES {amount} received via M-Pesa. "
                f"Code: {receipt or 'N/A'}. You are registered for {tournament_name}. "
                f"See you there!"
            )
            get_eleza_sms_service().send_transactional_sms(
                phone_number=payment.phone_number,
                message=message,
            )
        except Exception as e:
            import logging
            logging.getLogger(__name__).warning(f"Tournament payment SMS failed: {e}")
