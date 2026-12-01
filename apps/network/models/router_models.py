# apps/network/models/router_models.py

import secrets
import uuid
from datetime import timedelta
from django.db import models
from django.core.validators import MinValueValidator, MaxValueValidator
from django.utils import timezone
from apps.core.models import AuditMixin, Tenant

# NOTE: Do NOT import ServiceConnection here to avoid Circular Import errors.
# We will use 'customers.ServiceConnection' as a string reference instead.

# ─── SENTINEL FOR PEER_HANDSHAKE_AGE DEFAULT ───
class _Unset:
    def __repr__(self):
        return "<unset>"

_UNSET = _Unset()
# ──────────────────────────────────────────────────

def generate_auth_key():
    random_part = secrets.token_hex(4).upper()
    return f"RTR_{random_part}_AUTH"

def generate_shared_secret():
    return secrets.token_hex(16)

def generate_api_password():
    """
    Generate a RouterOS-safe API password.
    - Max length: 20 characters (safe for v6)
    - Alphanumeric only (no special chars that might need escaping)
    """
    # Use token_hex which gives 0-9a-f only (2 chars per byte)
    return secrets.token_hex(10)  # 20 characters, hex only

class Router(AuditMixin):
    # ────────────────────────────────────────────────────────────────
    # CONSTANTS & CHOICES
    # ────────────────────────────────────────────────────────────────
    ROUTER_TYPES = [
        ('mikrotik', 'Mikrotik'),
        ('ubiquiti', 'Ubiquiti'),
        ('cisco', 'Cisco'),
        ('other', 'Other'),
    ]

    STATUS_CHOICES = [
        ('online', 'Online'),
        ('offline', 'Offline'),
        ('maintenance', 'Maintenance'),
        ('warning', 'Warning'),
        ('error', 'Error'),
    ]
    
    CONFIG_TYPES = [
        ('basic', 'Basic Router'),
        ('hotspot', 'Hotspot Only'),
        ('pppoe', 'PPPoE Only'),
        ('isp', 'Full ISP (Hotspot + PPPoE)'),
        ('full_isp', 'Full ISP with OpenVPN'),
    ]

    VPN_PROTOCOLS = [
        ('wireguard', 'WireGuard'),
        ('openvpn', 'OpenVPN'),
    ]

    # ────────────────────────────────────────────────────────────────
    # IDENTITY & TENANCY
    # ────────────────────────────────────────────────────────────────
    name = models.CharField(max_length=255, help_text="Friendly name (e.g. 'Site A Router')")
    
    # Denormalized fields for quick access
    company_name = models.CharField(max_length=255, blank=True, null=True)
    tenant_subdomain = models.CharField(max_length=100, blank=True, null=True, db_index=True)
    
    # Schema name helper for django-tenants context switching
    schema_name = models.SlugField(max_length=63, editable=False, null=True, blank=True)

    # ────────────────────────────────────────────────────────────────
    # AUTHENTICATION (Zero-Touch Core)
    # ────────────────────────────────────────────────────────────────
    auth_key = models.CharField(
        max_length=50,
        unique=True,
        default=generate_auth_key,
        help_text="The key used in the 'One-Liner' script."
    )
    is_authenticated = models.BooleanField(default=False)
    authenticated_at = models.DateTimeField(null=True, blank=True)

    # API Credentials (The script creates these ON the router)
    api_username = models.CharField(max_length=100, default='netily_api')
    api_password = models.CharField(
        max_length=255, 
        blank=True, 
        default=generate_api_password,
        help_text="Auto-generated on save (RouterOS-safe, max 20 chars)"
    )
    api_port = models.PositiveIntegerField(default=8728)

    # RADIUS Security
    shared_secret = models.CharField(
        max_length=255,
        default=generate_shared_secret,
        help_text="Secret shared between Router and RADIUS server"
    )

    # ────────────────────────────────────────────────────────────────
    # NETWORK CONFIGURATION (The "Info" Tab Logic)
    # ────────────────────────────────────────────────────────────────
    # This single field drives the entire IP logic (Gateway, Pool, DHCP)
    gateway_cidr = models.CharField(
        max_length=20, 
        default='172.18.0.1/16',
        help_text="The main Gateway IP/Subnet (e.g., 172.18.0.1/16). Pool is calculated from this."
    )
    
    # Hotspot IPAM Configuration (user-selectable via dropdowns)
    hotspot_base_ip = models.GenericIPAddressField(
        default='172.12.0.1',
        help_text="Gateway IP for the hotspot network (e.g., 172.12.0.1)"
    )
    hotspot_subnet_cidr = models.IntegerField(
        default=16,
        validators=[MinValueValidator(8), MaxValueValidator(30)],
        help_text="CIDR prefix length for hotspot subnet (e.g., 16 = /16 = 65,534 hosts)"
    )
    
    # 🔥 FIX: dns_name now defaults to blank with explicit help text
    dns_name = models.CharField(
        max_length=100,
        blank=True,
        default='',
        help_text=(
            "Optional. Leave blank — RouterOS then redirects unauthenticated "
            "clients straight to its own gateway IP with zero DNS lookup. "
            "A custom hostname here must resolve or every captive-portal "
            "redirect stalls waiting on DNS timeout."
        )
    )

    # Interface Assignments (The "Check Ports" Feature)
    # Stored as a JSON list: ["ether2", "ether3", "wlan1"]
    hotspot_interfaces = models.JSONField(
        default=list, 
        blank=True,
        help_text="List of interfaces assigned to the Hotspot Bridge"
    )
    
    wan_interface = models.CharField(max_length=50, default='ether1')

    # ────────────────────────────────────────────────────────────────
    # VPN & MANAGEMENT TUNNEL
    # ────────────────────────────────────────────────────────────────
    enable_openvpn = models.BooleanField(default=True)
    openvpn_server = models.CharField(max_length=100, default='vpn.netily.co.ke')
    openvpn_port = models.IntegerField(default=1194)
    
    # VPN Creds (Auto-generated per tenant)
    openvpn_username = models.CharField(max_length=100, blank=True, null=True)
    openvpn_password = models.CharField(max_length=100, blank=True, null=True)
    
    # The actual IP the router gets inside the VPN (e.g., 10.8.0.5)
    ip_address = models.GenericIPAddressField(
        protocol='IPv4', 
        null=True, 
        blank=True,
        help_text="Management IP (VPN Address)"
    )

    # ────────────────────────────────────────────────────────────────
    # WIREGUARD VPN (replaces OpenVPN certificate-based setup)
    # ────────────────────────────────────────────────────────────────
    vpn_protocol = models.CharField(
        max_length=10, choices=VPN_PROTOCOLS, default='wireguard',
        help_text="Tunnel type used between this router and Netily cloud"
    )
    wireguard_private_key = models.TextField(
        blank=True, null=True,
        help_text="Router's WireGuard private key (stored server-side, injected into RSC)"
    )
    wireguard_public_key = models.CharField(
        max_length=64, blank=True, null=True,
        help_text="Router's WireGuard public key (registered as peer on server)"
    )
    
    # Keep ca/client cert fields as nullable for any v6 OpenVPN fallback
    ca_certificate = models.TextField(blank=True, null=True)
    client_certificate = models.TextField(blank=True, null=True)
    client_key = models.TextField(blank=True, null=True)
    vpn_ip_address = models.GenericIPAddressField(
        protocol='IPv4', null=True, blank=True, unique=True,
        help_text="Static VPN IP assigned to this router (WireGuard AllowedIPs)"
    )
    vpn_certificate = models.ForeignKey(
        'vpn.VPNCertificate', null=True, blank=True,
        on_delete=models.SET_NULL, related_name='provisioned_routers',
    )
    vpn_provisioned = models.BooleanField(default=False)
    vpn_provisioned_at = models.DateTimeField(null=True, blank=True)
    vpn_last_seen = models.DateTimeField(null=True, blank=True)

    # ────────────────────────────────────────────────────────────────
    # REMOTE ACCESS PORTS (assigned by HAProxy manager)
    # ────────────────────────────────────────────────────────────────
    winbox_remote_port = models.PositiveIntegerField(
        null=True, blank=True,
        help_text="External port for remote Winbox access via VPN gateway"
    )
    api_remote_port = models.PositiveIntegerField(
        null=True, blank=True,
        help_text="External port for remote API access via VPN gateway"
    )

    # ────────────────────────────────────────────────────────────────
    # SERVICE FLAGS & LEGACY COMPATIBILITY
    # ────────────────────────────────────────────────────────────────
    router_type = models.CharField(max_length=50, choices=ROUTER_TYPES, default='mikrotik')
    config_type = models.CharField(max_length=20, choices=CONFIG_TYPES, default='isp')
    
    enable_hotspot = models.BooleanField(default=True)
    enable_pppoe = models.BooleanField(default=True)
    
    # ── Captive Portal Customisation (per-router) ──
    template_id = models.IntegerField(
        default=1,
        help_text="UI template for captive portal (1-7)"
    )
    # Holiday theme booked for a date window; template_id shows outside it
    holiday_template_id = models.IntegerField(null=True, blank=True)
    holiday_start = models.DateField(null=True, blank=True)
    holiday_end = models.DateField(null=True, blank=True)
    holiday_preset = models.CharField(max_length=20, blank=True, default='')
    hotspot_name = models.CharField(
        max_length=100, blank=True, default='',
        help_text="Display name on the captive portal (e.g. 'Mjengo Fast Wi-Fi')"
    )
    support_phone = models.CharField(
        max_length=20, blank=True, default='',
        help_text="Customer-care phone shown on captive portal"
    )
    announcement_text = models.CharField(
        max_length=255, blank=True, default='',
        help_text="Short banner message on the captive portal (e.g. 'Buy 24h for KES 50!')"
    )
    hide_plan_speed = models.BooleanField(
        default=False,
        help_text="If true, hide download/upload speed info on captive portal plan cards"
    )
    portal_font = models.CharField(
        max_length=40,
        blank=True,
        default='outfit',
        help_text="Typeface used on the captive portal"
    )
    logo = models.ImageField(
        upload_to='router_logos/',
        null=True, blank=True,
        help_text="ISP logo displayed on the captive portal"
    )

    pppoe_pool = models.CharField(max_length=50, default='192.40.2.10-192.40.2.254')
    pppoe_local_address = models.GenericIPAddressField(
        protocol='IPv4', null=True, blank=True, default='192.40.2.1',
        help_text="PPPoE server local address (service-name gateway)"
    )

    # ────────────────────────────────────────────────────────────────
    # HOTSPOT SSL CERTIFICATES (for HTTPS captive portal redirect)
    # ────────────────────────────────────────────────────────────────
    ssl_certificate = models.TextField(
        blank=True, null=True,
        help_text="PEM content of SSL cert for hotspot HTTPS (e.g. *.yourisp.com)"
    )
    ssl_private_key = models.TextField(
        blank=True, null=True,
        help_text="PEM content of SSL private key"
    )
    ssl_passphrase = models.CharField(
        max_length=255, blank=True, default='',
        help_text="Passphrase for the SSL key (if encrypted)"
    )

    # ────────────────────────────────────────────────────────────────
    # PROVISIONING STATE
    # ────────────────────────────────────────────────────────────────
    provision_slug = models.SlugField(
        max_length=20, unique=True, blank=True, null=True,
        help_text="Short URL-safe slug for magic-link downloads (auto-generated)"
    )
    last_provisioned_at = models.DateTimeField(null=True, blank=True)
    routeros_version = models.CharField(
        max_length=10, blank=True, null=True,
        help_text="Detected RouterOS major version (6 or 7)"
    )

    # 🔥 NEW: Version-tracking field for login.html
    last_login_html_version = models.CharField(
        max_length=10, blank=True, null=True,
        help_text="LOGIN_HTML_VERSION stamp last confirmed served to this router"
    )

    # Real-time Stats
    mac_address = models.CharField(max_length=17, null=True, blank=True)
    model = models.CharField(max_length=100, null=True, blank=True)
    firmware_version = models.CharField(max_length=50, null=True, blank=True)
    
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='offline')
    last_seen = models.DateTimeField(null=True, blank=True)
    
    total_users = models.PositiveIntegerField(default=0)
    active_users = models.PositiveIntegerField(default=0)
    uptime = models.CharField(max_length=50, null=True, blank=True)
    uptime_percentage = models.DecimalField(max_digits=5, decimal_places=2, default=0.00)
    
    location = models.CharField(max_length=255, null=True, blank=True)
    latitude = models.DecimalField(max_digits=10, decimal_places=7, null=True, blank=True)
    longitude = models.DecimalField(max_digits=10, decimal_places=7, null=True, blank=True)
    
    tags = models.JSONField(default=list, blank=True)
    notes = models.TextField(null=True, blank=True)
    is_active = models.BooleanField(default=True)

    # ── Maintenance mode (captive portal shows a notice, purchases blocked) ──
    maintenance_mode = models.BooleanField(default=False, db_index=True)
    maintenance_message = models.CharField(max_length=255, blank=True, default='')

    # Legacy fields kept to prevent migration errors during transition
    radius_server = models.GenericIPAddressField(protocol='IPv4', null=True, blank=True)
    radius_port = models.IntegerField(default=1812)
    lan_interfaces = models.CharField(max_length=200, default='ether2,ether3')
    lan_subnet = models.CharField(max_length=20, default='192.168.88.0/24')
    hotspot_subnet = models.CharField(max_length=20, default='172.19.0.0/16')
    hotspot_portal_url = models.URLField(default='https://app.yourisp.local')
    hotspot_cookie_lifetime = models.CharField(max_length=10, default='4w2d')
    hotspot_ssl_cert = models.CharField(max_length=100, blank=True, null=True)
    sla_target = models.DecimalField(max_digits=5, decimal_places=2, default=99.00)

    class Meta:
        verbose_name = 'Router'
        verbose_name_plural = 'Routers'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['ip_address']),
            models.Index(fields=['auth_key']),
            models.Index(fields=['tenant_subdomain']),
            models.Index(fields=['status']),
            models.Index(fields=['winbox_remote_port']),
            models.Index(fields=['api_remote_port']),
        ]

    def __str__(self):
        return f"{self.name} ({self.ip_address or 'No IP'})"

    def recalculate_uptime_percentage(self, days=30):
        """
        Calculate the actual uptime percentage based on RouterEvent history.
        
        This method processes the event history for the router, calculating
        total downtime from 'down' and 'up' events. The calculation is
        performed over the specified number of days (default 30).
        
        Args:
            days (int): Number of days to look back for the calculation.
                       Default is 30 days.
        
        Returns:
            float: The calculated uptime percentage (0.00 - 100.00)
        
        Notes:
            - If there are no events, returns the sla_target value (99.00%)
            - Handles open 'down' events (router still down) by calculating
              downtime up to the current time
            - Updates the uptime_percentage field on the router instance
        """
        from datetime import timedelta
        from django.utils import timezone

        # Calculate the cutoff date
        since = timezone.now() - timedelta(days=days)
        
        # Fetch all up/down events in chronological order
        events = list(
            self.events.filter(
                event_type__in=['up', 'down'],
                created_at__gte=since
            ).order_by('created_at')
        )
        
        # If no events exist, we can't calculate real uptime
        # Return the SLA target as a fallback (but mark it clearly)
        if not events:
            # Store the target as a fallback, but we should log this
            # since it means no uptime data exists
            self.uptime_percentage = float(self.sla_target)
            self.save(update_fields=['uptime_percentage', 'updated_at'])
            return float(self.uptime_percentage)
        
        # Calculate total seconds in the period
        total_seconds = days * 86400
        downtime = 0
        open_down = None
        
        # Process each event to calculate downtime
        for ev in events:
            if ev.event_type == 'down' and open_down is None:
                # Start tracking a downtime period
                open_down = ev.created_at
            elif ev.event_type == 'up' and open_down is not None:
                # End the downtime period and add to total
                downtime += (ev.created_at - open_down).total_seconds()
                open_down = None
        
        # If there's an open 'down' event (router is still down), 
        # calculate downtime up to the current moment
        if open_down is not None:
            downtime += (timezone.now() - open_down).total_seconds()
        
        # Calculate uptime percentage
        # Cap at 0% minimum (should never go negative)
        uptime_pct = max(0.0, 100 - (downtime / total_seconds * 100))
        
        # Round to 2 decimal places and store
        self.uptime_percentage = round(uptime_pct, 2)
        self.save(update_fields=['uptime_percentage', 'updated_at'])
        
        return float(self.uptime_percentage)

    def sync_status(self, force=False, peer_handshake_age=_UNSET, tunnel_up=_UNSET):
        """
        Fast status check using WireGuard handshake age (primary) or TCP fallback.
        
        For WG-provisioned routers: uses handshake age from WG peer table.
        For OpenVPN routers: uses caller-provided tunnel_up flag (from OpenVPN status log).
        For non-WG routers: falls back to resilient TCP socket check.
        
        Args:
            force (bool): If True, bypasses the cooldown check and forces a sync.
            peer_handshake_age (int|None|_UNSET): Pre-fetched handshake age from caller.
                If _UNSET, fetches it lazily via get_peer_handshake_age().
            tunnel_up (bool|_UNSET): Pre-fetched OpenVPN tunnel state from caller.
                Only used when vpn_protocol == 'openvpn'. If _UNSET, falls through
                to the WireGuard / TCP fallback path.
        
        Returns:
            str: The updated status ('online' or 'offline')
        """
        import socket
        import logging
        from django.utils import timezone
        from django.db import connection as _conn
        
        logger = logging.getLogger(__name__)
        
        # 1. COOLDOWN: Don't check if we just checked less than 30 seconds ago
        if not force and self.last_seen:
            now = timezone.now()
            diff = (now - self.last_seen).total_seconds()
            if diff < 30:  # 30-second cooldown
                return self.status

        # 2. GET IP: Use VPN IP if available, else WAN IP
        target_ip = self.vpn_ip_address if (self.vpn_provisioned and self.vpn_ip_address) else self.ip_address
        
        if not target_ip:
            self.status = 'offline'
            self.save(update_fields=['status', 'updated_at'])
            return self.status

        # Store the old status before checking
        old_status = self.status

        # 3. PRIMARY CHECK: WireGuard handshake age (fast, reliable, no network round-trip)
        new_status = None
        if self.vpn_provisioned and self.wireguard_public_key:
            try:
                if peer_handshake_age is not _UNSET:
                    age = peer_handshake_age  # pre-fetched by caller (e.g. watchdog task)
                else:
                    from apps.vpn.services.wireguard_manager import get_peer_handshake_age
                    age = get_peer_handshake_age(self.wireguard_public_key)
                new_status = 'online' if (age is not None and age < 180) else 'offline'
            except Exception:
                new_status = None  # fall through to TCP check below

        # 3a. PRIMARY CHECK (OpenVPN): caller-provided tunnel_up from the OpenVPN status log
        elif tunnel_up is not _UNSET and self.vpn_provisioned and self.vpn_protocol == 'openvpn':
            new_status = 'online' if tunnel_up else 'offline'

        # 3b. FALLBACK: Resilient socket check (legacy path, non-WG or WG lookup failed)
        if new_status is None:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(3.0)
            try:
                result = sock.connect_ex((target_ip, self.api_port or 8728))
                if result != 0:
                    sock.close()
                    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    sock.settimeout(3.0)
                    result = sock.connect_ex((target_ip, self.api_port or 8728))
                new_status = 'online' if result == 0 else 'offline'
            except Exception:
                new_status = 'offline'
            finally:
                sock.close()
        
        # ── TRIGGER ALERT ON STATUS TRANSITION ──
        # Get effective schema for tenant context
        effective_schema = self.schema_name or _conn.schema_name

        # Handle OFFLINE transition
        if old_status == 'online' and new_status == 'offline':
            from apps.messaging.tasks import send_router_offline_alert
            
            if effective_schema and effective_schema != 'public':
                send_router_offline_alert.delay(self.name, schema_name=effective_schema)
                logger.info(f"[OFFLINE ALERT] Queued SMS for {self.name} (schema={effective_schema})")
            else:
                logger.warning(f"[OFFLINE ALERT] Could not queue SMS — no valid schema for {self.name}")

        # Handle ONLINE transition (new addition)
        elif old_status == 'offline' and new_status == 'online':
            from apps.messaging.tasks import send_router_online_alert
            
            if effective_schema and effective_schema != 'public':
                send_router_online_alert.delay(self.name, schema_name=effective_schema)
                logger.info(f"[ONLINE ALERT] Queued SMS for {self.name} (schema={effective_schema})")
            else:
                logger.warning(f"[ONLINE ALERT] Could not queue SMS — no valid schema for {self.name}")

        # ── PERSIST TRANSITION FOR REACHABILITY HISTORY (heatmap chart) ──
        if old_status in ('online', 'offline') and new_status in ('online', 'offline') and old_status != new_status:
            try:
                RouterEvent.objects.create(
                    router=self,
                    event_type='up' if new_status == 'online' else 'down',
                    message=f"Router went {new_status}",
                )
            except Exception as e:
                logger.warning(f"[REACHABILITY LOG] Failed to record transition for {self.name}: {e}")
        
        # Update status and timestamp
        if new_status == 'online':
            self.last_seen = timezone.now()

        status_changed = (self.status != new_status)
        self.status = new_status

        # Only write to DB if status flipped, or on a normal (non-watchdog) cooldown-respecting call
        if status_changed or not force:
            self.save(update_fields=['status', 'last_seen', 'updated_at'])
        else:
            # still bump last_seen in memory for online routers without a DB write every cycle
            if new_status == 'online' and (timezone.now() - (self.last_seen or timezone.now())).total_seconds() > 60:
                self.save(update_fields=['last_seen', 'updated_at'])

        return self.status

    def _sync_to_global_map(self):
        """
        Sync router to the central RADIUS client table (GlobalRouterMap).
        
        CRITICAL: RADIUS traffic ONLY happens over the VPN tunnel.
        Do NOT sync to the global map unless we have a VPN IP.
        The VPN IP is what the RADIUS server sees as the NAS-IP-Address.
        
        FIX: Uses self.schema_name and self.tenant_subdomain directly
        instead of relying on connection.schema_name inside public context.
        """
        import logging
        logger = logging.getLogger(__name__)

        # 🛡️ GUARD: Only sync if we have a VPN IP
        if not self.vpn_ip_address:
            logger.debug(f"[GLOBAL MAP] Skipping {self.name} - No VPN IP assigned yet.")
            return

        from apps.core.models import GlobalRouterMap, Tenant
        from django_tenants.utils import schema_context

        try:
            # We MUST query the Tenant table from the 'public' schema
            with schema_context('public'):
                # FIXED: Use self.schema_name first instead of connection.schema_name
                current_tenant = None

                if self.schema_name:
                    current_tenant = Tenant.objects.filter(schema_name=self.schema_name).first()
                    if current_tenant:
                        logger.debug(f"[GLOBAL MAP] Found tenant by schema_name: {self.schema_name}")

                if not current_tenant and self.tenant_subdomain:
                    current_tenant = Tenant.objects.filter(subdomain=self.tenant_subdomain).first()
                    if current_tenant:
                        logger.info(f"[GLOBAL MAP] Found tenant by subdomain: {self.tenant_subdomain}")

                if not current_tenant:
                    logger.error(
                        f"[GLOBAL MAP] Cannot sync {self.name} - No tenant found for "
                        f"schema_name='{self.schema_name}', subdomain='{self.tenant_subdomain}'"
                    )
                    return

                # We only write what the GlobalRouterMap model actually contains
                obj, created = GlobalRouterMap.objects.update_or_create(
                    nas_ip=self.vpn_ip_address,
                    defaults={
                        'nas_secret': self.shared_secret,
                        'tenant': current_tenant,  # Pass the actual tenant object
                        'is_active': self.is_active,
                    }
                )
            
            action = "Created" if created else "Updated"
            logger.info(f"[GLOBAL MAP] {action} entry for {self.name} (Tenant: {current_tenant.subdomain}) with VPN IP {self.vpn_ip_address}")
            
        except Exception as e:
            logger.error(f"[GLOBAL MAP] Failed to sync {self.name} ({self.vpn_ip_address}): {e}")

    def save(self, *args, **kwargs):
        """
        Auto-generate credentials and trigger VPN provisioning safely.
        
        🔒 Uses atomic spin-lock with cache.add() (SETNX) to prevent race conditions
        during concurrent cross-tenant port allocation. Works with ANY cache backend.
        
        🛠️ FIX: Removed synchronous HAProxy and VPN provisioning calls from transaction.
        These are now handled by:
        1. VPN provisioning → triggered via post_save signal (in signals.py)
        2. HAProxy sync → deferred via Celery task on transaction commit
        """
        from django.utils.text import slugify
        import secrets
        import logging
        from django.db import transaction

        logger = logging.getLogger(__name__)

        # ────────────────────────────────────────────────────────────────
        # SAFETY CHECK: Protect the MikroTik 'admin' account!
        # ────────────────────────────────────────────────────────────────
        if not self.api_username or self.api_username.lower() == 'admin':
            self.api_username = 'netily_api'
            
        # 1. Tenant Sync
        if self.tenant_subdomain:
            clean_sub = self.tenant_subdomain.lower().replace('-', '_')
            self.schema_name = f"tenant_{clean_sub}"
        
        # 2. VPN Credentials — unique per router (tenant_router_vpn format)
        if self.enable_openvpn and not self.openvpn_username:
            tenant_prefix = slugify(self.tenant_subdomain or 'public').replace('-', '')[:10]
            router_prefix = slugify(self.name or 'router').replace('-', '')[:12]
            suffix = secrets.token_hex(2)
            self.openvpn_username = f"{tenant_prefix}_{router_prefix}_{suffix}_vpn"[:60]
        if self.enable_openvpn and not self.openvpn_password:
            self.openvpn_password = secrets.token_urlsafe(16)
        
        # 3. API Credentials — always ensure a strong password
        if not self.api_password:
            self.api_password = secrets.token_urlsafe(16)

        # 4. Provision Slug (short URL-safe identifier)
        if not self.provision_slug:
            self.provision_slug = secrets.token_hex(4).lower()

        # 5. RADIUS Shared Secret — unique per router
        if not self.shared_secret:
            self.shared_secret = secrets.token_urlsafe(16)

        # 6. Radius Server Defaults
        if self.enable_openvpn and not self.radius_server:
            self.radius_server = "10.8.0.1"

        # ────────────────────────────────────────────────────────────────
        # ── CROSS-TENANT ATOMIC PORT ALLOCATION ──────────────────────────────
        _needs_port_allocation = (
            not self.winbox_remote_port
            or not self.api_remote_port
        )

        if _needs_port_allocation:
            from apps.network.services.port_allocator import allocate_ports
            self.winbox_remote_port, self.api_remote_port = allocate_ports()
            logger.info(
                "[PORT ALLOC] Assigned to %s: winbox=%s api=%s",
                self.name, self.winbox_remote_port, self.api_remote_port,
            )

            # Ensure partial saves also include the port fields
            if 'update_fields' in kwargs and kwargs['update_fields'] is not None:
                fields = list(kwargs['update_fields'])
                if 'winbox_remote_port' not in fields:
                    fields.append('winbox_remote_port')
                if 'api_remote_port' not in fields:
                    fields.append('api_remote_port')
                kwargs['update_fields'] = fields
        # ─────────────────────────────────────────────────────────────────────

        # ── Native save ──
        super().save(*args, **kwargs)

        # ═══════════════════════════════════════════════════════════════════════
        # 🛠️ FIXED: All long-running/blocking operations now run OUTSIDE
        # the transaction, using transaction.on_commit() to ensure they
        # execute AFTER the DB transaction commits successfully.
        # ═══════════════════════════════════════════════════════════════════════

        # ── HAProxy rebuild (DEFERRED via Celery) ──
        # Previously: sync_haproxy_config() ran synchronously inside transaction
        # Now: Runs as Celery task after transaction commits
        if self.vpn_ip_address:
            from apps.network.tasks import sync_haproxy_config_task
            transaction.on_commit(lambda: sync_haproxy_config_task.delay())
            logger.info(f"[HAPROXY] Deferred sync for {self.name} (will run after transaction commit)")

        # ── REMOVED: Inline VPN provisioning call ──
        # Previously: VPNProvisioningService.provision_router() was called here
        # Now: Handled exclusively by the post_save signal in signals.py
        # This prevents duplicate provisioning triggers
        #
        # REMOVED BLOCK:
        # if self.enable_openvpn and not self.vpn_provisioned:
        #     try:
        #         from apps.vpn.services.vpn_provisioning_service import VPNProvisioningService
        #         service = VPNProvisioningService()
        #         service.provision_router(self)
        #     except Exception as e:
        #         logger.error(f"Auto-Provisioning failed for {self.name}: {e}")

        # ── RADIUS global map sync (DEFERRED via on_commit) ──
        # Previously: Ran synchronously inside transaction
        # Now: Runs after transaction commits
        if self.vpn_ip_address:
            # Use on_commit to ensure this runs after the transaction closes
            # This prevents the DB connection from being held open during the sync
            transaction.on_commit(self._sync_to_global_map)
            logger.debug(f"[GLOBAL MAP] Deferred sync for {self.name} (will run after transaction commit)")
        else:
            logger.debug(f"[GLOBAL MAP] Skipping sync for {self.name} - No VPN IP yet")

    # ────────────────────────────────────────────────────────────────
    # 🟢 ADD THESE PROPERTIES TO GENERATE FRONTEND ACCESS LINKS
    # ────────────────────────────────────────────────────────────────
    @property
    def remote_winbox_endpoint(self):
        """Returns the public address for Winbox access (e.g. vpn.netily.co.ke:40001)"""
        if self.winbox_remote_port:
            return f"{self.openvpn_server}:{self.winbox_remote_port}"
        return None

    @property
    def remote_api_endpoint(self):
        """Returns the public address for API/Dashboard interaction (e.g. vpn.netily.co.ke:50001)"""
        if self.api_remote_port:
            return f"{self.openvpn_server}:{self.api_remote_port}"
        return None

    # ────────────────────────────────────────────────────────────────
    # SMART PROPERTIES (The "Brains" for the Script Generator)
    # ────────────────────────────────────────────────────────────────
    @property
    def gateway_ip(self):
        """Extracts the base IP from the new IPAM fields"""
        # 1. Prioritize the new dynamic field
        if self.hotspot_base_ip:
            return self.hotspot_base_ip
            
        # 2. Fallback to the old cidr field if missing
        if self.gateway_cidr and '/' in self.gateway_cidr:
            return self.gateway_cidr.split('/')[0]
            
        # 3. Ultimate default
        return '172.12.0.1'

    @property
    def pool_range(self):
        """Calculates IP Pool dynamically using the IPAM Calculator"""
        if self.hotspot_base_ip and self.hotspot_subnet_cidr:
            # Use our brilliant new calculator to get the perfect pool math
            from apps.network.services.ipam_calculator import calculate_mikrotik_hotspot_network
            math = calculate_mikrotik_hotspot_network(self.hotspot_base_ip, self.hotspot_subnet_cidr)
            return math['pool_range']
            
        # Fallback for legacy routers
        return "172.12.0.10-172.12.255.254"

    # Compatibility methods
    def get_lan_ip(self): return self.gateway_ip
    def get_hotspot_ip(self): return self.gateway_ip
    def get_pppoe_local_ip(self):
        if '-' in self.pppoe_pool:
            return self.pppoe_pool.split('-')[0].rsplit('.', 1)[0] + '.1'
        return '192.40.2.1'


class RouterEvent(AuditMixin):
    # Keep existing event types...
    EVENT_TYPES = [
        ('up', 'Router Online'), ('down', 'Router Offline'), ('reboot', 'Router Rebooted'),
        ('config_change', 'Configuration Changed'), ('warning', 'Warning'), ('error', 'Error'),
        ('maintenance', 'Maintenance Mode'), ('auth_success', 'Authenticated Successfully'),
        ('auth_key_regen', 'Auth Key Regenerated'), ('backup', 'Backup Created'),
        ('user_created', 'User Created'), ('user_deleted', 'User Deleted'),
        ('user_enabled', 'User Enabled'), ('user_disabled', 'User Disabled'),
        ('queue_created', 'Queue Created'), ('queue_removed', 'Queue Removed'),
        ('interface_up', 'Interface Up'), ('interface_down', 'Interface Down'),
        ('config_sync', 'Configuration Synced'), ('script_executed', 'Script Executed'),
        ('firewall_rule_added', 'Firewall Rule Added'), ('interface_enabled', 'Interface Enabled'),
        ('interface_disabled', 'Interface Disabled'), ('queue_enabled', 'Queue Enabled'),
        ('queue_disabled', 'Queue Disabled'),
    ]

    router = models.ForeignKey(Router, on_delete=models.CASCADE, related_name='events')
    event_type = models.CharField(max_length=50, choices=EVENT_TYPES)
    message = models.TextField()
    details = models.JSONField(default=dict, blank=True, null=True)
    
    schema_name = models.SlugField(max_length=63, editable=False, null=True, blank=True)
    
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['router', 'event_type']),
            models.Index(fields=['created_at']),
        ]
    
    def save(self, *args, **kwargs):
        if self.router and self.router.schema_name:
            self.schema_name = self.router.schema_name
        super().save(*args, **kwargs)


# ====================== SUB-MODELS (Fixed Circular Imports) ======================

class MikrotikInterface(AuditMixin):
    router = models.ForeignKey(Router, on_delete=models.CASCADE, related_name='interfaces')
    interface_name = models.CharField(max_length=50)
    interface_type = models.CharField(max_length=20, choices=[
        ('ETHERNET', 'Ethernet'), ('WLAN', 'Wireless'), ('BRIDGE', 'Bridge'),
        ('VLAN', 'VLAN'), ('PPPOE', 'PPPoE'), ('OTHER', 'Other'),
    ], default='ETHERNET')
    mac_address = models.CharField(max_length=17, blank=True)
    mtu = models.IntegerField(default=1500)
    rx_bytes = models.BigIntegerField(default=0)
    tx_bytes = models.BigIntegerField(default=0)
    rx_packets = models.BigIntegerField(default=0)
    tx_packets = models.BigIntegerField(default=0)
    rx_errors = models.BigIntegerField(default=0)
    tx_errors = models.BigIntegerField(default=0)
    admin_state = models.BooleanField(default=True)
    operational_state = models.BooleanField(default=False)
    last_change = models.DateTimeField(auto_now=True)
    schema_name = models.SlugField(max_length=63, editable=False, null=True, blank=True)

    class Meta:
        unique_together = [['router', 'interface_name']]
        ordering = ['interface_name']

    def save(self, *args, **kwargs):
        if self.router and self.router.schema_name:
            self.schema_name = self.router.schema_name
        super().save(*args, **kwargs)


class HotspotUser(AuditMixin):
    router = models.ForeignKey(Router, on_delete=models.CASCADE, related_name='hotspot_users')
    
    # FIXED: Use String Reference to avoid Circular Import
    service_connection = models.OneToOneField(
        'customers.ServiceConnection',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='hotspot_user'
    )
    
    username = models.CharField(max_length=100)
    password = models.CharField(max_length=100)
    mac_address = models.CharField(max_length=17, blank=True)
    ip_address = models.GenericIPAddressField(protocol='IPv4', null=True, blank=True)
    bytes_in = models.BigIntegerField(default=0)
    bytes_out = models.BigIntegerField(default=0)
    status = models.CharField(max_length=20, choices=[
        ('ACTIVE', 'Active'), ('DISABLED', 'Disabled'),
        ('EXPIRED', 'Expired'), ('BLOCKED', 'Blocked'),
    ], default='ACTIVE')
    profile = models.CharField(max_length=100, default='default')
    
    connected_since = models.DateTimeField(null=True, blank=True)
    last_seen = models.DateTimeField(null=True, blank=True)
    schema_name = models.SlugField(max_length=63, editable=False, null=True, blank=True)

    class Meta:
        unique_together = [['router', 'username']]
        ordering = ['username']
        indexes = [models.Index(fields=['router', 'status'])]

    def save(self, *args, **kwargs):
        if self.router and self.router.schema_name:
            self.schema_name = self.router.schema_name
        super().save(*args, **kwargs)


class PPPoEUser(AuditMixin):
    router = models.ForeignKey(Router, on_delete=models.CASCADE, related_name='pppoe_users')
    
    # FIXED: Use String Reference
    service_connection = models.OneToOneField(
        'customers.ServiceConnection',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='pppoe_user'
    )
    
    username = models.CharField(max_length=100)
    password = models.CharField(max_length=100)
    caller_id = models.CharField(max_length=100, blank=True)
    local_address = models.GenericIPAddressField(protocol='IPv4', null=True, blank=True)
    remote_address = models.GenericIPAddressField(protocol='IPv4', null=True, blank=True)
    bytes_in = models.BigIntegerField(default=0)
    bytes_out = models.BigIntegerField(default=0)
    status = models.CharField(max_length=20, choices=[
        ('CONNECTED', 'Connected'), ('DISCONNECTED', 'Disconnected'),
        ('DISABLED', 'Disabled'),
    ], default='DISCONNECTED')
    profile = models.CharField(max_length=100, default='default-encryption')
    
    connected_since = models.DateTimeField(null=True, blank=True)
    last_seen = models.DateTimeField(null=True, blank=True)
    schema_name = models.SlugField(max_length=63, editable=False, null=True, blank=True)

    class Meta:
        unique_together = [['router', 'username']]
        ordering = ['username']
        indexes = [models.Index(fields=['router', 'status'])]

    def save(self, *args, **kwargs):
        if self.router and self.router.schema_name:
            self.schema_name = self.router.schema_name
        super().save(*args, **kwargs)


class MikrotikQueue(AuditMixin):
    router = models.ForeignKey(Router, on_delete=models.CASCADE, related_name='queues')
    queue_name = models.CharField(max_length=100)
    queue_type = models.CharField(max_length=20, default='SIMPLE')
    target = models.CharField(max_length=200)
    max_limit = models.CharField(max_length=50, default='10M/10M')
    burst_limit = models.CharField(max_length=50, blank=True)
    disabled = models.BooleanField(default=False)
    comment = models.TextField(blank=True)

    hotspot_user = models.ForeignKey(HotspotUser, on_delete=models.SET_NULL, null=True, blank=True)
    pppoe_user = models.ForeignKey(PPPoEUser, on_delete=models.SET_NULL, null=True, blank=True)
    schema_name = models.SlugField(max_length=63, editable=False, null=True, blank=True)

    class Meta:
        unique_together = [['router', 'queue_name']]
        ordering = ['queue_name']

    def save(self, *args, **kwargs):
        if self.router and self.router.schema_name:
            self.schema_name = self.router.schema_name
        super().save(*args, **kwargs)


class RouterConfiguration(AuditMixin):
    router = models.ForeignKey(Router, on_delete=models.CASCADE, related_name='configurations')
    config_type = models.CharField(max_length=20, choices=Router.CONFIG_TYPES)
    config_data = models.JSONField(default=dict, help_text="Configuration parameters")
    config_script = models.TextField(help_text="Generated RouterOS script")
    version = models.CharField(max_length=10, default='1.0')
    is_active = models.BooleanField(default=True)
    applied_at = models.DateTimeField(null=True, blank=True)
    applied_by = models.CharField(max_length=100, blank=True, null=True)
    schema_name = models.SlugField(max_length=63, editable=False, null=True, blank=True)
    
    class Meta:
        ordering = ['-created_at']
        indexes = [models.Index(fields=['router', 'is_active'])]
    
    def save(self, *args, **kwargs):
        if self.router and self.router.schema_name:
            self.schema_name = self.router.schema_name
        super().save(*args, **kwargs)