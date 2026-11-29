"""
Multi-provider SMS gateway dispatcher.

Reads the active SMSGatewayConfig for the current tenant and routes
send/balance calls to the correct provider SDK.

Supported providers:
  1. Africa's Talking
  2. Twilio
  3. Vonage (Nexmo)
  4. Infobip
  5. Beem Africa
  6. Advanta SMS
  7. Hubtel
  8. Bytewave
  9. BlessedTexts
  10. Texin
  11. Celcom Africa
  12. Talksasa
"""
import logging
import re
import requests
import time
from decimal import Decimal
from typing import Dict, Any, Optional, Tuple

from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from django.conf import settings
from django.utils import timezone

logger = logging.getLogger(__name__)


def _fmt_phone(phone: str) -> str:
    """Normalise phone to +2547xxxx format."""
    phone = ''.join(filter(str.isdigit, str(phone)))
    if phone.startswith('0'):
        phone = '254' + phone[1:]
    elif phone.startswith('7') or phone.startswith('1'):
        phone = '254' + phone
    elif not phone.startswith('254'):
        phone = '254' + phone.lstrip('+')
    return f"+{phone}"


# ─── PROVIDER BACKENDS ───────────────────────────────────────────

class AfricasTalkingBackend:
    def __init__(self, api_key: str, username: str, sender_id: str = '', **kw):
        import africastalking
        self.api_key = api_key
        self.username = username
        self.sender_id = sender_id or None
        africastalking.initialize(username=username, api_key=api_key)
        self.sms = africastalking.SMS

    def send(self, to: str, message: str) -> Tuple[bool, str, Decimal]:
        resp = self.sms.send(message=message, recipients=[to],
                             sender_id=self.sender_id, enqueue=True)
        r = resp['SMSMessageData']['Recipients'][0]
        ok = r['status'] == 'Success'
        return ok, r.get('messageId', ''), Decimal(str(r.get('cost', '0')).replace('KES ', ''))

    def get_balance(self) -> Dict[str, Any]:
        resp = requests.get(
            "https://api.africastalking.com/version1/user",
            headers={"apiKey": self.api_key, "Accept": "application/json"},
            params={"username": self.username},
            timeout=10,
        )
        resp.raise_for_status()
        bal_str = resp.json().get('balance', '0')
        balance = float(bal_str.replace('KES ', '').strip())
        return {'balance': balance, 'currency': 'KES'}


class TwilioBackend:
    def __init__(self, api_key: str, api_secret: str, sender_id: str = '', **kw):
        from twilio.rest import Client
        self.client = Client(api_key, api_secret)
        self.from_number = sender_id

    def send(self, to: str, message: str) -> Tuple[bool, str, Decimal]:
        msg = self.client.messages.create(body=message, from_=self.from_number, to=to)
        return True, msg.sid, Decimal('0.00')

    def get_balance(self) -> Dict[str, Any]:
        bal = self.client.api.v2010.account.balance.fetch()
        return {'balance': float(bal.balance), 'currency': bal.currency}


class VonageBackend:
    def __init__(self, api_key: str, api_secret: str, sender_id: str = '', **kw):
        self.api_key = api_key
        self.api_secret = api_secret
        self.sender_id = sender_id or 'NETILY'

    def send(self, to: str, message: str) -> Tuple[bool, str, Decimal]:
        resp = requests.post("https://rest.nexmo.com/sms/json", json={
            "from": self.sender_id, "to": to.lstrip('+'),
            "text": message, "api_key": self.api_key, "api_secret": self.api_secret,
        }, timeout=15)
        data = resp.json()['messages'][0]
        ok = data['status'] == '0'
        return ok, data.get('message-id', ''), Decimal(data.get('message-price', '0'))

    def get_balance(self) -> Dict[str, Any]:
        resp = requests.get("https://rest.nexmo.com/account/get-balance",
                            params={"api_key": self.api_key, "api_secret": self.api_secret}, timeout=10)
        data = resp.json()
        return {'balance': float(data.get('value', 0)), 'currency': 'EUR'}


class InfobipBackend:
    def __init__(self, api_key: str, sender_id: str = '', extra_config: dict = None, **kw):
        self.api_key = api_key
        self.sender_id = sender_id or 'NETILY'
        self.base_url = (extra_config or {}).get('base_url', 'https://api.infobip.com')

    def send(self, to: str, message: str) -> Tuple[bool, str, Decimal]:
        resp = requests.post(f"{self.base_url}/sms/2/text/advanced", json={
            "messages": [{"from": self.sender_id, "destinations": [{"to": to.lstrip('+')}], "text": message}]
        }, headers={"Authorization": f"App {self.api_key}"}, timeout=15)
        data = resp.json()
        msg = data.get('messages', [{}])[0]
        ok = msg.get('status', {}).get('groupName') == 'PENDING'
        return ok, msg.get('messageId', ''), Decimal('0.00')

    def get_balance(self) -> Dict[str, Any]:
        resp = requests.get(f"{self.base_url}/account/1/balance",
                            headers={"Authorization": f"App {self.api_key}"}, timeout=10)
        data = resp.json()
        return {'balance': float(data.get('balance', 0)), 'currency': data.get('currency', 'EUR')}


class BeemBackend:
    def __init__(self, api_key: str, api_secret: str, sender_id: str = '', **kw):
        self.api_key = api_key
        self.api_secret = api_secret
        self.sender_id = sender_id or 'NETILY'

    def send(self, to: str, message: str) -> Tuple[bool, str, Decimal]:
        resp = requests.post("https://apisms.beem.africa/v1/send", json={
            "source_addr": self.sender_id,
            "message": message,
            "recipients": [{"recipient_id": 1, "dest_addr": to.lstrip('+')}],
            "encoding": 0,
        }, auth=(self.api_key, self.api_secret), timeout=15)
        data = resp.json()
        ok = data.get('code') == 100
        return ok, str(data.get('request_id', '')), Decimal('0.00')

    def get_balance(self) -> Dict[str, Any]:
        resp = requests.get("https://apisms.beem.africa/public/v1/vendors/balance",
                            auth=(self.api_key, self.api_secret), timeout=10)
        data = resp.json()
        return {'balance': float(data.get('data', {}).get('credit_balance', 0)), 'currency': 'TZS'}


class AdvantaBackend:
    def __init__(self, api_key: str, extra_config: dict = None, sender_id: str = '', **kw):
        self.api_key = api_key
        self.sender_id = sender_id or 'NETILY'
        self.partner_id = (extra_config or {}).get('partner_id', '')

    def send(self, to: str, message: str) -> Tuple[bool, str, Decimal]:
        resp = requests.post("https://quicksms.advantasms.com/api/services/sendsms/", json={
            "apikey": self.api_key, "partnerID": self.partner_id,
            "message": message, "shortcode": self.sender_id,
            "mobile": to.lstrip('+'),
        }, timeout=15)
        data = resp.json()
        ok = 'success' in str(data.get('responses', [{}])[0].get('response-description', '')).lower()
        return ok, str(data.get('responses', [{}])[0].get('messageid', '')), Decimal('0.00')

    def get_balance(self) -> Dict[str, Any]:
        resp = requests.post("https://quicksms.advantasms.com/api/services/getbalance/",
                             json={"apikey": self.api_key, "partnerID": self.partner_id}, timeout=10)
        data = resp.json()
        return {'balance': float(data.get('credit', 0)), 'currency': 'KES'}


# ── Celcom module-level session ─────────────────────────────────
# Reuses TLS connections (much faster for bursts of reminders).
# Retries only on connect errors, so a message can never be sent twice.
_CELCOM_SESSION = requests.Session()
_CELCOM_SESSION.mount(
    'https://',
    HTTPAdapter(
        pool_connections=10,
        pool_maxsize=50,
        max_retries=Retry(total=2, connect=2, read=0, status=0,
                          backoff_factor=0.3, allowed_methods=None),
    ),
)


class CelcomBackend:
    """
    Celcom Africa SMS backend.
    Auth: apikey + partnerID in JSON body. Success: responses[0]['respose-code'] == 200 (sic).
    Celcom returns useful JSON even on 4xx/422, so we NEVER raise_for_status() blindly.
    """
    BASE_URL = 'https://isms.celcomafrica.com/api/services'

    ERROR_CODES = {
        '1001': 'Invalid sender id',
        '1002': 'Network not allowed',
        '1003': 'Invalid mobile number',
        '1004': 'Low bulk credits',
        '1005': 'Failed. System error',
        '1006': 'Invalid credentials',
        '1007': 'Failed. System error',
        '1009': 'Unsupported data type',
        '1010': 'Unsupported request type',
        '4090': 'Internal error. Try again after 5 minutes',
        '4091': 'No Partner ID is set',
        '4092': 'No API key provided',
        '4093': 'Details not found',
    }

    def __init__(self, api_key: str, extra_config: dict = None, sender_id: str = '', **kw):
        cfg = extra_config or {}
        self.api_key = (api_key or '').strip()
        self.sender_id = (sender_id or 'INFOTEXT').strip()
        self.partner_id = str(
            cfg.get('partner_id') or cfg.get('partnerID') or cfg.get('partnerId') or ''
        ).strip()

    # ── internals ──────────────────────────────────────────────
    def _creds(self) -> Dict[str, str]:
        missing = []
        if not self.api_key:
            missing.append('API Key')
        if not self.partner_id:
            missing.append('Partner ID')
        if missing:
            raise RuntimeError(
                f"Celcom config incomplete: missing {', '.join(missing)}. "
                "Set it in SMS → Gateway."
            )
        return {'apikey': self.api_key, 'partnerID': self.partner_id}

    @staticmethod
    def _msisdn(to: str) -> str:
        digits = ''.join(ch for ch in str(to or '') if ch.isdigit())
        if digits.startswith('0') and len(digits) == 10:
            digits = '254' + digits[1:]
        elif len(digits) == 9 and digits[0] in '17':
            digits = '254' + digits
        return digits

    @staticmethod
    def _extract_error(data, http_status: int) -> str:
        """Turn any Celcom/validation error shape into one readable string."""
        if isinstance(data, dict):
            resp = data.get('responses')
            if isinstance(resp, list) and resp and isinstance(resp[0], dict):
                r = resp[0]
                code = str(r.get('respose-code', r.get('response-code', '')))
                return (CelcomBackend.ERROR_CODES.get(code)
                        or r.get('response-description')
                        or f'Error code {code}')
            detail = data.get('detail')
            if isinstance(detail, list):  # 422 validation style
                parts = []
                for d in detail:
                    if isinstance(d, dict):
                        loc = '.'.join(str(x) for x in d.get('loc', []) if x != 'body')
                        parts.append(f"{loc}: {d.get('msg', '')}".strip(': '))
                    else:
                        parts.append(str(d))
                return '; '.join(p for p in parts if p) or f'HTTP {http_status}'
            for key in ('message', 'error', 'detail', 'response-description'):
                if data.get(key):
                    return str(data[key])
        return f'HTTP {http_status}'

    def _post(self, path: str, payload: dict, read_timeout: int = 20):
        try:
            resp = _CELCOM_SESSION.post(
                f'{self.BASE_URL}/{path}/',
                json=payload,
                headers={'Content-Type': 'application/json'},
                timeout=(5, read_timeout),
            )
        except requests.Timeout:
            raise RuntimeError('Celcom request timed out')
        except requests.ConnectionError:
            raise RuntimeError('Could not connect to Celcom')
        try:
            data = resp.json()
        except ValueError:
            raise RuntimeError(
                f'Celcom returned non-JSON (HTTP {resp.status_code}): {(resp.text or "")[:200]!r}'
            )
        return resp, data

    # ── public API ─────────────────────────────────────────────
    def send(self, to: str, message: str) -> Tuple[bool, str, Decimal]:
        payload = {
            **self._creds(),
            'message': message,
            'shortcode': self.sender_id,
            'mobile': self._msisdn(to),
            'pass_type': 'plain',
        }
        resp, data = self._post('sendsms', payload)

        responses = data.get('responses') if isinstance(data, dict) else None
        if isinstance(responses, list) and responses:
            r = responses[0]
            code = str(r.get('respose-code', r.get('response-code', '')))
            if code == '200':
                return True, str(r.get('messageid', '')), Decimal('0.00')

        raise RuntimeError(f"Celcom: {self._extract_error(data, resp.status_code)}")

    def get_balance(self) -> Dict[str, Any]:
        resp, data = self._post('getbalance', self._creds(), read_timeout=15)

        if resp.status_code >= 400:
            raise RuntimeError(f"Celcom: {self._extract_error(data, resp.status_code)}")

        def _num(v):
            if v is None:
                return None
            if isinstance(v, (int, float)):
                return float(v)
            m = re.search(r'-?\d+(?:,\d{3})*(?:\.\d+)?', str(v))
            return float(m.group(0).replace(',', '')) if m else None

        src = data
        if isinstance(data, dict) and isinstance(data.get('responses'), list) and data['responses']:
            src = data['responses'][0]

        balance = None
        if isinstance(src, dict):
            for key in ('credit', 'balance', 'sms_balance', 'credits', 'remaining_balance'):
                balance = _num(src.get(key))
                if balance is not None:
                    break
        if balance is None:
            raise RuntimeError(f"Celcom balance: unrecognised response {data!r}")

        return {'balance': balance, 'currency': 'KES'}


class BlessedTextsBackend:
    """
    BlessedTexts SMS Backend
    Docs: https://sms.blessedtexts.com/api/sms/v1
    Auth: api_key param + sender_id param
    Success: status_code == "1000"
    """
    BASE_URL = 'https://sms.blessedtexts.com/api/sms/v1'

    def __init__(self, api_key: str, sender_id: str = '', **kw):
        self.api_key = (api_key or '').strip()
        self.sender_id = (sender_id or '').strip()

    def send(self, to: str, message: str) -> Tuple[bool, str, Decimal]:
        if not self.sender_id:
            raise RuntimeError("BlessedTexts Sender ID is not set. Add it in SMS > Gateway.")

        # BlessedTexts accepts 254XXXXXXXXX format (no leading +)
        phone = to.lstrip('+')

        resp = requests.post(
            f'{self.BASE_URL}/sendsms',
            json={
                'api_key': self.api_key,
                'sender_id': self.sender_id,
                'message': message,
                'phone': phone,
            },
            headers={'Content-Type': 'application/json', 'Accept': 'application/json'},
            timeout=20,
        )

        # Read the body BEFORE judging the HTTP status: 4xx responses carry the real reason.
        try:
            data = resp.json()
        except ValueError:
            raise RuntimeError(
                f"BlessedTexts returned non-JSON (HTTP {resp.status_code}): {(resp.text or '')[:200]!r}"
            )

        result = data[0] if isinstance(data, list) and data else data
        if not isinstance(result, dict):
            raise RuntimeError(f"BlessedTexts unexpected response (HTTP {resp.status_code}): {str(data)[:200]}")

        if str(result.get('status_code')) == '1000':
            return True, str(result.get('message_id', '')), Decimal(str(result.get('message_cost', '0')))

        ERROR_CODES = {
            '1001': 'Missing API Key',
            '1002': 'Invalid API Key',
            '1003': 'Missing Sender ID',
            '1004': 'Invalid Sender ID (not assigned to this BlessedTexts account)',
            '1005': 'Missing Message',
            '1006': 'Missing Phone number',
            '1007': 'Invalid Phone number format',
            '1008': 'Invalid Phone number',
            '1009': 'Insufficient SMS credits',
        }
        code = str(result.get('status_code', ''))
        if code in ERROR_CODES:
            raise RuntimeError(f"BlessedTexts: {ERROR_CODES[code]}")

        # Validation-style errors (HTTP 422): {"message": "...", "errors": {"field": ["..."]}}
        errors = result.get('errors')
        if isinstance(errors, dict) and errors:
            detail = '; '.join(
                f"{k}: {', '.join(v) if isinstance(v, list) else v}" for k, v in errors.items()
            )
            raise RuntimeError(f"BlessedTexts: {detail}")

        raise RuntimeError(
            f"BlessedTexts: {result.get('status_desc') or result.get('message') or f'HTTP {resp.status_code}'}"
        )

    def get_balance(self) -> Dict[str, Any]:
        resp = requests.post(
            f'{self.BASE_URL}/credit-balance',
            json={'api_key': self.api_key},
            headers={'Content-Type': 'application/json', 'Accept': 'application/json'},
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()

        if str(data.get('status_code')) == '1000':
            return {
                'balance': float(data.get('balance', 0)),
                'currency': 'KES',
            }
        raise RuntimeError(f"Balance check failed: {data}")


class TexinBackend:
    """
    Texin SMS API backend
    Docs: https://texin.co.ke/api/
    Auth: api_key in JSON body
    
    FIXED: Robust response parsing with status code and content-type checking.
    The original code called resp.json() blindly, which would blow up if the
    endpoint returned an empty body, HTML error page, or non-JSON content.
    """
    BASE_URL = 'https://texin.co.ke/api'

    def __init__(self, api_key: str, sender_id: str = '', **kw):
        self.api_key = api_key
        self.sender_id = sender_id or 'Texin'

    def _parse_json_response(self, resp: requests.Response) -> dict:
        """
        Safely parse JSON response with proper error handling.
        
        Returns:
            Parsed JSON data as dict
            
        Raises:
            RuntimeError: If response is not JSON or status code indicates failure
        """
        # Check HTTP status first
        if resp.status_code >= 400:
            snippet = (resp.text or '')[:200]
            raise RuntimeError(
                f"Texin API returned HTTP {resp.status_code}: {snippet!r}"
            )

        # Check Content-Type header
        content_type = resp.headers.get('Content-Type', '')
        if 'application/json' not in content_type:
            snippet = (resp.text or '')[:200]
            raise RuntimeError(
                f"Texin returned non-JSON response (Content-Type: {content_type}): {snippet!r}"
            )

        # Check for empty body
        if not resp.text or not resp.text.strip():
            raise RuntimeError(
                f"Texin returned empty response body (HTTP {resp.status_code})"
            )

        # Parse JSON with proper error handling
        try:
            return resp.json()
        except ValueError as e:
            snippet = (resp.text or '')[:200]
            raise RuntimeError(
                f"Texin returned malformed JSON (HTTP {resp.status_code}): {snippet!r}"
            ) from e

    def send(self, to: str, message: str) -> Tuple[bool, str, Decimal]:
        phone = to.lstrip('+')
        
        try:
            resp = requests.post(
                f'{self.BASE_URL}/send_sms',
                json={
                    'api_key': self.api_key,
                    'recipient': phone,
                    'message': message,
                    'sender_id': self.sender_id,
                },
                timeout=20,
            )
            data = self._parse_json_response(resp)
        except requests.Timeout:
            raise RuntimeError("Texin API request timed out after 20 seconds")
        except requests.ConnectionError:
            raise RuntimeError("Could not connect to Texin API")
        except Exception as e:
            raise RuntimeError(f"Texin API communication error: {str(e)}")

        if data.get('success'):
            return True, str(data.get('message_id', '')), Decimal(str(data.get('cost', '0')))

        # Extract error message from response
        error_msg = data.get('message', f'HTTP {resp.status_code}')
        raise RuntimeError(f"Texin send failed: {error_msg}")

    def get_balance(self) -> Dict[str, Any]:
        try:
            resp = requests.post(
                f'{self.BASE_URL}/get_balance',
                json={'api_key': self.api_key},
                timeout=15,
            )
            data = self._parse_json_response(resp)
        except requests.Timeout:
            raise RuntimeError("Texin API request timed out while checking balance")
        except requests.ConnectionError:
            raise RuntimeError("Could not connect to Texin API for balance check")
        except Exception as e:
            raise RuntimeError(f"Texin balance check communication error: {str(e)}")

        if data.get('success'):
            return {
                'balance': float(data.get('sms_balance', 0)),
                'currency': 'KES',
                'unit_cost': Decimal(str(data.get('sms_cost_per_unit', '0.29'))),
            }
        
        error_msg = data.get('message', 'Unknown error')
        raise RuntimeError(f"Texin balance check failed: {error_msg}")


class TalksasaBackend:
    """
    Talksasa SMS API backend
    Docs: https://bulksms.talksasa.com/api/v3/sms/send
    Auth: Authorization: Bearer {api_token}
    Success: status == "success"
    """
    BASE_URL = 'https://bulksms.talksasa.com/api/v3'

    def __init__(self, api_key: str, sender_id: str = '', **kw):
        self.api_key = api_key
        self.sender_id = sender_id or 'NETILY'

    def _headers(self):
        return {
            'Authorization': f'Bearer {self.api_key}',
            'Content-Type': 'application/json',
            'Accept': 'application/json',
        }

    def send(self, to: str, message: str) -> Tuple[bool, str, Decimal]:
        phone = to.lstrip('+')
        resp = requests.post(
            f'{self.BASE_URL}/sms/send',
            json={
                'recipient': phone,
                'sender_id': self.sender_id,
                'type': 'plain',
                'message': message,
            },
            headers=self._headers(),
            timeout=20,
        )
        resp.raise_for_status()
        data = resp.json()

        if data.get('status') == 'success':
            payload = data.get('data')
            msg_id = ''
            cost = Decimal('0.00')
            if isinstance(payload, dict):
                msg_id = str(payload.get('uid') or payload.get('message_id') or '')
                cost = Decimal(str(payload.get('cost', '0') or '0'))
            return True, msg_id, cost

        raise RuntimeError(data.get('message', 'Talksasa send failed'))

    def get_balance(self) -> Dict[str, Any]:
        """
        Get Talksasa account balance.
        
        FIXED: Talksasa's balance endpoint returns {'remaining_balance': 'Ksh66'} 
        where the value includes a currency prefix. This method now:
        1. Logs the raw response for debugging
        2. Searches through multiple possible key names including 'remaining_balance'
        3. Strips currency prefixes and non-numeric characters to extract the numeric value
        """
        resp = requests.get(
            f'{self.BASE_URL}/balance',
            headers=self._headers(),
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()

        if data.get('status') != 'success':
            raise RuntimeError(data.get('message', 'Talksasa balance check failed'))

        payload = data.get('data')

        # DEBUG: log the raw payload so we can see Talksasa's actual key names
        logger.info(f"[Talksasa] raw balance payload: {payload!r}")

        def _to_number(val):
            """
            Strip currency prefixes, commas, etc. and convert to float.
            Examples: 'Ksh66' -> 66.0, '1,234.56' -> 1234.56, '66' -> 66.0
            """
            if val is None:
                return None
            if isinstance(val, (int, float)):
                return float(val)
            
            # Convert to string and clean
            s = str(val).strip()
            if not s:
                return None
            
            # Keep only digits, dots, and minus signs
            cleaned = ''.join(c for c in s if c.isdigit() or c in '.-')
            
            if not cleaned or cleaned in ('-', '.'):
                return None
            
            try:
                return float(cleaned)
            except ValueError:
                return None

        units = None

        if isinstance(payload, dict):
            # Try every plausible key name - 'remaining_balance' is the confirmed Talksasa key
            for key in (
                'remaining_balance',  # Confirmed Talksasa key
                'sms_units', 'balance', 'units', 'sms_balance',
                'credit', 'credits', 'unit', 'sms_unit',
                'available_units', 'remaining_units', 'wallet_balance',
            ):
                if payload.get(key) is not None:
                    units = _to_number(payload.get(key))
                    if units is not None:
                        logger.info(f"[Talksasa] Found balance in key '{key}': {units}")
                        break
            
            # If still None, try to find any numeric value in the dict
            if units is None:
                for v in payload.values():
                    units = _to_number(v)
                    if units is not None:
                        logger.info(f"[Talksasa] Found balance from fallback value: {units}")
                        break
        else:
            units = _to_number(payload)

        if units is None:
            raise RuntimeError(
                f"Talksasa balance check: could not find a numeric balance in response: {payload!r}"
            )

        return {
            'balance': units,
            'currency': 'SMS_UNITS',
            'unit_cost': Decimal('1.00'),
        }


class HubtelBackend:
    def __init__(self, api_key: str, api_secret: str, sender_id: str = '', **kw):
        self.client_id = api_key
        self.client_secret = api_secret
        self.sender_id = sender_id or 'NETILY'

    def send(self, to: str, message: str) -> Tuple[bool, str, Decimal]:
        resp = requests.post("https://smsc.hubtel.com/v1/messages/send", params={
            "clientid": self.client_id, "clientsecret": self.client_secret,
            "from": self.sender_id, "to": to.lstrip('+'), "content": message,
        }, timeout=15)
        data = resp.json()
        ok = data.get('status') == 0
        return ok, data.get('messageId', ''), Decimal(str(data.get('rate', '0')))

    def get_balance(self) -> Dict[str, Any]:
        return {'balance': 0, 'currency': 'GHS', 'note': 'Check Hubtel dashboard'}


class BytewaveBackend:
    """
    Bytewave API v3 backend
    Auth: Authorization: Bearer {token}
    """
    def __init__(self, api_key: str, sender_id: str = '', extra_config: dict = None, **kw):
        self.api_token = api_key
        self.sender_id = sender_id
        cfg = extra_config or {}
        self.base_url = cfg.get('base_url', 'https://portal.bytewavenetworks.com/api/v3').rstrip('/')

    def _headers(self):
        return {
            "Authorization": f"Bearer {self.api_token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def send(self, to: str, message: str) -> Tuple[bool, str, Decimal]:
        payload = {
            "recipient": to.lstrip('+'),   # Bytewave examples are digits only
            "sender_id": self.sender_id,
            "type": "plain",
            "message": message,
        }
        resp = requests.post(f"{self.base_url}/sms/send", json=payload, headers=self._headers(), timeout=20)
        data = resp.json()

        if resp.status_code >= 400 or data.get("status") != "success":
            err = data.get("message", f"HTTP {resp.status_code}")
            raise RuntimeError(err)

        # API docs are generic; infer fields safely
        report = data.get("data", {}) if isinstance(data.get("data"), dict) else {}
        provider_uid = report.get("uid") or report.get("message_id") or ""
        # cost may be unavailable from send endpoint; fallback 0, later reconcile from /sms/{uid}
        cost = Decimal(str(report.get("cost", "0")))
        return True, provider_uid, cost

    def get_balance(self) -> Dict[str, Any]:
        resp = requests.get(f"{self.base_url}/balance", headers=self._headers(), timeout=15)
        data = resp.json()

        if resp.status_code >= 400 or data.get("status") != "success":
            err = data.get("message", f"HTTP {resp.status_code}")
            raise RuntimeError(err)

        bal_data = data.get("data", {})
        units = self._extract_balance_units(bal_data) or Decimal("0")

        return {
            "balance": float(units),    # here balance means SMS units
            "currency": "SMS_UNITS",
            "unit_cost": Decimal("1.00"),  # not money; 1 unit == 1 sms unit
        }

    def _extract_balance_units(self, payload):
        keys = (
            "sms_unit", "sms_units", "smsunit", "units", "unit",
            "remaining_balance", "available_units", "remaining_units",
            "wallet_balance", "balance", "remaining", "available",
            "credit", "credits",
        )
        if isinstance(payload, dict):
            for key in keys:
                value = payload.get(key)
                if value not in (None, ""):
                    parsed = self._parse_decimal(value)
                    if parsed is not None:
                        return parsed
            for value in payload.values():
                found = self._extract_balance_units(value)
                if found is not None:
                    return found
            return None
        if isinstance(payload, (list, tuple)):
            for value in payload:
                found = self._extract_balance_units(value)
                if found is not None:
                    return found
            return None
        try:
            if payload in (None, ""):
                return None
            return self._parse_decimal(payload)
        except Exception:
            return None

    def _parse_decimal(self, value):
        if value in (None, ""):
            return None
        try:
            return Decimal(str(value))
        except Exception:
            match = re.search(r"-?\d+(?:,\d{3})*(?:\.\d+)?|-?\d+(?:\.\d+)?", str(value))
            if not match:
                return None
            try:
                return Decimal(match.group(0).replace(",", ""))
            except Exception:
                return None


# ─── PROVIDER REGISTRY ─────────────────────────────────────────

BACKENDS = {
    'africastalking': AfricasTalkingBackend,
    'twilio': TwilioBackend,
    'vonage': VonageBackend,
    'infobip': InfobipBackend,
    'beem': BeemBackend,
    'advanta': AdvantaBackend,
    'celcom': CelcomBackend,
    'hubtel': HubtelBackend,
    'bytewave': BytewaveBackend,
    'blessedtexts': BlessedTextsBackend,
    'texin': TexinBackend,
    'talksasa': TalksasaBackend,
}

# Human-readable field labels per provider
PROVIDER_FIELDS = {
    'africastalking': {'api_key': 'API Key', 'username': 'Username', 'sender_id': 'Sender ID'},
    'twilio':         {'api_key': 'Account SID', 'api_secret': 'Auth Token', 'sender_id': 'From Number'},
    'vonage':         {'api_key': 'API Key', 'api_secret': 'API Secret', 'sender_id': 'Sender ID'},
    'infobip':        {'api_key': 'API Key', 'sender_id': 'Sender ID'},
    'beem':           {'api_key': 'API Key', 'api_secret': 'Secret Key', 'sender_id': 'Sender Name'},
    'advanta':        {'api_key': 'API Key', 'sender_id': 'Short Code'},
    # NOTE: added 'partner_id' so the Gateway form exposes the Partner ID field.
    # Without this, there is no way to enter 168 and Celcom always returns
    # "No Partner ID is set" (4091) or 422.
    'celcom':         {'api_key': 'API Key', 'partner_id': 'Partner ID', 'sender_id': 'Short Code'},
    'hubtel':         {'api_key': 'Client ID', 'api_secret': 'Client Secret', 'sender_id': 'Sender ID'},
    'bytewave':       {'api_key': 'API Token', 'sender_id': 'Sender ID'},
    'blessedtexts':   {'api_key': 'API Key', 'sender_id': 'Sender ID'},
    'texin':          {'api_key': 'API Key', 'sender_id': 'Sender ID'},
    'talksasa':       {'api_key': 'API Token', 'sender_id': 'Sender ID'},
}


# ─── DISPATCHER ─────────────────────────────────────────────────

class GatewayDispatcher:
    """
    Reads the active SMSGatewayConfig for the current tenant. 
    If using the inbuilt system, it routes via Master Bytewave and deducts credits.
    Otherwise, uses the tenant's custom API keys.
    
    CRITICAL: Pass schema_name explicitly when instantiating in Celery tasks
    to avoid cross-tenant data leaks.
    """

    def __init__(self, schema_name: str = None):
        """
        Initialize dispatcher.
        schema_name: explicitly pass the tenant schema to avoid cross-tenant leaks in Celery tasks.
        """
        from django.db import connection
        from django_tenants.utils import schema_context

        # Determine schema: explicit > current connection > fail
        _schema = schema_name or getattr(connection, 'schema_name', None)

        if not _schema or _schema == 'public':
            raise ValueError(
                "GatewayDispatcher requires a valid tenant schema. "
                "Pass schema_name explicitly in Celery tasks."
            )

        # CRITICAL: Query SMSGatewayConfig within the correct tenant schema
        with schema_context(_schema):
            from apps.messaging.models import SMSGatewayConfig
            self.config = SMSGatewayConfig.objects.filter(is_active=True).first()

        if not self.config:
            raise ValueError(
                f"No active SMS gateway configured for schema '{_schema}'. "
                "Go to Settings → SMS to set one up."
            )

        self.use_inbuilt = self.config.use_inbuilt_system
        self._schema = _schema  # store for later use in send_sms

        if self.use_inbuilt:
            # 1. USE MASTER CREDENTIALS (Inbuilt Mode)
            cls = BACKENDS.get('bytewave')
            if not cls:
                raise ValueError("Bytewave backend not found for inbuilt system")
            self.backend = cls(
                api_key=settings.BYTEWAVE_API_TOKEN,
                sender_id=settings.BYTEWAVE_SENDER_ID,
                extra_config={'base_url': settings.BYTEWAVE_BASE_URL}
            )
        else:
            # 2. USE TENANT CREDENTIALS (BYOK - Bring Your Own Key)
            cls = BACKENDS.get(self.config.provider)
            if not cls:
                raise ValueError(f"Unknown SMS provider: {self.config.provider}")
            self.backend = cls(
                api_key=self.config.api_key,
                api_secret=self.config.api_secret,
                username=self.config.username,
                sender_id=self.config.sender_id,
                extra_config=self.config.extra_config,
            )

    def send_sms(self, to: str, message: str) -> Dict[str, Any]:
        """
        Send an SMS through the configured gateway.
        
        SINGLE SOURCE OF TRUTH for credit deduction.
        - For inbuilt system: deducts credits from wallet before sending
        - For external providers: no deduction (they pay their provider directly)
        - On provider failure for inbuilt: refunds the deducted credits
        """
        from django_tenants.utils import schema_context
        from rest_framework.exceptions import ValidationError
        phone = _fmt_phone(to)

        # ─── CREDIT DEDUCTION (only for inbuilt system) ───
        if self.use_inbuilt:
            from apps.messaging.services.credit_billing_service import CreditBillingService
            from django.db import transaction as _tx

            # CRITICAL: query wallet in the correct tenant schema
            with schema_context(self._schema):
                try:
                    with _tx.atomic():
                        debited = CreditBillingService.debit_for_sms(
                            message_text=message,
                            schema_name=self._schema  # pass schema explicitly
                        )
                        # debit_for_sms raises ValidationError if insufficient
                        # but also returns 0 if use_inbuilt is False on the config
                        # We must block if 0 units debited on inbuilt mode
                        if debited <= 0:
                            return {
                                'success': False,
                                'error': 'Insufficient SMS credits. Please top up your wallet.',
                                'status': 'failed',
                            }
                except ValidationError as e:
                    return {
                        'success': False,
                        'error': str(e.detail) if hasattr(e, 'detail') else str(e),
                        'status': 'failed',
                    }
                except Exception as e:
                    return {
                        'success': False,
                        'error': str(e),
                        'status': 'failed',
                    }

        # ─── SEND VIA PROVIDER ───
        try:
            ok, msg_id, cost = self.backend.send(phone, message)
            
            # If sending failed and we're using inbuilt system, refund the credits
            if not ok and self.use_inbuilt:
                from apps.messaging.services.credit_billing_service import CreditBillingService
                with schema_context(self._schema):
                    units = CreditBillingService.sms_units_for_message(message)
                    CreditBillingService.refund_units(units, notes="Provider send failure",
                                                       schema_name=self._schema)
                    logger.warning(f"Refunded {units} units due to send failure")
            
            return {
                'success': ok, 
                'provider_id': msg_id, 
                'cost': cost, 
                'status': 'sent' if ok else 'failed'
            }
        except Exception as e:
            # On exception, refund the credits if using inbuilt system
            if self.use_inbuilt:
                from apps.messaging.services.credit_billing_service import CreditBillingService
                with schema_context(self._schema):
                    units = CreditBillingService.sms_units_for_message(message)
                    CreditBillingService.refund_units(units, notes=f"Provider exception: {e}",
                                                       schema_name=self._schema)
                    logger.warning(f"Refunded {units} units due to exception: {e}")
            
            provider_name = 'INBUILT-BYTEWAVE' if self.use_inbuilt else self.config.provider
            logger.error(f"[{provider_name}] SMS send failed: {e}")
            return {'success': False, 'error': str(e), 'status': 'failed'}

    def get_balance(self) -> Dict[str, Any]:
        from django_tenants.utils import schema_context
        
        # If using inbuilt system, return the Tenant's wallet balance, NOT your actual Bytewave bank balance!
        if self.use_inbuilt:
            from apps.messaging.models import TenantSMSWallet
            # CRITICAL: query wallet in the correct tenant schema
            with schema_context(self._schema):
                wallet = TenantSMSWallet.objects.filter(is_active=True).first()
                units = float(wallet.sms_units) if wallet else 0.0
                return {'success': True, 'provider': 'Netily Default', 'balance': units, 'currency': 'SMS Units'}
            
        # Otherwise, fetch balance from their custom provider
        try:
            data = self.backend.get_balance()
            data['success'] = True
            data['provider'] = self.config.provider
            return data
        except Exception as e:
            # Log the actual error with more detail
            logger.error(f"[{self.config.provider}] Balance check failed: {e}")
            return {'success': False, 'error': str(e), 'balance': 0, 'currency': 'Unknown'}

    def get_config_summary(self) -> Dict[str, Any]:
        return {
            'provider': self.config.provider,
            'provider_display': self.config.get_provider_display(),
            'sender_id': self.config.sender_id,
            'is_active': self.config.is_active,
            'use_inbuilt_system': self.config.use_inbuilt_system,
        }