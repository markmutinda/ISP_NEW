import requests


class AzamPayError(Exception):
    pass


def get_token(config):
    host = 'authenticator-sandbox' if config.is_sandbox else 'authenticator'
    try:
        response = requests.post(
            f'https://{host}.azampay.co.tz/AppRegistration/GenerateToken',
            json={'appName': config.app_name, 'clientId': config.client_id,
                  'clientSecret': config.get_secret('client_secret')}, timeout=15,
        )
        response.raise_for_status()
        return response.json()['data']['accessToken']
    except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
        raise AzamPayError('AzamPay credentials could not be validated.') from exc


def initiate_collection(config, *, phone_number, amount, external_id, provider):
    if provider not in {'Airtel', 'Tigo', 'Halopesa', 'Azampesa', 'Mpesa'}:
        raise AzamPayError('Select a supported Tanzanian mobile money provider.')
    from utils.phone import format_phone_local
    phone = format_phone_local(phone_number, 'TZ')
    if not phone or amount <= 0:
        raise AzamPayError('Invalid phone number or amount.')
    token = get_token(config)
    host = 'sandbox' if config.is_sandbox else 'checkout'
    headers = {'Authorization': f'Bearer {token}'}
    if config.get_secret('api_key'):
        headers['x-api-key'] = config.get_secret('api_key')
    try:
        response = requests.post(
            f'https://{host}.azampay.co.tz/azampay/mno/checkout', headers=headers,
            json={'accountNumber': phone, 'amount': str(amount), 'currency': 'TZS',
                  'externalId': str(external_id), 'provider': provider}, timeout=20,
        )
        response.raise_for_status()
        data = response.json()
    except (requests.RequestException, ValueError) as exc:
        raise AzamPayError('Checkout outcome is unknown. Check with the provider before retrying.') from exc
    if not data.get('success'):
        raise AzamPayError(str(data.get('message') or 'AzamPay rejected the request.'))
    return data
