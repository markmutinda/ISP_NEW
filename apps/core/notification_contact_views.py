"""Tenant notification contacts: extra phones/emails for renewal reminders and product updates."""
import logging

from django.db import IntegrityError
from django_tenants.utils import get_public_schema_name, schema_context
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import TenantNotificationContact
from .notification_contacts import MAX_PER_KIND, normalize_value, validate_contact
from .permissions import HasRoleAccessPolicy, IsAdmin
from .views import get_current_public_company_and_tenant

logger = logging.getLogger(__name__)

MAX_LABEL = 60


def serialize_contact(contact):
    return {
        'id': str(contact.pk),
        'kind': contact.kind,
        'value': contact.value,
        'label': contact.label,
        'receives_billing': contact.receives_billing,
        'receives_updates': contact.receives_updates,
        'is_verified': contact.is_verified,
        'is_default': False,
        'created_at': contact.created_at.isoformat() if contact.created_at else None,
    }


def default_contacts(tenant):
    """The implicit account-owner contacts currently used for reminders (read-only)."""
    try:
        from apps.subscriptions.reminder_recipients import tenant_billing_recipients
        recipients = tenant_billing_recipients(tenant)
    except Exception:
        logger.exception('Could not resolve default notification contact for tenant %s', getattr(tenant, 'pk', None))
        return []
    if not recipients:
        return []
    owner = recipients[0]
    name = f"{owner.get('first_name') or ''} {owner.get('last_name') or ''}".strip()
    label = f'Account owner ({name})' if name else 'Account owner'
    out = []
    phone = normalize_value('phone', owner.get('phone_number'))
    if phone:
        out.append(('phone', phone))
    email = normalize_value('email', owner.get('email'))
    if email:
        out.append(('email', email))
    return [{
        'id': f'default-{kind}', 'kind': kind, 'value': value, 'label': label,
        'receives_billing': True, 'receives_updates': True, 'is_verified': True,
        'is_default': True, 'created_at': None,
    } for kind, value in out]


def tenant_contact_payload(tenant):
    with schema_context(get_public_schema_name()):
        rows = list(TenantNotificationContact.objects.filter(tenant=tenant).order_by('kind', 'created_at'))
    return {
        'results': default_contacts(tenant) + [serialize_contact(c) for c in rows],
        'limits': {'phone': MAX_PER_KIND, 'email': MAX_PER_KIND},
    }


def _clean_label(raw):
    return str(raw or '').strip()[:MAX_LABEL]


def _as_bool(value, default):
    if value is None:
        return default
    return value if isinstance(value, bool) else str(value).lower() in ('1', 'true', 'yes')


class _ContactBase(APIView):
    required_rbac_path = '/admin/settings'

    def get_permissions(self):
        if self.request.method.lower() in ('post', 'patch', 'put', 'delete'):
            return [IsAuthenticated(), IsAdmin(), HasRoleAccessPolicy()]
        return [IsAuthenticated()]

    def _tenant(self, request):
        _company, tenant = get_current_public_company_and_tenant(request)
        return tenant


_NO_TENANT = ({'detail': 'Notification contacts are not available for this account.'}, status.HTTP_404_NOT_FOUND)


class NotificationContactListView(_ContactBase):
    def get(self, request):
        tenant = self._tenant(request)
        if not tenant:
            return Response(_NO_TENANT[0], status=_NO_TENANT[1])
        return Response(tenant_contact_payload(tenant))

    def post(self, request):
        tenant = self._tenant(request)
        if not tenant:
            return Response(_NO_TENANT[0], status=_NO_TENANT[1])
        kind = str(request.data.get('kind') or '').strip().lower()
        with schema_context(get_public_schema_name()):
            existing = list(TenantNotificationContact.objects.filter(tenant=tenant, kind=kind).values_list('value', flat=True))
            value, error = validate_contact(kind, request.data.get('value'), existing)
            if error:
                return Response({'value': [error], 'detail': error}, status=status.HTTP_400_BAD_REQUEST)
            try:
                contact = TenantNotificationContact.objects.create(
                    tenant=tenant, kind=kind, value=value,
                    label=_clean_label(request.data.get('label')),
                    receives_billing=_as_bool(request.data.get('receives_billing'), True),
                    receives_updates=_as_bool(request.data.get('receives_updates'), True),
                )
            except IntegrityError:
                error = 'This %s is already in your notification contacts.' % ('number' if kind == 'phone' else 'email')
                return Response({'value': [error], 'detail': error}, status=status.HTTP_400_BAD_REQUEST)
        return Response(serialize_contact(contact), status=status.HTTP_201_CREATED)


class NotificationContactDetailView(_ContactBase):
    def _get(self, request, pk):
        tenant = self._tenant(request)
        if not tenant:
            return None, None
        try:
            contact = TenantNotificationContact.objects.get(pk=pk, tenant=tenant)
        except (TenantNotificationContact.DoesNotExist, ValueError, TypeError):
            return tenant, None
        return tenant, contact

    def patch(self, request, pk):
        with schema_context(get_public_schema_name()):
            tenant, contact = self._get(request, pk)
            if not contact:
                return Response({'detail': 'Contact not found.'}, status=status.HTTP_404_NOT_FOUND)
            data = request.data
            if 'value' in data and normalize_value(contact.kind, data.get('value')) != contact.value:
                existing = list(TenantNotificationContact.objects.filter(
                    tenant=tenant, kind=contact.kind).values_list('value', flat=True))
                value, error = validate_contact(contact.kind, data.get('value'), existing, exclude_value=contact.value)
                if error:
                    return Response({'value': [error], 'detail': error}, status=status.HTTP_400_BAD_REQUEST)
                contact.value = value
                contact.is_verified = False
            if 'label' in data:
                contact.label = _clean_label(data.get('label'))
            if 'receives_billing' in data:
                contact.receives_billing = _as_bool(data.get('receives_billing'), contact.receives_billing)
            if 'receives_updates' in data:
                contact.receives_updates = _as_bool(data.get('receives_updates'), contact.receives_updates)
            contact.save()
        return Response(serialize_contact(contact))

    def delete(self, request, pk):
        with schema_context(get_public_schema_name()):
            _tenant, contact = self._get(request, pk)
            if not contact:
                return Response({'detail': 'Contact not found.'}, status=status.HTTP_404_NOT_FOUND)
            contact.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)
