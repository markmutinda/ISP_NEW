from django.db import connection, transaction
from rest_framework import serializers, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.exceptions import ValidationError
from apps.core.country_utils import get_tenant_country_code
from apps.core.permissions import HasPaymentMethodPinAccess, HasRoleAccessPolicy, IsCompanyAdmin
from ..models.payment_models import AzamPayConfiguration, InvoiceItemPayment
from ..services.azampay_service import get_token, AzamPayError


class AzamPaySerializer(serializers.ModelSerializer):
    client_secret = serializers.CharField(write_only=True, required=False)
    api_key = serializers.CharField(write_only=True, required=False, allow_blank=True)

    class Meta:
        model = AzamPayConfiguration
        fields = ['id', 'app_name', 'client_id', 'client_secret', 'api_key',
                  'is_sandbox', 'is_active']
        read_only_fields = ['id']

    def validate(self, attrs):
        if not self.instance and not attrs.get('client_secret'):
            raise serializers.ValidationError({'client_secret': 'Required.'})
        if attrs.get('is_active'):
            raise serializers.ValidationError({'is_active': 'Payment completion is not yet connected.'})
        return attrs

    def create(self, validated_data):
        secret = validated_data.pop('client_secret')
        api_key = validated_data.pop('api_key', '')
        obj = AzamPayConfiguration(**validated_data)
        obj.set_secret(secret, 'client_secret')
        if api_key:
            obj.set_secret(api_key, 'api_key')
        obj.save()
        return obj

    def update(self, instance, validated_data):
        for field in ('client_secret', 'api_key'):
            value = validated_data.pop(field, None)
            if value:
                instance.set_secret(value, field)
        return super().update(instance, validated_data)


class AzamPayConfigurationViewSet(viewsets.ModelViewSet):
    serializer_class = AzamPaySerializer
    permission_classes = [IsAuthenticated, IsCompanyAdmin, HasRoleAccessPolicy, HasPaymentMethodPinAccess]
    required_rbac_path = '/admin/payment-methods'
    pagination_class = None
    http_method_names = ['get', 'post', 'patch', 'delete', 'head', 'options']

    def get_queryset(self):
        return AzamPayConfiguration.objects.filter(schema_name=connection.schema_name)

    def require_tanzania(self):
        if get_tenant_country_code(connection.schema_name) != 'TZ':
            raise ValidationError('AzamPay is available for Tanzania tenants only.')

    def sync_method(self, config):
        schema = connection.schema_name
        if config.is_active:
            AzamPayConfiguration.objects.filter(schema_name=schema).exclude(pk=config.pk).update(is_active=False)
            InvoiceItemPayment.objects.filter(schema_name=schema).update(is_active=False, is_default=False)
        method, _ = InvoiceItemPayment.objects.get_or_create(
            schema_name=schema, azampay_configuration=config,
            defaults={'code': f'AZAM_{schema}_{config.pk}', 'name': 'AzamPay',
                      'method_type': 'AZAMPAY_MOMO', 'is_active': False,
                      'created_by': self.request.user},
        )
        method.is_active = config.is_active
        method.is_default = config.is_active
        method.status = 'ACTIVE' if config.is_active else 'INACTIVE'
        method.save()

    @transaction.atomic
    def perform_create(self, serializer):
        self.require_tanzania()
        config = serializer.save(schema_name=connection.schema_name, created_by=self.request.user)
        self.sync_method(config)

    @transaction.atomic
    def perform_update(self, serializer):
        self.require_tanzania()
        config = serializer.save(updated_by=self.request.user)
        self.sync_method(config)

    def perform_destroy(self, instance):
        InvoiceItemPayment.objects.filter(azampay_configuration=instance).update(is_active=False, is_default=False)
        instance.delete()

    @action(detail=True, methods=['post'], url_path='test-connection')
    def test_connection(self, request, pk=None):
        self.require_tanzania()
        try:
            get_token(self.get_object())
        except AzamPayError as exc:
            return Response({'success': False, 'message': str(exc)}, status=400)
        return Response({'success': True, 'message': 'AzamPay credentials accepted.'})
