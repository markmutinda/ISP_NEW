# apps/network/serializers/router_serializers.py

from rest_framework import serializers
from django.conf import settings
from apps.network.models.router_models import Router, RouterEvent
from apps.core.models import Company


class RouterEventSerializer(serializers.ModelSerializer):
    """Serializer for RouterEvent model"""
    event_type_display = serializers.CharField(source='get_event_type_display', read_only=True)
    router_name = serializers.CharField(source='router.name', read_only=True)

    class Meta:
        model = RouterEvent
        fields = [
            'id',
            'router',
            'router_name',
            'event_type',
            'event_type_display',
            'message',
            'created_at',
        ]
        read_only_fields = ['created_at']


class RouterSerializer(serializers.ModelSerializer):
    VALID_PORTAL_FONTS = {
        "outfit",
        "montserrat",
        "space-grotesk",
        "calibri",
        "inter",
        "roboto",
        "lato",
        "open-sans",
        "source-sans-3",
        "ibm-plex-sans",
        "manrope",
        "dm-sans",
        "poppins",
        "plus-jakarta-sans",
        "work-sans",
        "archivo",
    }

    company_name = serializers.CharField(read_only=True)
    tenant_subdomain = serializers.CharField(read_only=True)  # This field is declared here
    router_type_display = serializers.CharField(source='get_router_type_display', read_only=True)
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    auth_status = serializers.SerializerMethodField()
    is_editable = serializers.SerializerMethodField()
    magic_link = serializers.SerializerMethodField()
    remote_access_url = serializers.SerializerMethodField()

    class Meta:
        model = Router
        fields = [
            'id', 'company_name', 'tenant_subdomain', 'name', 'ip_address', 'mac_address',
            'api_port', 'api_username', 'api_password', 'router_type', 'router_type_display',
            'model', 'firmware_version', 'location', 'latitude', 'longitude',
            'status', 'status_display', 'total_users', 'active_users', 'uptime',
            'uptime_percentage', 'sla_target', 'last_seen', 'tags', 'notes',
            'is_active', 'auth_key', 'is_authenticated', 'authenticated_at',
            'auth_status', 'shared_secret', 'is_editable', 'magic_link',
            # Cloud Controller / VPN fields
            'vpn_provisioned', 'vpn_provisioned_at', 'vpn_ip_address', 'vpn_last_seen',
            'vpn_protocol',
            'ca_certificate', 'client_certificate', 'client_key',
            # Provisioning fields
            'provision_slug', 'last_provisioned_at', 'routeros_version',
            'enable_openvpn', 'openvpn_server', 'openvpn_port',
            'enable_hotspot', 'enable_pppoe',
            'gateway_cidr', 'dns_name', 'wan_interface', 'hotspot_interfaces',
            'hotspot_base_ip', 'hotspot_subnet_cidr',
            'pppoe_pool', 'pppoe_local_address',
            'config_type',
            # Captive Portal Customisation
            'template_id', 'hotspot_name', 'support_phone', 'announcement_text', 'logo',
            'hide_plan_speed', 'portal_font',
            'holiday_template_id', 'holiday_start', 'holiday_end', 'holiday_preset',
            'maintenance_mode', 'maintenance_message',
            # Remote access ports (HAProxy managed)
            'winbox_remote_port', 'api_remote_port', 'remote_access_url',
            'created_at', 'updated_at',
        ]
        extra_kwargs = {
            'api_password': {'write_only': True, 'required': False, 'allow_blank': True},
            'auth_key': {'read_only': True},
            'ip_address': {'required': False, 'allow_blank': True, 'allow_null': True},
            'mac_address': {'required': False, 'allow_blank': True, 'allow_null': True},
            'api_username': {'required': False, 'allow_blank': True, 'allow_null': True},
            'api_port': {'required': False},
            'model': {'required': False, 'allow_blank': True, 'allow_null': True},
            'firmware_version': {'required': False, 'allow_blank': True, 'allow_null': True},
            'location': {'required': False, 'allow_blank': True, 'allow_null': True},
            'latitude': {'required': False, 'allow_null': True},
            'longitude': {'required': False, 'allow_null': True},
            'uptime': {'required': False, 'allow_blank': True, 'allow_null': True},
            'notes': {'required': False, 'allow_blank': True, 'allow_null': True},
            'tags': {'required': False},
            'status': {'read_only': True},
            'total_users': {'read_only': True},
            'active_users': {'read_only': True},
            'last_seen': {'read_only': True},
            'is_authenticated': {'read_only': True},
            'authenticated_at': {'read_only': True},
            'shared_secret': {'read_only': True},
            'provision_slug': {'read_only': True},
            'last_provisioned_at': {'read_only': True},
            'routeros_version': {'read_only': True},
            # VPN fields are managed by provisioning service, not API
            'vpn_provisioned': {'read_only': True},
            'vpn_provisioned_at': {'read_only': True},
            'vpn_ip_address': {'read_only': True},
            'vpn_last_seen': {'read_only': True},
            'ca_certificate': {'read_only': True},
            'client_certificate': {'read_only': True},
            'client_key': {'read_only': True},
            # Remote access ports (can be updated by system, but read-only for API)
            'winbox_remote_port': {'read_only': True},
            'api_remote_port': {'read_only': True},

            # Captive portal UI fields - allow read/write
            'template_id': {'required': False},
            'holiday_template_id': {'required': False, 'allow_null': True},
            'holiday_start': {'required': False, 'allow_null': True},
            'holiday_end': {'required': False, 'allow_null': True},
            'holiday_preset': {'required': False, 'allow_blank': True},
            'hotspot_name': {'required': False, 'allow_blank': True},
            'support_phone': {'required': False, 'allow_blank': True},
            'announcement_text': {'required': False, 'allow_blank': True},
            'hide_plan_speed': {'required': False},
            'portal_font': {'required': False, 'allow_blank': True},
            'logo': {'required': False, 'allow_null': True},

            # Maintenance mode - read-only; only the maintenance action sets these
            'maintenance_mode': {'read_only': True},
            'maintenance_message': {'read_only': True},
        }

    def get_auth_status(self, obj):
        if obj.is_authenticated:
            return "Authenticated"
        elif obj.auth_key:
            return "Pending Authentication"
        return "Not Configured"

    def validate_portal_font(self, value):
        normalized = (value or "outfit").strip().lower()
        if normalized not in self.VALID_PORTAL_FONTS:
            raise serializers.ValidationError("Choose a supported portal font.")
        return normalized
    
    def get_magic_link(self, obj):
        """Generate the one-liner command for MikroTik terminal."""
        try:
            from apps.network.services.mikrotik_script_generator import MikrotikScriptGenerator
            gen = MikrotikScriptGenerator(obj)
            return gen.get_magic_link()
        except Exception:
            return None
    
    def get_is_editable(self, obj):
        request = self.context.get('request')
        if request and request.user:
            if request.user.is_superuser:
                return True
            # Check if user is in the same tenant
            if hasattr(request, 'tenant') and request.tenant and obj.tenant_subdomain:
                return request.tenant.subdomain == obj.tenant_subdomain
        return False

    def get_remote_access_url(self, obj):
        """
        Generate remote access URLs for Winbox and API access via HAProxy.
        Returns None if router doesn't have remote ports assigned or VPN not provisioned.
        """
        if not obj.winbox_remote_port or not obj.api_remote_port or not obj.vpn_provisioned:
            return None
            
        vpn_host = getattr(settings, 'WG_SERVER_HOST', 'vpn.netily.co.ke')
        
        return {
            'winbox': f"{vpn_host}:{obj.winbox_remote_port}",
            'api': f"{vpn_host}:{obj.api_remote_port}",
            'instructions': f"Open Winbox → Connect to {vpn_host}:{obj.winbox_remote_port} (username: {obj.api_username or 'netily_api'})"
        }
    
    def create(self, validated_data):
        request = self.context.get('request')
        if request:
            # Safely get company and tenant info from request
            company = getattr(request, 'company', None)
            tenant = getattr(request, 'tenant', None)
            
            if company:
                validated_data['company_name'] = company.name
            else:
                # Try to get from user if company not on request
                user = request.user
                if hasattr(user, 'company') and user.company:
                    validated_data['company_name'] = user.company.name
                elif hasattr(user, 'company_name') and user.company_name:
                    validated_data['company_name'] = user.company_name
                else:
                    validated_data['company_name'] = None
            
            if tenant:
                validated_data['tenant_subdomain'] = tenant.subdomain
            else:
                # Try to get from user if tenant not on request
                user = request.user
                if hasattr(user, 'tenant') and user.tenant:
                    validated_data['tenant_subdomain'] = user.tenant.subdomain
                elif hasattr(user, 'tenant_subdomain') and user.tenant_subdomain:
                    validated_data['tenant_subdomain'] = user.tenant_subdomain
                else:
                    validated_data['tenant_subdomain'] = None
        
        return super().create(validated_data)

    def validate(self, data):
        """
        Validate router data
        """
        request = self.context.get('request')
        
        # Check for duplicate names within the same tenant
        if 'name' in data and request and hasattr(request, 'tenant'):
            tenant_subdomain = request.tenant.subdomain
            queryset = Router.objects.filter(name=data['name'], tenant_subdomain=tenant_subdomain)
            if self.instance:
                queryset = queryset.exclude(pk=self.instance.pk)
            if queryset.exists():
                raise serializers.ValidationError(
                    {"name": "A router with this name already exists in this company."}
                )
        
        # Check for duplicate IP addresses within the same tenant
        if 'ip_address' in data and data.get('ip_address') and request and hasattr(request, 'tenant'):
            tenant_subdomain = request.tenant.subdomain
            queryset = Router.objects.filter(ip_address=data['ip_address'], tenant_subdomain=tenant_subdomain)
            if self.instance:
                queryset = queryset.exclude(pk=self.instance.pk)
            if queryset.exists():
                raise serializers.ValidationError(
                    {"ip_address": "A router with this IP address already exists in this company."}
                )

        # Holiday theme: a Christmas or New Year template (list/grid encodings allowed) with a valid window
        if {'holiday_template_id', 'holiday_start', 'holiday_end'} & set(data):
            from apps.core.seasonal import HOTSPOT_HOLIDAY_TEMPLATES, validate_window
            inst = self.instance
            tpl = data.get('holiday_template_id', getattr(inst, 'holiday_template_id', None))
            if tpl:
                if int(tpl) % 100 not in HOTSPOT_HOLIDAY_TEMPLATES:
                    raise serializers.ValidationError({'holiday_template_id': 'Choose a holiday theme (Christmas or New Year).'})
                error = validate_window(data.get('holiday_start', getattr(inst, 'holiday_start', None)),
                                        data.get('holiday_end', getattr(inst, 'holiday_end', None)))
                if error:
                    raise serializers.ValidationError({'holiday_start': error})

        return data