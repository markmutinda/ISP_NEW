"""Owner-facing Netily Wrapped endpoints (tenant schema), mounted under /api/v1/analytics/."""
from django.utils import timezone
from rest_framework import status as http
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.analytics import wrapped
from apps.analytics.models import NetilyWrapped

EVENT_FIELDS = {
    'viewed': 'first_viewed_at',
    'completed': 'completed_at',
    'shared': 'shared_at',
}


def _is_enabled(user, today, year):
    return bool(user.is_superuser) or (wrapped.in_live_window(today, year) and wrapped.wrapped_enabled())


def _denied():
    return Response({'detail': wrapped.OWNER_DENIED_MESSAGE}, status=http.HTTP_403_FORBIDDEN)


class WrappedStatusView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        today = timezone.localdate()
        year = wrapped.wrapped_year(today)
        enabled = _is_enabled(request.user, today, year)
        owner = wrapped.is_wrapped_owner(request.user, request.tenant)
        row = NetilyWrapped.objects.filter(year=year).only('first_viewed_at', 'completed_at').first()
        return Response({
            'year': year,
            'enabled': enabled,
            'can_view': enabled and owner,
            'opened': bool(row and row.first_viewed_at),
            'completed': bool(row and row.completed_at),
        })


class WrappedPayloadView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, year):
        if not wrapped.is_wrapped_owner(request.user, request.tenant):
            return _denied()
        if not _is_enabled(request.user, timezone.localdate(), year):
            return Response({'detail': wrapped.CLOSED_MESSAGE}, status=http.HTTP_404_NOT_FOUND)
        refresh = request.user.is_superuser and request.query_params.get('refresh') == '1'
        payload = wrapped.get_or_compute(year, request.tenant, refresh=refresh)
        return Response(wrapped.absolutize_logo(payload, request))


class WrappedEventView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, year):
        if not wrapped.is_wrapped_owner(request.user, request.tenant):
            return _denied()
        field = EVENT_FIELDS.get(request.data.get('event'))
        if not field:
            return Response({'detail': 'event must be viewed, completed or shared.'},
                            status=http.HTTP_400_BAD_REQUEST)
        if request.user.is_superuser:
            return Response(status=http.HTTP_204_NO_CONTENT)
        row, _ = NetilyWrapped.objects.get_or_create(year=year)
        if getattr(row, field) is None:
            setattr(row, field, timezone.now())
            row.save(update_fields=[field])
        return Response(status=http.HTTP_204_NO_CONTENT)
