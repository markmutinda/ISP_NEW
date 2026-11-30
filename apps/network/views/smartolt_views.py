import logging

from django.core.cache import cache
from django.db import connection
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import HasRoleAccessPolicy, IsAdmin, IsAdminOrStaff
from apps.network.models.smartolt_models import SmartOLTConfig
from apps.network.services.smartolt_client import (
    SmartOLTClient, SmartOLTError, bump_cache_version, decrypt_key, encrypt_key,
    norm_status, normalize_subdomain, summarize,
)

logger = logging.getLogger(__name__)

SEARCH_KEYS = ('sn', 'name', 'external_id', 'olt_name', 'zone_name', 'address', 'ip_address', 'onu_type')
AUTHORIZE_FIELDS = (
    'olt_id', 'pon_type', 'board', 'port', 'sn', 'onu_type', 'onu_mode', 'vlan', 'svlan',
    'zone', 'odb', 'name', 'address', 'onu_external_id',
    'upload_speed_profile', 'download_speed_profile',
)
AUTHORIZE_REQUIRED = ('olt_id', 'pon_type', 'board', 'port', 'sn', 'onu_type', 'onu_mode')


def _refresh_allowed(request):
    """?refresh=1 allowed at most once per 30s per tenant (protects SmartOLT budget)."""
    return request.query_params.get('refresh') == '1' and cache.add(
        f"so:cooldown:{connection.schema_name}", 1, 30)


class SmartOLTBaseView(APIView):
    permission_classes = [IsAuthenticated, IsAdminOrStaff, HasRoleAccessPolicy]
    required_rbac_path = '/admin/olt'

    def handle_exception(self, exc):
        if isinstance(exc, SmartOLTError):
            payload = {'detail': exc.message, 'code': exc.code}
            if exc.retry_after:
                payload['retry_after'] = exc.retry_after
            return Response(payload, status=exc.status_code)
        return super().handle_exception(exc)


class SmartOLTOnuBaseView(SmartOLTBaseView):
    required_rbac_path = '/admin/onu'


def _admin_only(view):
    return [IsAuthenticated(), IsAdmin(), HasRoleAccessPolicy()]


# ── Config ──────────────────────────────────────────────────────
class SmartOLTConfigView(SmartOLTBaseView):
    def get_permissions(self):
        if self.request.method in ('POST', 'PUT', 'DELETE'):
            return _admin_only(self)
        return super().get_permissions()

    def get(self, request):
        cfg = SmartOLTConfig.objects.first()
        if not cfg:
            return Response({'configured': False})
        return Response({
            'configured': True,
            'subdomain': cfg.subdomain,
            'api_key_hint': cfg.api_key_hint,
            'is_active': cfg.is_active,
            'last_verified_at': cfg.last_verified_at,
            'last_error': cfg.last_error,
        })

    def post(self, request):
        sub = normalize_subdomain(request.data.get('subdomain'))
        key = str(request.data.get('api_key') or '').strip()
        cfg = SmartOLTConfig.objects.first()
        if not key and cfg:
            key = decrypt_key(cfg.api_key_encrypted)  # allow changing subdomain only
        if not key:
            raise SmartOLTError('API key is required.', 400, 'missing_api_key')

        SmartOLTClient(sub, key).get_olts()  # verifies subdomain + key; raises on failure

        cfg = cfg or SmartOLTConfig()
        cfg.subdomain = sub
        cfg.api_key_encrypted = encrypt_key(key)
        cfg.api_key_hint = key[-4:]
        cfg.is_active = True
        cfg.last_verified_at = timezone.now()
        cfg.last_error = ''
        cfg.save()
        bump_cache_version()
        return self.get(request)

    put = post

    def delete(self, request):
        SmartOLTConfig.objects.all().delete()
        bump_cache_version()
        return Response(status=status.HTTP_204_NO_CONTENT)


# ── OLT side ────────────────────────────────────────────────────
class SmartOLTOverviewView(SmartOLTBaseView):
    def get(self, request):
        c = SmartOLTClient.for_tenant()
        olts = c.get_olts_cached()
        try:
            uptime = {str(u.get('olt_id')): u for u in c.get_uptime_cached()}
        except SmartOLTError:
            uptime = {}
        onus, stale = c.get_onus(force=_refresh_allowed(request))

        per = {}
        for o in onus:
            per.setdefault(o['olt_id'], []).append(o)

        out = []
        for o in olts:
            oid = str(o.get('id'))
            u = uptime.get(oid, {})
            out.append({
                'id': oid,
                'name': o.get('name', ''),
                'hardware': o.get('olt_hardware_version', ''),
                'ip': o.get('ip', ''),
                'subscription_expired': bool(o.get('subscription_expired')),
                'uptime': u.get('uptime', ''),
                'env_temp': u.get('env_temp', ''),
                'voltage': u.get('voltage'),
                'power_state': u.get('power_state'),
                'onus': summarize(per.get(oid, [])),
            })
        return Response({'olts': out, 'totals': summarize(onus), 'stale': stale})


class SmartOLTPonPortsView(SmartOLTBaseView):
    def get(self, request, olt_id):
        c = SmartOLTClient.for_tenant()
        return Response({'results': c.get_pon_ports(olt_id)})


class SmartOLTOutagesView(SmartOLTBaseView):
    def get(self, request):
        r = SmartOLTClient.for_tenant().get_outages(request.query_params.get('olt_id') or None)
        return Response({'total_pons': r.get('total_pons', 0), 'sections': r.get('sections', []),
                         'stale': r.get('stale', {})})


class SmartOLTReferenceView(SmartOLTOnuBaseView):
    def get(self, request):
        return Response(SmartOLTClient.for_tenant().get_reference())


# ── ONU side ────────────────────────────────────────────────────
class SmartOLTOnuListView(SmartOLTOnuBaseView):
    def get(self, request):
        p = request.query_params
        c = SmartOLTClient.for_tenant()
        rows, stale = c.get_onus(force=_refresh_allowed(request))

        olt_id = (p.get('olt_id') or '').strip()
        if olt_id:
            rows = [r for r in rows if r['olt_id'] == olt_id]
        counts = summarize(rows)

        st = (p.get('status') or '').strip().lower()
        if st and st != 'all':
            rows = [r for r in rows if norm_status(r['status']) == st]
        q = (p.get('q') or '').strip().lower()
        if q:
            rows = [r for r in rows if any(q in r.get(k, '').lower() for k in SEARCH_KEYS)]

        rows = sorted(rows, key=lambda r: (r['name'] or r['sn']).lower())
        try:
            page = max(1, int(p.get('page', 1)))
            size = min(100, max(1, int(p.get('page_size', 25))))
        except ValueError:
            page, size = 1, 25
        total = len(rows)
        start = (page - 1) * size
        return Response({
            'count': total, 'page': page, 'page_size': size,
            'total_pages': max(1, -(-total // size)),
            'counts': counts, 'stale': stale,
            'results': rows[start:start + size],
        })


class SmartOLTUnconfiguredView(SmartOLTOnuBaseView):
    def get(self, request):
        return Response({'results': SmartOLTClient.for_tenant().get_unconfigured()})


class SmartOLTAuthorizeView(SmartOLTOnuBaseView):
    def post(self, request):
        data = {k: str(request.data[k]).strip() for k in AUTHORIZE_FIELDS
                if request.data.get(k) not in (None, '')}
        missing = [k for k in AUTHORIZE_REQUIRED if not data.get(k)]
        if missing:
            raise SmartOLTError(f"Missing required field(s): {', '.join(missing)}", 400, 'missing_fields')
        body = SmartOLTClient.for_tenant().authorize(data)
        return Response({'ok': True, 'response': body.get('response')})


class SmartOLTOnuDetailView(SmartOLTOnuBaseView):
    def get(self, request, external_id):
        c = SmartOLTClient.for_tenant()
        rows, _ = c.get_onus()
        row = next((r for r in rows if r['external_id'] == external_id), None)
        return Response({'onu': row, 'live': c.get_onu_live(external_id)})


class SmartOLTOnuActionView(SmartOLTOnuBaseView):
    ALLOWED = {'reboot', 'enable', 'disable', 'delete', 'resync'}

    def get_permissions(self):
        if self.kwargs.get('action') == 'delete':
            return _admin_only(self)  # destructive: tenant admins only
        return super().get_permissions()

    def post(self, request, external_id, action):
        if action not in self.ALLOWED:
            return Response({'detail': 'Unknown action.'}, status=status.HTTP_404_NOT_FOUND)
        body = SmartOLTClient.for_tenant().onu_action(external_id, action)
        return Response({'ok': True, 'message': body.get('response') or f'ONU {action} sent.'})


class SmartOLTSpeedProfileView(SmartOLTOnuBaseView):
    def post(self, request, external_id):
        up = str(request.data.get('upload_speed_profile') or '').strip()
        down = str(request.data.get('download_speed_profile') or '').strip()
        if not (up or down):
            raise SmartOLTError('Choose an upload and/or download speed profile.', 400, 'missing_fields')
        body = SmartOLTClient.for_tenant().update_speed_profiles(external_id, up, down)
        return Response({'ok': True, 'message': body.get('response') or 'Speed profile updated.'})