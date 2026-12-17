import requests
import json
import base64
import hashlib
from datetime import datetime
from django.utils import timezone
from django.conf import settings
from django.core.cache import cache
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from rest_framework import status
from rest_framework.response import Response
import logging
from cryptography.fernet import Fernet
from decimal import Decimal

logger = logging.getLogger(__name__)


# ── Hardened HTTP session for all Safaricom calls ───────────────────────────
# - Short connect timeout so a Safaricom blip doesn't pin a worker for 30s
#   (measured 3.44s TLS handshake from production container; 5s is a safe cap).
# - Read timeout 20s: Safaricom can be slow on response, but not infinitely.
# - Retries: only GET. POSTs (STK push, register URL) must NEVER be retried
#   by the transport layer — the request may have reached Safaricom even if
#   the response was lost, and resending would create a duplicate charge or
#   a duplicate URL registration.
# - Circuit breaker: set a short TTL key on connect failure so subsequent
#   calls within the window fail fast without waiting for a timeout.
_TIMEOUT = (5, 20)

_http_session = requests.Session()
_http_adapter = HTTPAdapter(
    pool_connections=20,
    pool_maxsize=20,
    max_retries=Retry(
        total=2,
        connect=2,
        read=0,
        status=2,
        backoff_factor=0.5,
        status_forcelist=(502, 503, 504),
        allowed_methods=frozenset(["GET"]),
        raise_on_status=False,
    ),
)
_http_session.mount("https://", _http_adapter)


def _token_cache_key(env, consumer_key, consumer_secret):
    """
    Stable cache key for a token. Deliberately based on the credential pair,
    not the shortcode: the same consumer_key/secret yields one OAuth token
    across all shortcodes under that Daraja app. Hashing the secret means
    we don't store plaintext credentials in the cache key.
    """
    raw = f"{consumer_key}|{consumer_secret}"
    return f"mpesa_token:{env}:{hashlib.sha256(raw.encode()).hexdigest()[:16]}"


def _breaker_key(env, consumer_key, consumer_secret):
    return _token_cache_key(env, consumer_key, consumer_secret) + ":down"


class MpesaSTKPush:
    """
    M-Pesa STK Push Integration for Lipa Na M-Pesa Online
    """
    
    def __init__(self, company=None, config=None):
        self.company = company
        if config:
            self.config = config
        else:
            self.config = self._get_config()
        
    def _get_config(self):
        """Get M-Pesa configuration for the company"""
        from ..models.payment_models import MpesaConfiguration
        
        if self.company and hasattr(self.company, 'schema_name'):
            # Get the active configuration for this company/tenant
            config = MpesaConfiguration.get_active_configuration(self.company.schema_name)
            if config:
                return config
        
        # Fallback to settings if no tenant config found
        return {
            'consumer_key': getattr(settings, 'MPESA_CONSUMER_KEY', ''),
            'consumer_secret': getattr(settings, 'MPESA_CONSUMER_SECRET', ''),
            'business_shortcode': getattr(settings, 'MPESA_BUSINESS_SHORTCODE', ''),
            'passkey': getattr(settings, 'MPESA_PASSKEY', ''),
            'callback_url': getattr(settings, 'MPESA_CALLBACK_URL', ''),
            'environment': getattr(settings, 'MPESA_ENVIRONMENT', 'sandbox'),
            'is_sandbox': getattr(settings, 'MPESA_ENVIRONMENT', 'sandbox') == 'sandbox'
        }
    
    def _get_access_token(self):
        """Get OAuth access token from Safaricom API (cached, circuit-broken)."""
        try:
            # Handle both dict config and model object config
            if hasattr(self.config, 'is_sandbox'):
                env = 'sandbox' if self.config.is_sandbox else 'production'
                consumer_key = self.config.consumer_key
                consumer_secret = self.config.consumer_secret
            else:
                env = self.config.get('environment', 'sandbox')
                consumer_key = self.config.get('consumer_key')
                consumer_secret = self.config.get('consumer_secret')

            if not consumer_key or not consumer_secret:
                logger.error("M-Pesa credentials missing from configuration")
                return None

            cache_key = _token_cache_key(env, consumer_key, consumer_secret)
            cached = cache.get(cache_key)
            if cached:
                return cached

            # Circuit breaker: if we failed to reach Safaricom in the last
            # 20 seconds, skip the doomed request instead of re-paying the
            # connect timeout.
            if cache.get(_breaker_key(env, consumer_key, consumer_secret)):
                logger.warning("M-Pesa circuit open, skipping token request")
                return None

            if env == 'sandbox':
                url = 'https://sandbox.safaricom.co.ke/oauth/v1/generate?grant_type=client_credentials'
            else:
                url = 'https://api.safaricom.co.ke/oauth/v1/generate?grant_type=client_credentials'

            try:
                response = _http_session.get(
                    url, auth=(consumer_key, consumer_secret), timeout=_TIMEOUT,
                )
            except (requests.exceptions.ConnectTimeout,
                    requests.exceptions.ConnectionError) as exc:
                cache.set(
                    _breaker_key(env, consumer_key, consumer_secret),
                    1, timeout=20,
                )
                logger.error(f"M-Pesa unreachable (token): {exc}")
                return None

            if response.status_code == 200:
                data = response.json()
                token = data['access_token']
                # Cache for expires_in - 120s safety margin, minimum 60s
                ttl = max(60, int(data.get('expires_in', 3599)) - 120)
                cache.set(cache_key, token, timeout=ttl)
                return token

            logger.error(
                f"Failed to get access token ({response.status_code}): "
                f"{response.text[:200]}"
            )
            return None
        except Exception as e:
            logger.error(f"Error getting access token: {str(e)}")
            return None
    
    def test_connection(self):
        """Test the M-Pesa connection by attempting to get an access token"""
        try:
            access_token = self._get_access_token()
            if access_token:
                return {
                    'success': True,
                    'message': 'Successfully connected to M-Pesa API',
                    'access_token': access_token[:20] + '...'  # Truncate for security
                }
            else:
                return {
                    'success': False,
                    'message': 'Failed to get access token. Check your consumer key and secret.'
                }
        except Exception as e:
            logger.error(f"Connection test error: {str(e)}")
            return {
                'success': False,
                'message': f'Connection test failed: {str(e)}'
            }
    
    def _generate_password(self, timestamp):
        """Generate password for STK Push"""
        if hasattr(self.config, 'business_shortcode'):
            business_shortcode = (
                getattr(self.config, 'store_shortcode', '')
                if getattr(self.config, 'shortcode_type', 'PAYBILL') == 'TILL'
                else self.config.business_shortcode
            ) or self.config.business_shortcode
            passkey = self.config.passkey
        else:
            business_shortcode = (
                self.config.get('store_shortcode')
                if self.config.get('shortcode_type', 'PAYBILL') == 'TILL'
                else self.config.get('business_shortcode')
            ) or self.config.get('business_shortcode')
            passkey = self.config.get('passkey')
        
        data = business_shortcode + passkey + timestamp
        encoded = base64.b64encode(data.encode()).decode()
        return encoded
    
    def _encrypt_phone_number(self, phone_number):
        """
        Format phone number using the tenant's country configuration.
        This replaces the Kenya-hardcoded version with a country-aware utility.
        """
        from django.db import connection
        from apps.core.country_utils import get_tenant_country_code
        from utils.phone import normalize_phone_number

        # Get the tenant's country code from the current schema
        country_code = get_tenant_country_code(connection.schema_name)
        
        # Normalize the phone number using the country-specific configuration
        return normalize_phone_number(phone_number, country_code)
    
    def initiate_stk_push(self, phone_number, amount, account_reference, transaction_desc, payment=None):
        """
        Initiate STK Push payment request
        
        Args:
            phone_number: Customer's phone number
            amount: Amount to charge
            account_reference: Invoice number or customer reference
            transaction_desc: Description of the transaction
            payment: Optional Payment object to link transaction
        
        Returns:
            dict: Response from M-Pesa API
        """
        try:
            # Get access token
            access_token = self._get_access_token()
            if not access_token:
                return {
                    'success': False,
                    'message': 'Failed to authenticate with M-Pesa API'
                }
            
            # Get business shortcode based on config type
            if hasattr(self.config, 'business_shortcode'):
                business_shortcode = self.config.business_shortcode
                shortcode_type = getattr(self.config, 'shortcode_type', 'PAYBILL')
                store_shortcode = getattr(self.config, 'store_shortcode', '')
                
                # 🧠 Fix: Convert underscores to hyphens to match valid live DNS subdomain format
                # The C2B URL (/daraja/c2b-callback/) is for Paybill/Till transactions only.
                # STK Push requires the dedicated /mpesa/callback/ endpoint which handles the nested stkCallback structure.
                sub_domain = self.config.schema_name.replace('tenant_', '').replace('_', '-')
                callback_url = f"https://{sub_domain}.netily.co.ke/api/v1/billing/mpesa/callback/"
                
                is_sandbox = self.config.is_sandbox
            else:
                business_shortcode = self.config.get('business_shortcode')
                shortcode_type = self.config.get('shortcode_type', 'PAYBILL')
                store_shortcode = self.config.get('store_shortcode', '')
                callback_url = self.config.get('callback_url')
                is_sandbox = self.config.get('environment') == 'sandbox'

            transaction_type = (
                'CustomerBuyGoodsOnline'
                if str(shortcode_type).upper() == 'TILL'
                else 'CustomerPayBillOnline'
            )
            stk_business_shortcode = (
                store_shortcode or business_shortcode
                if str(shortcode_type).upper() == 'TILL'
                else business_shortcode
            )
            party_b = business_shortcode
            
            # Prepare request
            timestamp = datetime.now().strftime('%Y%m%d%H%M%S')
            password = self._generate_password(timestamp)
            encrypted_phone = self._encrypt_phone_number(phone_number)
            
            payload = {
                "BusinessShortCode": stk_business_shortcode,
                "Password": password,
                "Timestamp": timestamp,
                "TransactionType": transaction_type,
                "Amount": str(int(amount)),  # M-Pesa expects integer amount
                "PartyA": encrypted_phone,
                "PartyB": party_b,
                "PhoneNumber": encrypted_phone,
                "CallBackURL": callback_url,
                "AccountReference": account_reference[:12],  # Max 12 characters
                "TransactionDesc": transaction_desc[:13]  # Max 13 characters
            }
            
            # Determine API URL based on environment
            if is_sandbox:
                url = 'https://sandbox.safaricom.co.ke/mpesa/stkpush/v1/processrequest'
            else:
                url = 'https://api.safaricom.co.ke/mpesa/stkpush/v1/processrequest'
            
            headers = {
                'Authorization': f'Bearer {access_token}',
                'Content-Type': 'application/json'
            }
            
            # Log the request (without sensitive data)
            logger.info(f"STK Push request to {url} for amount {amount}")
            logger.info(f"Using callback URL: {callback_url}")
            
            # Send request — use hardened session, do NOT retry POST.
            # A connect failure means Safaricom never received it; a read
            # failure means we don't know if they received it. Either way
            # resending risks a duplicate charge. Surface as retriable: True
            # so the caller can try the *whole flow* again.
            try:
                response = _http_session.post(
                    url, json=payload, headers=headers, timeout=_TIMEOUT,
                )
            except (requests.exceptions.ConnectTimeout,
                    requests.exceptions.ConnectionError) as exc:
                if hasattr(self.config, 'is_sandbox'):
                    env_label = 'sandbox' if self.config.is_sandbox else 'production'
                    ck = getattr(self.config, 'consumer_key', '')
                    cs = getattr(self.config, 'consumer_secret', '')
                else:
                    env_label = self.config.get('environment', 'sandbox')
                    ck = self.config.get('consumer_key', '')
                    cs = self.config.get('consumer_secret', '')
                if ck and cs:
                    cache.set(_breaker_key(env_label, ck, cs), 1, timeout=20)
                logger.error(f"STK Push transport failure: {exc}")
                return {
                    'success': False,
                    'retriable': True,
                    'message': 'Payment gateway is temporarily unreachable. Please retry in a few seconds.',
                }

            response_data = response.json()
            
            # 🧠 Safe Move: Only create the record if Safaricom accepts the payload and issues valid IDs
            if response.status_code == 200 and response_data.get('ResponseCode') == '0':
                if payment:
                    from ..models.payment_models import MpesaTransaction
                    
                    mpesa_txn = MpesaTransaction.objects.create(
                        payment=payment,
                        configuration=self.config if hasattr(self.config, 'id') else None,
                        schema_name=payment.schema_name,
                        merchant_request_id=response_data.get('MerchantRequestID'),
                        checkout_request_id=response_data.get('CheckoutRequestID'),
                        amount=amount,
                        phone_number=encrypted_phone,
                        account_reference=account_reference,
                        transaction_desc=transaction_desc,
                        request_payload=payload,
                        response_payload=response_data
                    )
                    
                    # Link back to payment
                    payment.mpesa_transaction = mpesa_txn
                    payment.save(update_fields=['mpesa_transaction'])

                return {
                    'success': True,
                    'message': 'STK Push initiated successfully',
                    'data': {
                        'checkout_request_id': response_data['CheckoutRequestID'],
                        'merchant_request_id': response_data['MerchantRequestID'],
                        'customer_message': response_data.get('CustomerMessage', 'Please check your phone and enter PIN')
                    }
                }
            else:
                # Handle failure gracefully without dropping database rows.
                # NOTE: this is NOT retriable — Safaricom understood and refused.
                error_message = response_data.get('ResponseDescription', response_data.get('errorMessage', 'Unknown error'))
                logger.error(f"STK Push initiation rejected by Safaricom: {error_message}")
                return {
                    'success': False,
                    'retriable': False,
                    'message': f"M-Pesa Error: {error_message}",
                    'error_code': response_data.get('ResponseCode', response.status_code)
                }
                
        except Exception as e:
            logger.error(f"Error in STK Push: {str(e)}")
            return {
                'success': False,
                'retriable': False,
                'message': f'Internal server error: {str(e)}'
            }
    
    def query_stk_status(self, checkout_request_id):
        """
        Query status of an STK Push transaction
        
        Args:
            checkout_request_id: The checkout request ID from STK Push
        
        Returns:
            dict: Transaction status
        """
        try:
            access_token = self._get_access_token()
            if not access_token:
                return {
                    'success': False,
                    'message': 'Failed to authenticate with M-Pesa API'
                }
            
            timestamp = datetime.now().strftime('%Y%m%d%H%M%S')
            password = self._generate_password(timestamp)
            
            if hasattr(self.config, 'business_shortcode'):
                business_shortcode = self.config.business_shortcode
                is_sandbox = self.config.is_sandbox
            else:
                business_shortcode = self.config.get('business_shortcode')
                is_sandbox = self.config.get('environment') == 'sandbox'
            
            payload = {
                "BusinessShortCode": business_shortcode,
                "Password": password,
                "Timestamp": timestamp,
                "CheckoutRequestID": checkout_request_id
            }
            
            if is_sandbox:
                url = 'https://sandbox.safaricom.co.ke/mpesa/stkpushquery/v1/query'
            else:
                url = 'https://api.safaricom.co.ke/mpesa/stkpushquery/v1/query'
            
            headers = {
                'Authorization': f'Bearer {access_token}',
                'Content-Type': 'application/json'
            }
            
            try:
                response = _http_session.post(
                    url, json=payload, headers=headers, timeout=_TIMEOUT,
                )
            except (requests.exceptions.ConnectTimeout,
                    requests.exceptions.ConnectionError) as exc:
                logger.error(f"STK status query transport failure: {exc}")
                return {
                    'success': False,
                    'retriable': True,
                    'message': 'Payment gateway is temporarily unreachable. Please retry in a few seconds.',
                }

            response_data = response.json()
            
            if response.status_code == 200:
                return {
                    'success': True,
                    'data': response_data
                }
            else:
                return {
                    'success': False,
                    'message': 'Failed to query transaction status',
                    'error': response.text
                }
                
        except Exception as e:
            logger.error(f"Error querying STK status: {str(e)}")
            return {
                'success': False,
                'message': f'Internal server error: {str(e)}'
            }
    
    # ============================================================
    # NEW: C2B URL Registration for Paybill/Till
    # ============================================================
    
    def register_c2b_urls(self, confirmation_url=None, validation_url=None):
        """
        Registers Validation and Confirmation URLs with Safaricom.
        This tells Safaricom where to send Paybill/Till payment notifications.
        
        Args:
            confirmation_url: URL for confirmation callbacks (optional)
            validation_url: URL for validation callbacks (optional)
        
        Returns:
            dict: Response from Safaricom API
        """
        try:
            # Get access token
            access_token = self._get_access_token()
            if not access_token:
                return {
                    'success': False,
                    'message': 'Failed to authenticate with M-Pesa API',
                    'ResponseDescription': 'Authentication failed'
                }
            
            # Get business shortcode
            if hasattr(self.config, 'business_shortcode'):
                business_shortcode = self.config.business_shortcode
                is_sandbox = self.config.is_sandbox
                # Use provided URLs or generate from config
                if not confirmation_url:
                    confirmation_url = self.config.get_callback_url()
                if not validation_url:
                    # 🧠 FIX: Use dedicated validation URL method with fallback for backward compatibility
                    validation_url = self.config.get_validation_url() if hasattr(self.config, 'get_validation_url') else self.config.get_callback_url()
            else:
                business_shortcode = self.config.get('business_shortcode')
                is_sandbox = self.config.get('environment') == 'sandbox'
                if not confirmation_url:
                    confirmation_url = self.config.get('callback_url')
                if not validation_url:
                    # For dict config, we need to construct validation URL from callback URL
                    # This assumes the dict has a callback_url field
                    base_url = self.config.get('callback_url')
                    if base_url:
                        # Try to create validation URL by replacing /c2b-callback/ with /c2b-validation/
                        validation_url = base_url.replace('/c2b-callback/', '/c2b-validation/')
                    else:
                        validation_url = self.config.get('callback_url')
            
            # Ensure URLs end with trailing slash
            if not confirmation_url.endswith('/'):
                confirmation_url += '/'
            if not validation_url.endswith('/'):
                validation_url += '/'
            
            # Use v2 API for better compatibility with Safaricom's latest API
            if is_sandbox:
                api_url = "https://sandbox.safaricom.co.ke/mpesa/c2b/v2/registerurl"
            else:
                api_url = "https://api.safaricom.co.ke/mpesa/c2b/v2/registerurl"
            
            headers = {"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"}
            
            # V2 payload format
            payload = {
                "ShortCode": business_shortcode,
                "ResponseType": "Completed",  # Safaricom will send data even if our server is down
                "ConfirmationURL": confirmation_url,
                "ValidationURL": validation_url
            }
            
            logger.info(f"Registering C2B URLs for shortcode {business_shortcode}")
            logger.info(f"Using API: {api_url} (v2 endpoint)")
            logger.info(f"Confirmation URL: {confirmation_url}")
            logger.info(f"Validation URL: {validation_url}")
            
            try:
                response = _http_session.post(
                    api_url, json=payload, headers=headers, timeout=_TIMEOUT,
                )
            except (requests.exceptions.ConnectTimeout,
                    requests.exceptions.ConnectionError) as exc:
                logger.error(f"C2B URL registration transport failure: {exc}")
                return {
                    'success': False,
                    'message': 'Could not reach Safaricom to register URLs. Please retry in a few seconds.',
                }

            response_data = response.json()
            
            # Log the response
            logger.info(f"C2B URL registration response: {response_data}")
            
            # Update the configuration with registration status
            if hasattr(self.config, 'id') and response.status_code == 200:
                # Check for successful registration OR "already registered" error code
                if response_data.get('ResponseCode') == '0' or response_data.get('errorCode') == '500.003.1001':
                    self.config.last_validated_at = timezone.now()
                    self.config.validation_status = 'VALID'
                    self.config.save(update_fields=['last_validated_at', 'validation_status'])
            
            # Return formatted response
            # PRO-TIP: Treat error code 500.003.1001 (URLs already registered) as success
            if response.status_code == 200 and (response_data.get('ResponseCode') == '0' or response_data.get('errorCode') == '500.003.1001'):
                return {
                    'success': True,
                    'message': 'URLs registered successfully or already active with Safaricom',
                    'data': response_data
                }
            else:
                error_message = response_data.get('errorMessage', response_data.get('ResponseDescription', 'Unknown error'))
                return {
                    'success': False,
                    'message': f'Failed to register URLs: {error_message}',
                    'data': response_data
                }
                
        except requests.exceptions.Timeout:
            logger.error("Timeout registering C2B URLs")
            return {
                'success': False,
                'message': 'Request timed out. Please try again.'
            }
        except requests.exceptions.ConnectionError:
            logger.error("Connection error registering C2B URLs")
            return {
                'success': False,
                'message': 'Failed to connect to Safaricom API. Check your internet connection.'
            }
        except Exception as e:
            logger.error(f"Error registering C2B URLs: {str(e)}")
            return {
                'success': False,
                'message': f'Internal server error: {str(e)}'
            }
    
    def deregister_c2b_urls(self):
        """
        Deregister C2B URLs with Safaricom
        
        Returns:
            dict: Response from Safaricom API
        """
        try:
            access_token = self._get_access_token()
            if not access_token:
                return {
                    'success': False,
                    'message': 'Failed to authenticate with M-Pesa API'
                }
            
            if hasattr(self.config, 'business_shortcode'):
                business_shortcode = self.config.business_shortcode
                is_sandbox = self.config.is_sandbox
            else:
                business_shortcode = self.config.get('business_shortcode')
                is_sandbox = self.config.get('environment') == 'sandbox'
            
            # Use v2 for deregistration as well for consistency
            if is_sandbox:
                api_url = "https://sandbox.safaricom.co.ke/mpesa/c2b/v2/registerurl"
            else:
                api_url = "https://api.safaricom.co.ke/mpesa/c2b/v2/registerurl"
            
            headers = {"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"}
            
            # For deregistration, you need to use the register endpoint with empty URLs
            # This effectively unregisters the URLs
            payload = {
                "ShortCode": business_shortcode,
                "ResponseType": "Cancelled",
                "ConfirmationURL": "",  # Empty to deregister
                "ValidationURL": ""     # Empty to deregister
            }
            
            logger.info(f"Deregistering C2B URLs for shortcode {business_shortcode}")
            
            try:
                response = _http_session.post(
                    api_url, json=payload, headers=headers, timeout=_TIMEOUT,
                )
            except (requests.exceptions.ConnectTimeout,
                    requests.exceptions.ConnectionError) as exc:
                logger.error(f"C2B URL deregistration transport failure: {exc}")
                return {
                    'success': False,
                    'message': 'Could not reach Safaricom to deregister URLs. Please retry in a few seconds.',
                }

            if response.status_code == 200:
                response_data = response.json()
                return {
                    'success': response_data.get('ResponseCode') == '0',
                    'message': 'URLs deregistered successfully' if response_data.get('ResponseCode') == '0' else 'Deregistration failed',
                    'data': response_data
                }
            else:
                # Body might not be JSON if Safaricom returned an error page
                try:
                    data = response.json() if response.text else {}
                except ValueError:
                    data = {'raw_body': response.text[:500] if response.text else ''}
                return {
                    'success': False,
                    'message': 'Deregistration failed',
                    'data': data
                }
            
        except Exception as e:
            logger.error(f"Error deregistering C2B URLs: {str(e)}")
            return {
                'success': False,
                'message': f'Error: {str(e)}'
            }


class MpesaCallback:
    """
    Handle M-Pesa callback responses
    """
    
    @staticmethod
    def handle_stk_callback(data):
        """
        Handle STK Push callback from M-Pesa
        
        Args:
            data: Callback data from M-Pesa
        
        Returns:
            dict: Processed callback data
        """
        try:
            callback_data = data.get('Body', {}).get('stkCallback', {})
            
            result = {
                'merchant_request_id': callback_data.get('MerchantRequestID'),
                'checkout_request_id': callback_data.get('CheckoutRequestID'),
                'result_code': callback_data.get('ResultCode'),
                'result_desc': callback_data.get('ResultDesc'),
                'callback_items': []
            }
            
            # Extract callback items if available
            if 'CallbackMetadata' in callback_data:
                for item in callback_data['CallbackMetadata']['Item']:
                    result['callback_items'].append({
                        'name': item.get('Name'),
                        'value': item.get('Value')
                    })
            
            # Process based on result code
            if result['result_code'] == 0:
                # Successful transaction
                transaction_data = {}
                for item in result['callback_items']:
                    if item['name'] == 'Amount':
                        transaction_data['amount'] = item['value']
                    elif item['name'] == 'MpesaReceiptNumber':
                        transaction_data['mpesa_receipt'] = item['value']
                    elif item['name'] == 'TransactionDate':
                        transaction_data['transaction_date'] = item['value']
                    elif item['name'] == 'PhoneNumber':
                        transaction_data['phone_number'] = item['value']
                
                result['transaction_data'] = transaction_data
                result['status'] = 'SUCCESS'
                
            else:
                # Failed transaction
                result['status'] = 'FAILED'
                result['error_message'] = result['result_desc']
            
            return result
            
        except Exception as e:
            logger.error(f"Error processing M-Pesa callback: {str(e)}")
            return {
                'status': 'ERROR',
                'message': f'Error processing callback: {str(e)}'
            }
    
    @staticmethod
    def handle_c2b_callback(data):
        """
        Handle C2B callback from M-Pesa
        
        Args:
            data: C2B callback data
        
        Returns:
            dict: Processed callback data
        """
        try:
            result = {
                'transaction_type': data.get('TransactionType'),
                'trans_id': data.get('TransID'),
                'trans_time': data.get('TransTime'),
                'trans_amount': data.get('TransAmount'),
                'business_shortcode': data.get('BusinessShortCode'),
                'bill_ref_number': data.get('BillRefNumber'),
                'invoice_number': data.get('InvoiceNumber'),
                'org_account_balance': data.get('OrgAccountBalance'),
                'third_party_trans_id': data.get('ThirdPartyTransID'),
                'msisdn': data.get('MSISDN'),
                'first_name': data.get('FirstName'),
                'middle_name': data.get('MiddleName'),
                'last_name': data.get('LastName'),
            }
            
            return {
                'success': True,
                'data': result
            }
            
        except Exception as e:
            logger.error(f"Error processing C2B callback: {str(e)}")
            return {
                'success': False,
                'message': f'Error processing callback: {str(e)}'
            }
    
    @staticmethod
    def handle_b2c_callback(data):
        """
        Handle B2C callback from M-Pesa
        
        Args:
            data: B2C callback data
        
        Returns:
            dict: Processed callback data
        """
        try:
            result = {
                'result_type': data.get('ResultType'),
                'result_code': data.get('ResultCode'),
                'result_desc': data.get('ResultDesc'),
                'originator_conversation_id': data.get('OriginatorConversationID'),
                'conversation_id': data.get('ConversationID'),
                'transaction_id': data.get('TransactionID'),
                'transaction_amount': data.get('TransactionAmount'),
                'transaction_receipt': data.get('TransactionReceipt'),
                'b2c_recipient_is_registered_customer': data.get('B2CRecipientIsRegisteredCustomer'),
                'b2c_charges_paid_account_available_funds': data.get('B2CChargesPaidAccountAvailableFunds'),
                'receiver_party_public_name': data.get('ReceiverPartyPublicName'),
                'transaction_completed_date_time': data.get('TransactionCompletedDateTime'),
                'b2c_utility_account_available_funds': data.get('B2CUtilityAccountAvailableFunds'),
                'b2c_working_account_available_funds': data.get('B2CWorkingAccountAvailableFunds'),
            }
            
            return {
                'success': True,
                'data': result
            }
            
        except Exception as e:
            logger.error(f"Error processing B2C callback: {str(e)}")
            return {
                'success': False,
                'message': f'Error processing callback: {str(e)}'
            }


class MpesaValidation:
    """
    Validate M-Pesa transactions and receipts
    """
    
    @staticmethod
    def validate_phone_number(phone_number, country_code=None):
        """
        Validate phone number using the country's configured format.
        Falls back to the active tenant's country if none given.
        
        Args:
            phone_number: Phone number to validate
            country_code: ISO country code (e.g., 'KE', 'GH', 'NG')
        
        Returns:
            tuple: (is_valid, formatted_number, error_message)
        """
        from utils.phone import normalize_phone_number, is_valid_phone_number
        from utils.constants import get_country_phone_config

        # Resolve country code if not provided
        if country_code is None:
            from django.db import connection
            from apps.core.country_utils import get_tenant_country_code
            country_code = get_tenant_country_code(connection.schema_name)

        # Validate the phone number against the country's format
        if not is_valid_phone_number(phone_number, country_code):
            cfg = get_country_phone_config(country_code)
            return False, None, f"Invalid phone number format. Expected e.g. {cfg['example']}"

        # Normalize the phone number to international format
        formatted = normalize_phone_number(phone_number, country_code)
        return True, formatted, None
    
    @staticmethod
    def validate_amount(amount):
        """
        Validate payment amount for M-Pesa
        
        Args:
            amount: Amount to validate
        
        Returns:
            tuple: (is_valid, error_message)
        """
        try:
            amount_decimal = Decimal(str(amount))
            
            # M-Pesa minimum and maximum limits
            if amount_decimal < 1:
                return False, "Amount must be at least KES 1"
            if amount_decimal > 150000:
                return False, "Amount cannot exceed KES 150,000"
            
            # Must be whole number (no decimals for M-Pesa)
            if amount_decimal != amount_decimal.to_integral_value():
                return False, "Amount must be a whole number (no decimals)"
            
            return True, None
            
        except (ValueError, TypeError):
            return False, "Invalid amount format"
    
    @staticmethod
    def validate_receipt_number(receipt_number):
        """
        Validate M-Pesa receipt number format
        
        Args:
            receipt_number: Receipt number to validate
        
        Returns:
            bool: True if valid
        """
        if not receipt_number:
            return False
        
        # M-Pesa receipt numbers are typically alphanumeric, 10 characters
        if len(receipt_number) != 10:
            return False
        
        # Should contain only uppercase letters and digits
        if not receipt_number.isalnum():
            return False
        
        return True
    
    @staticmethod
    def verify_transaction(transaction_data, expected_amount=None, expected_phone=None, country_code=None):
        """
        Verify M-Pesa transaction details
        
        Args:
            transaction_data: Transaction data from callback
            expected_amount: Expected amount (optional)
            expected_phone: Expected phone number (optional)
            country_code: ISO country code (optional, will auto-resolve)
        
        Returns:
            dict: Verification result
        """
        try:
            result = {
                'is_valid': False,
                'errors': [],
                'warnings': []
            }
            
            # Check required fields
            required_fields = ['mpesa_receipt', 'amount', 'phone_number']
            for field in required_fields:
                if field not in transaction_data:
                    result['errors'].append(f"Missing required field: {field}")
            
            if result['errors']:
                return result
            
            # Validate receipt number
            if not MpesaValidation.validate_receipt_number(transaction_data['mpesa_receipt']):
                result['errors'].append("Invalid M-Pesa receipt number")
            
            # Validate amount
            is_valid_amount, amount_error = MpesaValidation.validate_amount(transaction_data['amount'])
            if not is_valid_amount:
                result['errors'].append(amount_error)
            
            # Validate phone number with country awareness
            is_valid_phone, formatted_phone, phone_error = MpesaValidation.validate_phone_number(
                transaction_data['phone_number'],
                country_code=country_code
            )
            if not is_valid_phone:
                result['errors'].append(phone_error)
            else:
                transaction_data['formatted_phone'] = formatted_phone
            
            # Verify against expected values if provided
            if expected_amount:
                if Decimal(str(transaction_data['amount'])) != Decimal(str(expected_amount)):
                    result['warnings'].append(f"Amount mismatch: expected {expected_amount}, got {transaction_data['amount']}")
            
            if expected_phone:
                is_valid_expected, formatted_expected, _ = MpesaValidation.validate_phone_number(
                    expected_phone,
                    country_code=country_code
                )
                if is_valid_expected and is_valid_phone:
                    if formatted_phone != formatted_expected:
                        result['warnings'].append(f"Phone number mismatch: expected {formatted_expected}, got {formatted_phone}")
            
            # Check for duplicate transaction
            from ..models.payment_models import Payment
            duplicate_payments = Payment.objects.filter(
                mpesa_receipt=transaction_data['mpesa_receipt'],
                status='COMPLETED'
            )
            
            if duplicate_payments.exists():
                result['errors'].append(f"Duplicate transaction detected. Receipt {transaction_data['mpesa_receipt']} already used.")
            
            result['is_valid'] = len(result['errors']) == 0
            
            return result
            
        except Exception as e:
            logger.error(f"Error verifying transaction: {str(e)}")
            return {
                'is_valid': False,
                'errors': [f"Verification error: {str(e)}"],
                'warnings': []
            }
