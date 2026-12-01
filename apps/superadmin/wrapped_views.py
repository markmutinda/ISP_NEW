"""Superadmin Netily Wrapped endpoints (public schema), mounted under /api/v1/superadmin/."""
from django.http import Http404
from django.utils import timezone
from django_tenants.utils import get_public_schema_name, get_tenant_model, schema_context
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.analytics import wrapped
from apps.core.models import GlobalSystemSettings
from .views import SUPERADMIN_PERMS


def _check_year(year):
    if not 2020 <= year <= 2100:
        raise Http404


class SuperadminWrappedTenantView(APIView):
    permission_classes = SUPERADMIN_PERMS

    def get(self, request, year, tenant_id):
        _check_year(year)
        with schema_context(get_public_schema_name()):
            tenant = (get_tenant_model().objects.select_related('company')
                      .exclude(schema_name=get_public_schema_name()).filter(pk=tenant_id).first())
        if not tenant:
            raise Http404
        payload = wrapped.get_or_compute(year, tenant, refresh=request.query_params.get('refresh') == '1')
        return Response(wrapped.absolutize_logo(payload, request))


class SuperadminWrappedPlatformView(APIView):
    permission_classes = SUPERADMIN_PERMS

    def get(self, request, year):
        _check_year(year)
        return Response(wrapped.compute_platform_wrapped(year, refresh=request.query_params.get('refresh') == '1'))


class SuperadminWrappedSettingsView(APIView):
    permission_classes = SUPERADMIN_PERMS

    def _data(self, settings_obj):
        year = wrapped.wrapped_year(timezone.localdate())
        start, end = wrapped.live_window(year)
        return {'wrapped_enabled': settings_obj.wrapped_enabled, 'year': year,
                'window': {'start': start.isoformat(), 'end': end.isoformat()}}

    def get(self, request):
        with schema_context(get_public_schema_name()):
            return Response(self._data(GlobalSystemSettings.get_solo()))

    def patch(self, request):
        value = request.data.get('wrapped_enabled')
        if not isinstance(value, bool):
            return Response({'wrapped_enabled': ['A boolean is required.']}, status=400)
        with schema_context(get_public_schema_name()):
            obj = GlobalSystemSettings.get_solo()
            obj.wrapped_enabled = value
            obj.save(update_fields=['wrapped_enabled'])
            return Response(self._data(obj))
