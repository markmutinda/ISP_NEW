"""
Hotspot Ad Views

PUBLIC endpoints (captive portal):
  GET  /api/v1/hotspot/ads/serve/         — return best ad for this router
  POST /api/v1/hotspot/ads/grant-access/  — grant RADIUS access after ad completion
  GET  /api/v1/hotspot/ads/media/<pk>/    — serve ad media with range support

ADMIN endpoints (authenticated):
  GET/POST   /api/v1/hotspot/admin/ads/
  GET/PATCH/DELETE /api/v1/hotspot/admin/ads/<pk>/
  GET        /api/v1/hotspot/admin/ads/storage/
"""
import mimetypes
import os
import secrets
import string
from datetime import timedelta
from decimal import Decimal

from django.core.cache import cache
from django.db import connection, IntegrityError, transaction
from django.db.models import F, Q
from django.http import StreamingHttpResponse, HttpResponse
from django.utils import timezone

from rest_framework import status, viewsets, filters
from rest_framework.decorators import action
from rest_framework.parsers import MultiPartParser, FormParser, JSONParser
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from django_tenants.utils import schema_context, get_public_schema_name

from apps.billing.models.ad_models import HotspotAd, HotspotAdGrant, HotspotAdView, HotspotAdSlide
from apps.core.permissions import HasRoleAccessPolicy, IsAdminOrStaff
from apps.network.models.router_models import Router
from apps.core.hotspot_lock import hotspot_subscription_guard


# ─── Helpers ────────────────────────────────────────────────────────────────

ZERO_MAC = '00:00:00:00:00:00'
MAX_BANNER_SLIDES = 10


def _mb(f) -> Decimal:
    return Decimal(str(round(f.size / (1024 * 1024), 2)))


def _safe_key(s: str) -> str:
    return ''.join(c for c in (s or '') if c.isalnum() or c in '-_.')[:60]


def _non_image(files):
    return next((f for f in files if not (f.content_type or '').startswith('image/')), None)


def _valid_mac(mac: str) -> bool:
    return bool(mac) and mac != ZERO_MAC


def _resolve_tenant(subdomain: str):
    if not subdomain:
        return None
    from apps.core.models import Tenant
    with schema_context(get_public_schema_name()):
        return Tenant.objects.filter(
            Q(subdomain=subdomain) | Q(schema_name=subdomain),
            is_active=True,
        ).first()


def _normalize_mac(mac: str) -> str:
    return (mac or '').upper().replace('-', ':').strip()


def _generate_ad_access_code() -> str:
    safe = ''.join(c for c in (string.ascii_uppercase + string.digits) if c not in 'O0I1S5')
    part1 = ''.join(secrets.choice(safe) for _ in range(4))
    part2 = ''.join(secrets.choice(safe) for _ in range(4))
    return f"{part1}-{part2}"


class _AdPlan:
    """Minimal plan-like object for ad-sponsored RADIUS credentials."""
    speed_limit_mbps = '5'
    duration_minutes = 30
    data_limit_mb = None
    name = 'Ad-Sponsored'
    session_timeout = None

    def __init__(self, reward_minutes: int):
        self.duration_minutes = reward_minutes


# ─── Public: Serve Ad ───────────────────────────────────────────────────────

class HotspotAdServeView(APIView):
    """Return the best active ad for the given router. Public — no auth."""
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        router_id = request.query_params.get('router_id')
        tenant_subdomain = request.query_params.get('tenant')
        mac = _normalize_mac(request.query_params.get('mac', ''))

        # No identifiable device = no reward possible = no ad, no fake impression
        if not _valid_mac(mac):
            return Response({'ad': None})

        tenant = _resolve_tenant(tenant_subdomain)
        if not tenant:
            return Response({'ad': None})

        with schema_context(tenant.schema_name):
            now = timezone.now()
            ad = (
                HotspotAd.objects.filter(schema_name=tenant.schema_name, is_active=True)
                .filter(reward_enabled=True, reward_minutes__gt=0)
                .filter(
                    Q(start_date__isnull=True) | Q(start_date__lte=now),
                    Q(end_date__isnull=True) | Q(end_date__gte=now),
                )
                .filter(Q(router__isnull=True) | Q(router_id=router_id))
                .exclude(grants__mac_address=mac)          # already rewarded on this ad → skip
                .order_by('priority', '-created_at')
                .first()
            )
            if not ad:
                return Response({'ad': None})

            # Unique impression: one per (ad, device)
            _, created = HotspotAdView.objects.get_or_create(
                ad=ad, mac_address=mac, defaults={'schema_name': tenant.schema_name},
            )
            if created:
                HotspotAd.objects.filter(pk=ad.pk).update(impressions=F('impressions') + 1)

            return Response({
                'ad': {
                    'id': ad.id,
                    'name': ad.name,
                    'media_url': ad.get_media_url(request),
                    'media_type': ad.media_type,
                    'target_url': ad.target_url,
                    'reward_enabled': ad.reward_enabled,
                    'reward_minutes': ad.reward_minutes,
                }
            })


class HotspotAdBannerView(APIView):
    """Persistent no-reward banner slides. Public, cached, no per-device state, no DB writes."""
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        tenant_sub = (request.query_params.get('tenant') or '').strip()
        router_param = (request.query_params.get('router_id') or '').strip()
        if not tenant_sub:
            return Response({'slides': []})

        cache_key = f"hotspot:banner:v1:{_safe_key(tenant_sub)}:{_safe_key(router_param)}:{_safe_key(request.get_host())}"
        cached = cache.get(cache_key)
        if cached is not None:
            return Response(cached)

        payload = {'slides': []}
        tenant = _resolve_tenant(tenant_sub)
        if tenant:
            with schema_context(tenant.schema_name):
                now = timezone.now()
                router_q = Q(router__isnull=True)
                if router_param.isdigit():
                    router_q |= Q(router_id=int(router_param))
                ads = (HotspotAd.objects.filter(schema_name=tenant.schema_name, is_active=True)
                       .filter(Q(reward_enabled=False) | Q(reward_minutes=0))
                       .filter(Q(start_date__isnull=True) | Q(start_date__lte=now),
                               Q(end_date__isnull=True) | Q(end_date__gte=now))
                       .filter(router_q).prefetch_related('slides').order_by('priority', '-created_at'))
                slides = []
                for ad in ads:
                    if ad.media_file or ad.media_url:
                        slides.append({'id': f'{ad.id}m', 'name': ad.name, 'media_type': ad.media_type,
                                       'media_url': ad.get_media_url(request), 'target_url': ad.target_url})
                    for slide in ad.slides.all():
                        slides.append({'id': f'{ad.id}s{slide.id}', 'name': ad.name, 'media_type': 'IMAGE',
                                       'media_url': slide.get_url(request), 'target_url': ad.target_url})
                payload = {'slides': slides}

        cache.set(cache_key, payload, timeout=20)
        return Response(payload)


# ─── Public: Grant Access After Ad Completion ────────────────────────────────

class HotspotAdGrantView(APIView):
    """Grant RADIUS internet access after ad is fully watched. Public — no auth."""
    permission_classes = [AllowAny]
    authentication_classes = []

    @hotspot_subscription_guard
    def post(self, request):
        ad_id = request.data.get('ad_id')
        mac_address = _normalize_mac(request.data.get('mac_address', ''))
        router_id = request.data.get('router_id')
        tenant_subdomain = request.data.get('tenant')

        if not all([ad_id, router_id, tenant_subdomain]) or not _valid_mac(mac_address):
            return Response({'error': 'Missing required fields'}, status=status.HTTP_400_BAD_REQUEST)

        tenant = _resolve_tenant(tenant_subdomain)
        if not tenant:
            return Response({'error': 'Invalid tenant'}, status=status.HTTP_400_BAD_REQUEST)

        with schema_context(tenant.schema_name):
            # Validate ad
            try:
                ad = HotspotAd.objects.get(id=ad_id, is_active=True, schema_name=tenant.schema_name)
            except HotspotAd.DoesNotExist:
                return Response({'error': 'Ad not found'}, status=status.HTTP_404_NOT_FOUND)

            if not ad.reward_enabled or ad.reward_minutes == 0:
                return Response({'error': 'This ad has no reward'}, status=status.HTTP_400_BAD_REQUEST)

            # Validate router
            try:
                router = Router.objects.get(id=router_id, is_active=True)
            except Router.DoesNotExist:
                return Response({'error': 'Router not found'}, status=status.HTTP_404_NOT_FOUND)

            now = timezone.now()

            # 1) Already claimed THIS ad → never rewarded twice (even after the reward expired)
            claimed = HotspotAdGrant.objects.filter(ad=ad, mac_address=mac_address).first()
            if claimed:
                if claimed.expires_at > now:
                    remaining = max(0, int((claimed.expires_at - now).total_seconds() / 60))
                    return Response({
                        'error': f'Already has active ad access. {remaining} minute(s) remaining.',
                        'access_code': claimed.access_code,
                        'expires_at': claimed.expires_at.isoformat(),
                        'already_active': True,
                    }, status=status.HTTP_409_CONFLICT)
                return Response(
                    {'error': 'You have already claimed the reward for this ad.', 'already_claimed': True},
                    status=status.HTTP_409_CONFLICT,
                )

            # 2) Any other active ad grant on this router (existing cooldown behaviour)
            active = HotspotAdGrant.objects.filter(
                mac_address=mac_address, router=router, expires_at__gt=now,
                schema_name=tenant.schema_name,
            ).first()
            if active:
                remaining = max(0, int((active.expires_at - now).total_seconds() / 60))
                return Response({
                    'error': f'Already has active ad access. {remaining} minute(s) remaining.',
                    'access_code': active.access_code,
                    'expires_at': active.expires_at.isoformat(),
                    'already_active': True,
                }, status=status.HTTP_409_CONFLICT)

            # 3) Unique access code
            from apps.billing.models.hotspot_models import HotspotSession
            access_code = _generate_ad_access_code()
            for _ in range(20):
                if not HotspotSession.objects.filter(access_code=access_code).exists() \
                   and not HotspotAdGrant.objects.filter(access_code=access_code).exists():
                    break
                access_code = _generate_ad_access_code()

            expires_at = now + timedelta(minutes=ad.reward_minutes)

            # 4) Reserve the claim FIRST. The DB unique constraint makes double-taps
            #    and parallel requests impossible to both win.
            try:
                with transaction.atomic():
                    grant = HotspotAdGrant.objects.create(
                        ad=ad, mac_address=mac_address, router=router,
                        access_code=access_code, expires_at=expires_at,
                        schema_name=tenant.schema_name,
                    )
            except IntegrityError:
                return Response(
                    {'error': 'You have already claimed the reward for this ad.', 'already_claimed': True},
                    status=status.HTTP_409_CONFLICT,
                )

            # 5) Provision RADIUS; release the claim if it fails so the user can retry
            from apps.billing.services.hotspot_radius_service import HotspotRadiusService
            ok = HotspotRadiusService().create_hotspot_credentials(
                username=access_code, password=access_code, router=router,
                plan=_AdPlan(ad.reward_minutes), expires_at=expires_at, mac_address=mac_address,
            )
            if not ok:
                grant.delete()
                return Response({'error': 'Failed to create RADIUS credentials'},
                                status=status.HTTP_500_INTERNAL_SERVER_ERROR)

            HotspotAd.objects.filter(pk=ad.pk).update(completions=F('completions') + 1)

            return Response({
                'status': 'success',
                'access_code': access_code,
                'expires_at': expires_at.isoformat(),
                'reward_minutes': ad.reward_minutes,
            })


# ─── Public: Serve Ad Media with Range Support ────────────────────────────────

class HotspotAdMediaView(APIView):
    """
    Serves ad media files with proper range-request support.
    This ensures browsers can seek and buffer efficiently.
    Public — no auth needed for playback.
    """
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request, pk):
        tenant_subdomain = request.query_params.get('tenant')

        tenant = _resolve_tenant(tenant_subdomain)
        if not tenant:
            return HttpResponse(status=404)

        with schema_context(tenant.schema_name):
            try:
                ad = HotspotAd.objects.get(pk=pk, is_active=True, schema_name=tenant.schema_name)
            except HotspotAd.DoesNotExist:
                return HttpResponse(status=404)
            slide_id = request.query_params.get('slide')
            slide = (ad.slides.filter(pk=int(slide_id)).only('media_file').first()
                     if slide_id and slide_id.isdigit() else None)
            if slide_id and not slide:
                return HttpResponse(status=404)

        media_field = slide.media_file if slide else ad.media_file
        if not media_field:
            return HttpResponse(status=404)

        file_path = media_field.path
        if not os.path.exists(file_path):
            return HttpResponse(status=404)

        file_size = os.path.getsize(file_path)
        content_type, _ = mimetypes.guess_type(file_path)
        content_type = content_type or 'application/octet-stream'

        range_header = request.META.get('HTTP_RANGE')

        if range_header:
            # Parse "bytes=start-end"
            byte_range = range_header.strip().replace('bytes=', '')
            parts = byte_range.split('-')
            start = int(parts[0]) if parts[0] else 0
            end = int(parts[1]) if parts[1] else file_size - 1
            end = min(end, file_size - 1)
            length = end - start + 1

            def file_iterator(path, offset, chunk_size=65536):
                with open(path, 'rb') as f:
                    f.seek(offset)
                    remaining = length
                    while remaining > 0:
                        data = f.read(min(chunk_size, remaining))
                        if not data:
                            break
                        remaining -= len(data)
                        yield data

            response = StreamingHttpResponse(
                file_iterator(file_path, start),
                status=206,
                content_type=content_type,
            )
            response['Content-Range'] = f'bytes {start}-{end}/{file_size}'
            response['Content-Length'] = str(length)
        else:
            def full_file_iterator(path, chunk_size=65536):
                with open(path, 'rb') as f:
                    while True:
                        data = f.read(chunk_size)
                        if not data:
                            break
                        yield data

            response = StreamingHttpResponse(
                full_file_iterator(file_path),
                content_type=content_type,
            )
            response['Content-Length'] = str(file_size)

        response['Accept-Ranges'] = 'bytes'
        response['Cache-Control'] = 'public, max-age=86400'  # Cache 24h on device
        response['Access-Control-Allow-Origin'] = '*'
        return response


# ─── Admin: Ad Management (Authenticated) ────────────────────────────────────

class HotspotAdAdminViewSet(viewsets.ModelViewSet):
    """CRUD for hotspot ads. Staff only."""
    permission_classes = [IsAuthenticated, IsAdminOrStaff, HasRoleAccessPolicy]
    required_rbac_path = "/admin/ads"
    parser_classes = [MultiPartParser, FormParser, JSONParser]
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['name']
    ordering_fields = ['priority', 'created_at', 'impressions', 'completions']
    ordering = ['priority', '-created_at']

    def get_queryset(self):
        return HotspotAd.objects.filter(schema_name=connection.schema_name).prefetch_related('slides')

    def _serialize_ad(self, ad, request=None):
        return {
            'id': ad.id,
            'name': ad.name,
            'media_url': ad.get_media_url(request),
            'media_type': ad.media_type,
            'slides': [{'id': s.id, 'url': s.get_url(request), 'file_size_mb': float(s.file_size_mb)}
                       for s in ad.slides.all()],
            'file_size_mb': float(ad.file_size_mb),
            'target_url': ad.target_url,
            'reward_enabled': ad.reward_enabled,
            'reward_minutes': ad.reward_minutes,
            'router': ad.router_id,
            'is_active': ad.is_active,
            'start_date': ad.start_date,
            'end_date': ad.end_date,
            'priority': ad.priority,
            'impressions': ad.impressions,
            'completions': ad.completions,
            'ctr': round(ad.completions / ad.impressions * 100, 2) if ad.impressions else 0,
            'created_at': ad.created_at.isoformat(),
        }

    def list(self, request, *args, **kwargs):
        ads = self.filter_queryset(self.get_queryset())
        return Response([self._serialize_ad(a, request) for a in ads])

    def retrieve(self, request, *args, **kwargs):
        return Response(self._serialize_ad(self.get_object(), request))

    def create(self, request, *args, **kwargs):
        schema = connection.schema_name
        media_file = request.FILES.get('media_file')
        slide_files = request.FILES.getlist('slides')
        if _non_image(slide_files):
            return Response({'error': 'Extra banner files must be images.'}, status=status.HTTP_400_BAD_REQUEST)
        if len(slide_files) + (1 if media_file else 0) > MAX_BANNER_SLIDES:
            return Response({'error': f'Maximum {MAX_BANNER_SLIDES} images per ad.'}, status=status.HTTP_400_BAD_REQUEST)
        file_size_mb = _mb(media_file) if media_file else Decimal('0')
        need = file_size_mb + sum((_mb(f) for f in slide_files), Decimal('0'))
        available = HotspotAd.get_available_storage_mb(schema)
        if need > available:
            return Response({'error': f'Not enough storage. You need {need:.1f}MB but only {available:.1f}MB available. Delete inactive ads to free space.'}, status=status.HTTP_400_BAD_REQUEST)
        reward_minutes = max(0, min(60, int(request.data.get('reward_minutes', 30))))
        with transaction.atomic():
            ad = HotspotAd.objects.create(
                schema_name=schema, name=request.data.get('name', 'Untitled Ad'), media_file=media_file,
                media_url=request.data.get('media_url', ''), media_type=request.data.get('media_type', 'VIDEO'),
                file_size_mb=file_size_mb, target_url=request.data.get('target_url', ''),
                reward_enabled=request.data.get('reward_enabled', 'true') in (True, 'true', '1'),
                reward_minutes=reward_minutes, router_id=request.data.get('router') or None,
                is_active=request.data.get('is_active', 'true') in (True, 'true', '1'),
                priority=int(request.data.get('priority', 1)), created_by=request.user,
            )
            for i, f in enumerate(slide_files):
                HotspotAdSlide.objects.create(schema_name=schema, ad=ad, media_file=f, file_size_mb=_mb(f), sort_order=i)
        ad = self.get_queryset().get(pk=ad.pk)
        return Response(self._serialize_ad(ad, request), status=status.HTTP_201_CREATED)

    def partial_update(self, request, *args, **kwargs):
        ad = self.get_object()
        data = request.data
        schema = connection.schema_name
        slide_files = request.FILES.getlist('slides')
        new_main = request.FILES.get('media_file')
        raw_remove = data.getlist('remove_slides') if hasattr(data, 'getlist') else (data.get('remove_slides') or [])
        remove_ids = [int(x) for x in raw_remove if str(x).isdigit()]
        if slide_files or new_main or remove_ids:
            if _non_image(slide_files):
                return Response({'error': 'Extra banner files must be images.'}, status=status.HTTP_400_BAD_REQUEST)
            removing = list(ad.slides.filter(pk__in=remove_ids)) if remove_ids else []
            remaining = ad.slides.count() - len(removing)
            if remaining + len(slide_files) + (1 if (ad.media_file or ad.media_url or new_main) else 0) > MAX_BANNER_SLIDES:
                return Response({'error': f'Maximum {MAX_BANNER_SLIDES} images per ad.'}, status=status.HTTP_400_BAD_REQUEST)
            add_mb = sum((_mb(f) for f in slide_files), Decimal('0')) + (_mb(new_main) if new_main else Decimal('0'))
            freed = sum((s.file_size_mb for s in removing), Decimal('0'))
            if new_main and ad.media_file:
                freed += ad.file_size_mb
            if add_mb > HotspotAd.get_available_storage_mb(schema) + freed:
                return Response({'error': 'Not enough storage for these files. Delete inactive ads or smaller images.'}, status=status.HTTP_400_BAD_REQUEST)
            with transaction.atomic():
                for slide in removing:
                    slide.media_file.delete(save=False)
                    slide.delete()
                if new_main:
                    if ad.media_file:
                        ad.media_file.delete(save=False)
                    ad.media_file = new_main
                    ad.file_size_mb = _mb(new_main)
                    ad.media_type = 'VIDEO' if (new_main.content_type or '').startswith('video/') else 'IMAGE'
                start = ad.slides.count()
                for i, f in enumerate(slide_files):
                    HotspotAdSlide.objects.create(schema_name=schema, ad=ad, media_file=f, file_size_mb=_mb(f), sort_order=start + i)
        if 'name' in data:
            ad.name = data['name']
        if 'target_url' in data:
            ad.target_url = data['target_url']
        if 'reward_enabled' in data:
            ad.reward_enabled = data['reward_enabled'] in (True, 'true', '1')
        if 'reward_minutes' in data:
            ad.reward_minutes = max(0, min(60, int(data['reward_minutes'])))
        if 'is_active' in data:
            ad.is_active = data['is_active'] in (True, 'true', '1')
        if 'priority' in data:
            ad.priority = int(data['priority'])
        if 'router' in data:
            ad.router_id = data['router'] or None

        ad.save()
        ad = self.get_queryset().get(pk=ad.pk)
        return Response(self._serialize_ad(ad, request))

    def destroy(self, request, *args, **kwargs):
        ad = self.get_object()
        for slide in ad.slides.all():
            slide.media_file.delete(save=False)
        if ad.media_file:
            ad.media_file.delete(save=False)
        ad.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=False, methods=['get'])
    def storage(self, request):
        schema = connection.schema_name
        used = HotspotAd.get_used_storage_mb(schema)
        total = HotspotAd.STORAGE_LIMIT_MB
        return Response({
            'used_mb': float(used),
            'total_mb': float(total),
            'available_mb': float(total - used),
            'percentage': round(float(used / total * 100), 1),
        })

    @action(detail=True, methods=['post'])
    def toggle_active(self, request, pk=None):
        ad = self.get_object()
        ad.is_active = not ad.is_active
        ad.save(update_fields=['is_active', 'updated_at'])
        return Response({'id': ad.id, 'is_active': ad.is_active})

    @action(detail=True, methods=['get'], url_path='report-pdf')
    def report_pdf(self, request, pk=None):
        import logging
        from apps.billing.services.ad_report_pdf import build_ad_report_pdf
        from apps.core.pdf_reports import pdf_response, safe_filename

        ad = self.get_object()  # already tenant-scoped via get_queryset()
        try:
            pdf_bytes = build_ad_report_pdf(ad, request)
        except Exception:
            logging.getLogger(__name__).exception("Ad report PDF failed for ad %s", pk)
            return Response({'error': 'Could not generate the report. Please try again.'},
                            status=status.HTTP_500_INTERNAL_SERVER_ERROR)
        return pdf_response(pdf_bytes, f"ad-report-{safe_filename(ad.name)}.pdf")
