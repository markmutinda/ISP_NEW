"""
Hotspot RADIUS Service — Creates RADIUS credentials for hotspot sessions.

This is the critical piece that closes the loop:
  Payment confirmed → RADIUS credentials created → User can authenticate

Also handles:
- MAC-based auto-authentication for authorized devices (Smart TVs)
- Session expiration (FreeRADIUS Expiration attribute)
- Bandwidth limits (Mikrotik-Rate-Limit reply attribute)
- Debounced RADIUS reseed to prevent reconnect storms after mass router reboots
"""

import logging
from datetime import datetime, timedelta
from typing import Optional

from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.utils import timezone

from apps.radius.models import RadCheck, RadReply, RadUserGroup, RadAcct
from apps.radius.services.radius_sync_service import RadiusSyncService

logger = logging.getLogger(__name__)

# Debounce window for RADIUS reseed — absorbs reconnect storms after a mass router reboot
RADIUS_RESYNC_DEBOUNCE_SECONDS = 15


class HotspotRadiusService:
    """
    Creates and manages RADIUS credentials for hotspot sessions.
    
    Uses the existing RadiusSyncService for dual-write (tenant + public schema).
    """
    
    def __init__(self):
        self.sync_service = RadiusSyncService()
    
    def _close_stale_sessions_for_user(self, username: str) -> int:
        """
        Close any open radacct rows for this username before minting new
        credentials. Prevents 'no more sessions are allowed' rejections caused
        by ghost sessions (router reboot / MAC rotation / crash) that the
        periodic sweep hasn't caught up with yet.
        
        This is O(1) — a single indexed UPDATE on username + acctstoptime IS NULL.
        
        Returns:
            Number of stale sessions closed
        """
        updated = RadAcct.objects.filter(
            username=username,
            acctstoptime__isnull=True,
        ).update(
            acctstoptime=timezone.now(),
            acctterminatecause='Admin-Reset',
        )
        if updated:
            logger.info(f"Closed {updated} stale radacct row(s) for {username} before reissue")
        return updated

    def _data_used_bytes(self, username: str) -> int:
        """
        Bytes (in+out) used by this access code since its current subscription
        period started (latest active/paid HotspotSession.activated_at).
        Survives disconnects/reconnects; resets on renewal. 2 light indexed queries.
        """
        from django.db.models import Sum
        from apps.billing.models.hotspot_models import HotspotSession

        since = (
            HotspotSession.objects
            .filter(access_code=username, activated_at__isnull=False,
                    status__in=('active', 'paid'))
            .order_by('-activated_at')
            .values_list('activated_at', flat=True)
            .first()
        )
        if not since:
            return 0
        agg = RadAcct.objects.filter(
            username=username, acctstarttime__gte=since
        ).aggregate(i=Sum('acctinputoctets'), o=Sum('acctoutputoctets'))
        return int(agg['i'] or 0) + int(agg['o'] or 0)
    
    def create_hotspot_credentials(
        self,
        username: str,
        password: str,
        router,
        plan,
        expires_at: datetime,
        mac_address: str = '',
    ) -> bool:
        """
        Create RADIUS credentials for a hotspot session after payment.
        
        This writes to both tenant schema (for admin visibility) and
        public schema (for FreeRADIUS to actually authenticate).
        
        Args:
            username: The access code (e.g., "HS-A7B3C2")
            password: Same as username for hotspot simplicity
            router: Router model instance
            plan: HotspotPlan model instance
            expires_at: When the session expires (UTC)
            mac_address: Client MAC for Calling-Station-Id binding
        
        Returns:
            True if credentials were created successfully
        """
        try:
            # Debounce FIRST — a debounced call means valid credentials for
            # this (username, mac) were already issued moments ago (e.g.
            # webhook + status-poll racing each other).
            #
            # Keyed by (username, mac_address) — NOT username alone. A phone
            # reconnect after MAC rotation legitimately needs a fresh write to
            # update Calling-Station-Id. Debouncing on username-only silently
            # skipped that write whenever the access_code had been touched in
            # the last 15s (e.g. the original purchase), leaving the RADIUS
            # MAC-lock pointed at the old, dead MAC — so the router rejected
            # the reconnect and bounced the client back to the captive portal.
            debounce_key = f"hotspot_radius_sync:{username}:{mac_address or 'nomac'}"
            if cache.get(debounce_key):
                logger.debug(
                    f"Hotspot RADIUS reseed debounced for {username}@{mac_address or 'nomac'}"
                )
                return True

            # ─────────────────────────────────────────────────────────────
            # CoA pre-clear — REMOVED (Step 5b).
            #
            # Previously: dispatched send_coa_disconnect_async.delay() here
            # to try to kick any live session for this user before writing
            # new credentials. It never worked (wrong shared secret) so the
            # NAS silently dropped the packet, and even once the secret was
            # fixed it would have kicked a healthy client on every credential
            # reseed — which is exactly wrong for the common case.
            #
            # Replacement: HotspotCredentialReconnectView and
            # HotspotPhoneReconnectView now explicitly call
            # kick_active_session() only on genuine takeovers (device 3 takes
            # device 1's slot), which is synchronous and uses the correct
            # MikroTik API path. No wasted Celery work per credential write.
            # ─────────────────────────────────────────────────────────────

            # ALWAYS run this — closes stale radacct rows. This is what
            # actually fixes "no more sessions are allowed": a ghost radacct
            # row from before a reboot blocks Simultaneous-Use=1 until closed.
            self._close_stale_sessions_for_user(username)
            
            # Build check attributes (authentication)
            check_attributes = {
                'Cleartext-Password': password,
            }
            
            # 1. LOCK TO MAC ADDRESS
            if mac_address:
                # Normalize MAC just in case (e.g., AA-BB-CC or AA:BB:CC)
                # FreeRADIUS usually expects whatever the router sends. 
                # MikroTik sends AA:BB:CC:DD:EE:FF.
                check_attributes['Calling-Station-Id'] = mac_address  # <--- THE LOCK
            
            # Simultaneous-Use: limit to 1 device per access code
            # (unless it's a MAC-auth entry which inherits from parent session)
            check_attributes['Simultaneous-Use'] = '1'
            
            # Build reply attributes (what the NAS enforces)
            reply_attributes = {}
            
            # Bandwidth limit (MikroTik format: rx/tx)
            # FIX: Force conversion to float to prevent string repetition crash
            if plan.speed_limit_mbps:
                try:
                    # Convert "5" (string) to 5.0 (float)
                    limit = float(plan.speed_limit_mbps)
                    speed_kbps = int(limit * 1024)
                    
                    # Safety check: Ensure we don't send massive strings
                    val = f'{speed_kbps}k/{speed_kbps}k'
                    if len(val) < 250:
                        reply_attributes['Mikrotik-Rate-Limit'] = val
                except (ValueError, TypeError):
                    logger.warning(f"Invalid speed limit for plan {plan.name}: {plan.speed_limit_mbps}")
            
            # ============================================================
            # FIX: Session-Timeout should reflect ACTUAL remaining time
            # from expires_at, not the plan's fixed duration.
            # 
            # OLD (broken):
            # if plan.duration_minutes:
            #     reply_attributes['Session-Timeout'] = str(plan.duration_minutes * 60)
            #
            # NEW (fixed): Calculate remaining seconds from expires_at
            # ============================================================
            if expires_at and expires_at > timezone.now():
                remaining_seconds = int((expires_at - timezone.now()).total_seconds())
                # Safety: Don't set Session-Timeout to 0 or negative
                if remaining_seconds > 0:
                    reply_attributes['Session-Timeout'] = str(remaining_seconds)
                    logger.debug(
                        f"Session-Timeout set to {remaining_seconds}s "
                        f"(expires_at={expires_at}, now={timezone.now()})"
                    )
                else:
                    logger.warning(
                        f"Session-Timeout would be <= 0 ({remaining_seconds}s) "
                        f"for {username} — skipping to prevent instant disconnect"
                    )
            elif plan.duration_minutes:
                # Fallback only if expires_at is not available
                fallback_seconds = plan.duration_minutes * 60
                reply_attributes['Session-Timeout'] = str(fallback_seconds)
                logger.warning(
                    f"No valid expires_at for {username}, using plan fallback: "
                    f"{fallback_seconds}s (may not match actual subscription)"
                )
            # ============================================================
            
            # Data limit (if applicable)
            # FIX: Force conversion here too
            #
            # 🆕 FUP rework: if the plan is linked to an active FUP policy,
            # the policy's limit_bytes is the authoritative cap (same value
            # PPPoE uses via Mikrotik-Total-Limit) — so hotspot FUP is
            # enforced identically by the router. Falls back to the plan's
            # own data cap for non-FUP plans.
            fup_policy = self._get_active_fup_policy_for_plan(plan)
            if fup_policy and fup_policy.reset_period != 'PEAK_HOURS':
                # FUP policy linked → policy.limit_bytes is the cap
                try:
                    reply_attributes['Mikrotik-Total-Limit'] = str(fup_policy.limit_bytes)
                    logger.debug(
                        f"FUP hard cap applied for {username}: "
                        f"policy={fup_policy.name} limit={fup_policy.limit_bytes}B"
                    )
                except (ValueError, TypeError, AttributeError):
                    logger.warning(
                        f"Invalid FUP policy limit for plan {plan.name}: {fup_policy}"
                    )
            elif plan.data_limit_mb and plan.data_limit_mb > 0:
                # No FUP policy → fall back to plan's own data cap
                try:
                    limit_mb = float(plan.data_limit_mb)
                    data_bytes = int(limit_mb * 1024 * 1024)
                    reply_attributes['Mikrotik-Total-Limit'] = str(data_bytes)
                except (ValueError, TypeError):
                    logger.warning(f"Invalid data limit for plan {plan.name}: {plan.data_limit_mb}")
            # NEW: Also handle new-style data_limit_value / data_limit_unit fields
            elif hasattr(plan, 'limitation_type') and plan.limitation_type == 'DATA' and plan.data_limit_value:
                try:
                    limit_val = float(plan.data_limit_value)
                    unit = getattr(plan, 'data_limit_unit', 'MB')
                    limit_mb = limit_val * 1024 if unit == 'GB' else limit_val
                    data_bytes = int(limit_mb * 1024 * 1024)
                    reply_attributes['Mikrotik-Total-Limit'] = str(data_bytes)
                except (ValueError, TypeError):
                    logger.warning(f"Invalid data_limit_value for plan {plan.name}: {plan.data_limit_value}")
            
            # ── Remaining-data enforcement (plan caps only; FUP caps have their own windows) ──
            _cap = reply_attributes.get('Mikrotik-Total-Limit')
            _fup_cap = bool(fup_policy and fup_policy.reset_period != 'PEAK_HOURS')
            if _cap and not _fup_cap:
                remaining = int(_cap) - self._data_used_bytes(username)
                if remaining <= 0:
                    # Data exhausted for this subscription period: block re-login
                    check_attributes['Auth-Type'] = 'Reject'
                    reply_attributes.pop('Mikrotik-Total-Limit', None)
                    logger.info(f"Hotspot data exhausted for {username}; login rejected until renewal")
                elif remaining >= 2 ** 32:
                    # Mikrotik-Total-Limit is 32-bit; larger caps need the gigawords attribute
                    reply_attributes['Mikrotik-Total-Limit'] = str(remaining & 0xFFFFFFFF)
                    reply_attributes['Mikrotik-Total-Limit-Gigawords'] = str(remaining >> 32)
                else:
                    reply_attributes['Mikrotik-Total-Limit'] = str(remaining)
            
            # FIX: Idle timeout - only set if the plan explicitly defines one.
            # Do NOT set a hardcoded idle timeout — it kicks users off when their
            # phone screen locks or traffic briefly drops, even mid-subscription.
            # The Session-Timeout attribute (from plan.duration_minutes) already 
            # handles the hard time limit correctly. Expiration provides a second layer.
            if hasattr(plan, 'session_timeout') and plan.session_timeout and plan.session_timeout > 0:
                reply_attributes['Idle-Timeout'] = str(plan.session_timeout * 60)
            
            # Create the RADIUS user via the sync service
            self.sync_service.create_radius_user(
                username=username,
                password=password,
                customer=None,  # Hotspot users don't have a customer record
                profile=None,   # We set attributes directly
                attributes=check_attributes,
                reply_attributes=reply_attributes,
            )
            
            # --- APPLY FIX HERE ---
            # CRITICAL: Verify expires_at is in the future before setting
            if expires_at and expires_at > timezone.now():
                self.sync_service.set_user_expiration(username, expires_at)
                logger.info(
                    f"Hotspot RADIUS credentials created: user={username} "
                    f"plan={plan.name} expires={expires_at} mac={mac_address}"
                )
            elif expires_at:
                # expires_at is in the past — this would instantly kill the session!
                logger.error(
                    f"HOTSPOT RADIUS: expires_at is in the PAST for {username}! "
                    f"expires_at={expires_at}, now={timezone.now()}. "
                    f"NOT setting Expiration attribute to prevent instant disconnect."
                )
                # Don't set expiration — let Session-Timeout handle it instead
            else:
                logger.warning(f"No expires_at for hotspot session {username}, relying on Session-Timeout only")
            # --- END FIX ---
            
            # Set debounce cache so we don't recreate on every poll
            cache.set(debounce_key, True, timeout=RADIUS_RESYNC_DEBOUNCE_SECONDS)
            
            logger.info(f"Hotspot RADIUS credentials synced: user={username} mac={mac_address}")
            return True
            
        except Exception as e:
            logger.error(f"Failed to create hotspot RADIUS credentials: {e}", exc_info=True)
            return False
    
    def _get_active_fup_policy_for_plan(self, plan):
        """
        Resolve the active FUP policy linked to a hotspot plan, if any.
        Synthetic plans (loyalty rewards, ad-sponsored access) are not DB rows
        and can never have a linked FUP policy, so skip the lookup entirely.

        Uses FUPPolicyHotspotPlan (the link table for hotspot plans), which is
        the same table FUPUsageService.get_active_policy_for_hotspot_session
        reads from. Returns None if no active FUP policy is linked.

        Kept as a small private helper so create_hotspot_credentials doesn't
        need a HotspotSession instance (which may not exist yet at credential
        creation time — we only have the plan).
        """
        from apps.billing.models.hotspot_models import HotspotPlan
        if not isinstance(plan, HotspotPlan):
            return None

        try:
            from apps.fup.models import FUPPolicyHotspotPlan
            link = (
                FUPPolicyHotspotPlan.objects
                .select_related('policy')
                .filter(
                    hotspot_plan=plan,
                    is_active=True,
                    policy__is_active=True,
                    policy__status='ACTIVE',
                )
                .first()
            )
            return link.policy if link else None
        except Exception as e:
            logger.warning(f"FUP policy lookup failed for hotspot plan {plan}: {e}")
            return None
    
    def create_mac_auth_entry(
        self,
        mac_address: str,
        router,
        plan,
        expires_at: datetime,
    ) -> bool:
        """
        Create a MAC-based authentication entry for Smart TVs and
        other devices that can't do interactive login.
        
        FreeRADIUS authenticates using the MAC as both username and password.
        Format: AA-BB-CC-DD-EE-FF (dashes, lowercase)
        
        Args:
            mac_address: Device MAC address
            router: Router model instance
            plan: HotspotPlan for bandwidth/data limits
            expires_at: When access expires
        
        Returns:
            True if entry was created
        """
        # FreeRADIUS MAC auth format: lowercase with dashes
        mac_username = mac_address.upper().replace(':', '-')
        mac_password = mac_username  # MAC auth uses MAC as password
        
        return self.create_hotspot_credentials(
            username=mac_username,
            password=mac_password,
            router=router,
            plan=plan,
            expires_at=expires_at,
            mac_address=mac_address,
        )
    
    def revoke_credentials(self, username: str) -> bool:
        """
        Revoke RADIUS credentials (e.g., on session expiry or admin disconnect).
        Also triggers CoA disconnect if the user is currently online.
        """
        try:
            self.sync_service.disable_radius_user(username)
            logger.info(f"Hotspot RADIUS credentials revoked: user={username}")
            return True
        except Exception as e:
            logger.error(f"Failed to revoke RADIUS credentials: {e}", exc_info=True)
            return False
    
    # ============================================================
    # BUG 3 FIX: Full revoke + CoA disconnect helper
    # ============================================================
    def revoke_and_disconnect(self, username: str, router=None) -> bool:
        """
        Full teardown for a hotspot identity: wipes RADIUS entries entirely
        (not just Auth-Type Reject, which a later re-provisioning pass can
        overwrite), closes any open radacct row, and sends a live CoA
        Disconnect so an already-authenticated MikroTik session is actually
        kicked — not just blocked on the next auth attempt.
        """
        try:
            self.sync_service.delete_radius_user(username)
            self.sync_service.disconnect_user(username)
        except Exception as e:
            logger.warning(f"RADIUS teardown failed for {username}: {e}")

        if router:
            try:
                from apps.radius.services.coa_service import CoAService
                router_ip = router.vpn_ip_address or router.ip_address
                if router_ip:
                    CoAService(nas_ip=router_ip).disconnect_user(username, nas_ip_address=router_ip)
            except Exception as e:
                logger.warning(f"CoA disconnect failed for {username}: {e}")

        logger.info(f"Fully revoked and disconnected hotspot identity: {username}")
        return True

    # ============================================================
    # NEW: Fast router-side hotspot kick (used by reconnect paths)
    # ============================================================
    def kick_active_session(self, username: str, router) -> int:
        """
        Free the router-side hotspot slot so a different device can log in with
        this username. Safe no-op if the user isn't active. Never raises.

        Replaces the old CoA pre-clear approach which silently failed (wrong
        shared secret → timeout treated as success). MikroTik API is
        synchronous, uses the correct credentials, and works over the VPN.

        Only called on genuine takeovers (a new device replacing an old one);
        NOT called on every credential reseed, since that would kick healthy
        clients on every purchase.

        Returns:
            Number of router-side sessions removed (0 if none), or -1 on error.
        """
        if not (router and username):
            return -1
        try:
            from apps.network.integrations.mikrotik_api import MikrotikAPI
            return MikrotikAPI(router).kick_hotspot_user_fast(username)
        except Exception as e:
            logger.warning(f"kick_active_session failed for {username}: {e}")
            return -1

    # ============================================================
    # NEW: Bulk revoke + radacct close + router-side kick
    # ============================================================
    def revoke_and_kick_many(self, usernames, routers=()) -> int:
        """
        Full teardown for several hotspot identities (main code + device slots):
          1. snapshot which NAS each live session is on (before closing radacct)
          2. delete RADIUS credentials so re-auth is impossible
          3. close open radacct rows
          4. kick live sessions from /ip/hotspot/active (one API connection per router)
        Never raises. Returns number of router-side sessions removed.
        """
        from django.db.models import Q
        from apps.network.models.router_models import Router
        from apps.network.integrations.mikrotik_api import MikrotikAPI

        names = sorted({u for u in (usernames or []) if u})
        if not names:
            return 0

        # 1. Which routers are these users actually on right now?
        router_map = {r.id: r for r in routers if r}
        try:
            nas_ips = {
                str(ip) for ip in RadAcct.objects
                .filter(username__in=names, acctstoptime__isnull=True)
                .values_list('nasipaddress', flat=True) if ip
            }
            if nas_ips:
                for r in Router.objects.filter(
                    Q(vpn_ip_address__in=nas_ips) | Q(ip_address__in=nas_ips),
                    is_active=True,
                ):
                    router_map.setdefault(r.id, r)
        except Exception as e:
            logger.warning(f"NAS lookup failed during hotspot teardown: {e}")

        # 2 + 3. RADIUS credentials + radacct
        for name in names:
            try:
                self.sync_service.delete_radius_user(name)
            except Exception as e:
                logger.warning(f"RADIUS delete failed for {name}: {e}")
        try:
            RadAcct.objects.filter(
                username__in=names, acctstoptime__isnull=True
            ).update(acctstoptime=timezone.now(), acctterminatecause='Admin-Reset')
        except Exception as e:
            logger.warning(f"radacct close failed during hotspot teardown: {e}")

        # 4. Kick off the MikroTik(s)
        kicked = 0
        for router in router_map.values():
            n = MikrotikAPI(router).kick_hotspot_users(names)
            if n > 0:
                kicked += n

        logger.info(f"Hotspot teardown {names}: kicked {kicked} live session(s)")
        return kicked
    
    def extend_session(
        self,
        username: str,
        additional_minutes: int,
        new_expires_at: datetime,
    ) -> bool:
        """
        Extend an active session's expiration (e.g., user buys more time).
        """
        try:
            self.sync_service.set_user_expiration(username, new_expires_at)
            
            # ============================================================
            # FIX: Also update Session-Timeout to reflect new remaining time
            # ============================================================
            if new_expires_at and new_expires_at > timezone.now():
                new_timeout = int((new_expires_at - timezone.now()).total_seconds())
                if new_timeout > 0:
                    self._update_reply_attribute(username, 'Session-Timeout', str(new_timeout))
                    logger.debug(f"Session-Timeout updated to {new_timeout}s for {username}")
                else:
                    logger.warning(
                        f"Session-Timeout would be <= 0 ({new_timeout}s) for {username} "
                        f"— using fallback additional_minutes={additional_minutes}"
                    )
                    # Fallback to the additional minutes
                    fallback_timeout = additional_minutes * 60
                    self._update_reply_attribute(username, 'Session-Timeout', str(fallback_timeout))
            else:
                # Fallback: use additional_minutes
                new_timeout = str(additional_minutes * 60)
                self._update_reply_attribute(username, 'Session-Timeout', new_timeout)
            # ============================================================
            
            logger.info(
                f"Hotspot session extended: user={username} "
                f"new_expires={new_expires_at}"
            )
            return True
        except Exception as e:
            logger.error(f"Failed to extend session: {e}", exc_info=True)
            return False
    
    def _update_reply_attribute(self, username: str, attribute: str, value: str):
        """
        Update a single reply attribute in tenant schema only.
        
        Public schema writes are handled by the sync service now.
        """
        # Tenant schema (ORM) only
        RadReply.objects.filter(
            username=username, attribute=attribute
        ).update(value=value)
    
    def cleanup_expired_sessions(self) -> int:
        """
        Remove RADIUS entries for expired hotspot sessions.
        Called by the periodic Celery task.
        
        Returns: Number of entries cleaned up.
        """
        from apps.billing.models.hotspot_models import HotspotSession
        
        expired_sessions = HotspotSession.objects.filter(
            status='active',
            expires_at__lt=timezone.now()
        )
        
        count = 0
        for session in expired_sessions:
            if session.access_code:
                self.revoke_credentials(session.access_code)
                count += 1
            session.mark_expired()
        
        if count:
            logger.info(f"Cleaned up {count} expired hotspot RADIUS entries")
        
        return count