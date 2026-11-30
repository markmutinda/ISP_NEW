"""
SmartOLT API client (per-tenant, cached, rate-limit aware).

- Auth: X-Token header, base https://<subdomain>.smartolt.com   (confirmed in spec)
- Budget: 1000 calls/hr, 15/s (confirmed). We cache aggressively + keep a local hourly guard.
- All SmartOLT paths live in PATHS / ONU_ACTION_PATHS so a wrong path is a one-line fix.
"""
import base64
import hashlib
import logging
import re
import time
from urllib.parse import quote

import requests
from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.core.cache import cache
from django.db import connection

logger = logging.getLogger(__name__)

SUBDOMAIN_RE = re.compile(r'^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$')

# ── Paths. [S] = confirmed in SmartOLT openapi.json, [K] = from API knowledge, verify once ──
PATHS = {
    'olts':            '/api/system/get_olts',                              # [S]
    'olts_uptime':     '/api/olt/get_olts_uptime_and_env_temperature',      # [S]
    'pon_ports':       '/api/system/get_olt_pon_ports_details/{olt_id}',    # [S]
    'outages':         '/api/system/get_outage_pons',                       # [S]
    'onu_types':       '/api/system/get_onu_types',                         # [S]
    'zones':           '/api/system/get_zones',                             # [S]
    'speed_profiles':  '/api/system/get_speed_profiles',                    # [S]
    'onus_details':    '/api/onu/get_all_onus_details',                     # [K]
    'unconfigured':    '/api/onu/unconfigured_onus',                        # [K]
    'onu_full_status': '/api/onu/get_onu_full_status_info/{ext}',           # [K]
    'authorize':       '/api/onu/authorize_onu',                            # [K]
    'speed_update':    '/api/onu/update_onu_speed_profiles/{ext}',          # [K]
}
ONU_ACTION_PATHS = {                                                        # [K] all POST
    'reboot':  '/api/onu/reboot/{ext}',
    'enable':  '/api/onu/enable/{ext}',
    'disable': '/api/onu/disable/{ext}',
    'delete':  '/api/onu/delete/{ext}',
    'resync':  '/api/onu/resync_config/{ext}',
}

TTL_OLTS, TTL_UPTIME, TTL_ONUS, TTL_UNCONF = 300, 120, 120, 45
TTL_PORTS, TTL_OUTAGES, TTL_REF, TTL_DETAIL = 60, 60, 600, 20
HOURLY_BUDGET = 900  # leave headroom under SmartOLT's 1000/hr


class SmartOLTError(Exception):
    def __init__(self, message, status_code=502, code='smartolt_error', retry_after=None):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code
        self.retry_after = retry_after


# ── crypto ──────────────────────────────────────────────────────
def _fernet():
    key = getattr(settings, 'SMARTOLT_ENCRYPTION_KEY', '') or ''
    if not key:
        digest = hashlib.sha256(('smartolt:' + settings.SECRET_KEY).encode()).digest()
        key = base64.urlsafe_b64encode(digest)
    return Fernet(key)


def encrypt_key(raw: str) -> str:
    return _fernet().encrypt(raw.encode()).decode()


def decrypt_key(token: str) -> str:
    try:
        return _fernet().decrypt(token.encode()).decode()
    except InvalidToken:
        raise SmartOLTError('Stored SmartOLT API key can no longer be read. Please reconnect.', 400, 'key_unreadable')


def normalize_subdomain(raw) -> str:
    s = str(raw or '').strip().lower()
    s = re.sub(r'^https?://', '', s).split('/')[0]
    if s.endswith('.smartolt.com'):
        s = s[: -len('.smartolt.com')]
    if not SUBDOMAIN_RE.match(s):
        raise SmartOLTError(
            'Enter your SmartOLT subdomain, e.g. "mycompany" for mycompany.smartolt.com',
            400, 'invalid_subdomain')
    return s


def bump_cache_version(schema=None):
    cache.set(f"so:ver:{schema or connection.schema_name}", int(time.time()), None)


# ── normalizers (tolerant: missing keys never crash) ────────────
def _s(v):
    return '' if v is None else str(v)


def norm_status(v):
    return _s(v).strip().lower().replace(' ', '_') or 'unknown'


def norm_onu(r):
    return {
        'external_id': _s(r.get('unique_external_id') or r.get('external_id') or r.get('sn')),
        'sn': _s(r.get('sn')),
        'name': _s(r.get('name')),
        'olt_id': _s(r.get('olt_id')),
        'olt_name': _s(r.get('olt_name')),
        'board': _s(r.get('board')),
        'port': _s(r.get('port')),
        'onu': _s(r.get('onu')),
        'onu_type': _s(r.get('onu_type') or r.get('onu_type_name')),
        'zone_name': _s(r.get('zone_name')),
        'odb_name': _s(r.get('odb_name')),
        'address': _s(r.get('address')),
        'status': _s(r.get('status')),
        'signal': _s(r.get('signal')),
        'signal_1310': _s(r.get('signal_1310')),
        'signal_1490': _s(r.get('signal_1490')),
        'distance': _s(r.get('distance')),
        'administrative_status': _s(r.get('administrative_status')),
        'mode': _s(r.get('mode')),
        'ip_address': _s(r.get('ip_address')),
        'authorization_date': _s(r.get('authorization_date')),
    }


def norm_unconfigured(r):
    return {
        **r,
        'sn': _s(r.get('sn')),
        'olt_id': _s(r.get('olt_id')),
        'olt_name': _s(r.get('olt_name')),
        'board': _s(r.get('board')),
        'port': _s(r.get('port')),
        'pon_type': _s(r.get('pon_type')),
        'onu_type': _s(r.get('onu_type') or r.get('onu_type_name') or r.get('dn_onu_type')),
    }


def summarize(onus):
    c = {'total': 0, 'online': 0, 'offline': 0, 'los': 0, 'power_fail': 0, 'other': 0}
    for o in onus:
        c['total'] += 1
        k = norm_status(o.get('status'))
        c[k if k in c and k != 'total' else 'other'] += 1
    return c


class SmartOLTClient:
    TIMEOUT = (5, 30)

    def __init__(self, subdomain, api_key, schema=None):
        if not SUBDOMAIN_RE.match(subdomain or ''):
            raise SmartOLTError('Invalid SmartOLT subdomain', 400, 'invalid_subdomain')
        self.base = f'https://{subdomain}.smartolt.com'
        self.schema = schema or connection.schema_name
        self._s = requests.Session()
        self._s.headers.update({'X-Token': api_key, 'Accept': 'application/json'})

    @classmethod
    def for_tenant(cls):
        from apps.network.models.smartolt_models import SmartOLTConfig
        if connection.schema_name == 'public':
            raise SmartOLTError('SmartOLT is only available inside an ISP workspace.', 400, 'no_tenant')
        cfg = SmartOLTConfig.objects.filter(is_active=True).first()
        if not cfg:
            raise SmartOLTError('SmartOLT is not connected. Add your API key first.', 400, 'not_configured')
        return cls(cfg.subdomain, decrypt_key(cfg.api_key_encrypted))

    # ── transport ───────────────────────────────────────────────
    def _spend(self):
        try:
            key = f"so:calls:{self.schema}:{int(time.time() // 3600)}"
            cache.add(key, 0, 3700)
            if cache.incr(key) > HOURLY_BUDGET:
                raise SmartOLTError('SmartOLT hourly request budget reached. Try again shortly.', 429, 'budget', 60)
        except SmartOLTError:
            raise
        except Exception:
            pass  # cache down → fail open

    def _request(self, method, path, params=None, data=None):
        self._spend()
        try:
            r = self._s.request(method, self.base + path, params=params, data=data, timeout=self.TIMEOUT)
        except requests.Timeout:
            raise SmartOLTError('SmartOLT took too long to respond.', 504, 'timeout')
        except requests.RequestException:
            raise SmartOLTError('Could not reach SmartOLT.', 502, 'unreachable')

        if r.status_code == 429:
            try:
                ra = int(r.headers.get('Retry-After') or 30)
            except ValueError:
                ra = 30
            raise SmartOLTError(f'SmartOLT rate limit reached. Retry in {ra}s.', 429, 'rate_limited', ra)

        try:
            body = r.json()
        except ValueError:
            raise SmartOLTError(f'Unexpected response from SmartOLT (HTTP {r.status_code}).', 502, 'bad_response')
        if isinstance(body, list):
            body = {'status': True, 'response': body}
        if not isinstance(body, dict):
            raise SmartOLTError('Unexpected response from SmartOLT.', 502, 'bad_response')

        if r.status_code >= 400 or body.get('status') is False:
            msg = _s(body.get('error') or body.get('response')) or f'SmartOLT error (HTTP {r.status_code})'
            # NEVER bubble 401/403 to our frontend (it triggers token refresh / RBAC events)
            if r.status_code in (401, 403):
                code = 'invalid_api_key' if 'api key' in msg.lower() else 'forbidden'
                raise SmartOLTError(msg, 400, code)
            if r.status_code == 404:
                raise SmartOLTError(msg, 404, 'not_found')
            if r.status_code in (400, 409, 422) or body.get('status') is False and r.status_code < 500:
                raise SmartOLTError(msg, 400, _s(body.get('error_code')) or 'rejected')
            raise SmartOLTError(msg, 502, 'upstream_error')
        return body

    def _get(self, path, **params):
        return self._request('GET', path, params=params or None)

    def _post(self, path, data=None):
        return self._request('POST', path, data=data or {})

    # ── cache ───────────────────────────────────────────────────
    def _key(self, name):
        ver = cache.get(f"so:ver:{self.schema}") or 0
        return f"so:{self.schema}:{ver}:{name}"

    def cached(self, name, ttl, fn):
        key = self._key(name)
        hit = cache.get(key)
        if hit is not None:
            return hit
        val = fn()
        cache.set(key, val, ttl)
        return val

    def drop(self, *names):
        cache.delete_many([self._key(n) for n in names])

    def _mutate_cached_onus(self, fn):
        key = self._key('onus')
        rows = cache.get(key)
        if rows is not None:
            cache.set(key, fn(rows), TTL_ONUS)

    # ── reads ───────────────────────────────────────────────────
    def get_olts(self):
        return self._get(PATHS['olts']).get('response') or []

    def get_olts_cached(self):
        return self.cached('olts', TTL_OLTS, self.get_olts)

    def get_uptime_cached(self):
        return self.cached('uptime', TTL_UPTIME,
                           lambda: self._get(PATHS['olts_uptime']).get('response') or [])

    def get_pon_ports(self, olt_id):
        return self.cached(f'ports:{olt_id}', TTL_PORTS, lambda: self._get(
            PATHS['pon_ports'].format(olt_id=quote(str(olt_id), safe=''))).get('response') or [])

    def get_outages(self, olt_id=None):
        path = PATHS['outages'] + (f'/{quote(str(olt_id), safe="")}' if olt_id else '')
        return self.cached(f'outages:{olt_id or "all"}', TTL_OUTAGES,
                           lambda: self._get(path).get('response') or {})

    def get_reference(self):
        def load():
            return {
                'onu_types': self._get(PATHS['onu_types']).get('response') or [],
                'zones': self._get(PATHS['zones']).get('response') or [],
                'speed_profiles': self._get(PATHS['speed_profiles']).get('response') or [],
            }
        return self.cached('reference', TTL_REF, load)

    def get_unconfigured(self):
        return self.cached('unconf', TTL_UNCONF, lambda: [
            norm_unconfigured(r) for r in (self._get(PATHS['unconfigured']).get('response') or [])])

    def get_onus(self, force=False):
        """Returns (rows, stale). Single-flight lock + stale fallback protects the API budget."""
        key, skey, lock = self._key('onus'), self._key('onus:stale'), self._key('onus:lock')
        if not force:
            hit = cache.get(key)
            if hit is not None:
                return hit, False
        got_lock = cache.add(lock, 1, 30)
        if not got_lock:
            for _ in range(16):  # another worker is fetching; wait up to ~8s for its result
                time.sleep(0.5)
                hit = cache.get(key)
                if hit is not None:
                    return hit, False
        try:
            body = self._get(PATHS['onus_details'])
            raw = body.get('onus')
            if raw is None:
                raw = body.get('response') or []
            rows = [norm_onu(r) for r in raw if isinstance(r, dict)]
            cache.set(key, rows, TTL_ONUS)
            cache.set(skey, rows, 3600)
            return rows, False
        except SmartOLTError:
            stale = cache.get(skey)
            if stale is not None:
                return stale, True
            raise
        finally:
            if got_lock:
                cache.delete(lock)

    def get_onu_live(self, ext):
        return self.cached(f'onu:{ext}', TTL_DETAIL, lambda: {
            k: v for k, v in self._get(PATHS['onu_full_status'].format(ext=quote(ext, safe=''))).items()
            if k not in ('status',)})

    # ── writes ──────────────────────────────────────────────────
    def onu_action(self, ext, action):
        path = ONU_ACTION_PATHS[action].format(ext=quote(ext, safe=''))
        body = self._post(path)
        if action == 'enable':
            self._mutate_cached_onus(lambda rows: [
                {**r, 'administrative_status': 'Enabled'} if r['external_id'] == ext else r for r in rows])
        elif action == 'disable':
            self._mutate_cached_onus(lambda rows: [
                {**r, 'administrative_status': 'Disabled'} if r['external_id'] == ext else r for r in rows])
        elif action == 'delete':
            self._mutate_cached_onus(lambda rows: [r for r in rows if r['external_id'] != ext])
        self.drop(f'onu:{ext}')
        return body

    def update_speed_profiles(self, ext, upload, download):
        data = {}
        if upload:
            data['upload_speed_profile'] = upload
        if download:
            data['download_speed_profile'] = download
        body = self._post(PATHS['speed_update'].format(ext=quote(ext, safe='')), data)
        self.drop(f'onu:{ext}')
        return body

    def authorize(self, data):
        body = self._post(PATHS['authorize'], data)
        self.drop('onus', 'onus:stale', 'unconf')
        return body