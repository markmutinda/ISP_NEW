"""
Netily Wrapped: yearly "year in review" payload for an ISP (tenant) and for the platform.

Pure helpers (dates, translations, thresholds, archetype, summary, platform sums) take
plain numbers/dicts so they can be tested without a database. The metric functions below
them query the tenant schema and each one is isolated: a failure logs and drops its card.
"""
import logging
import math
from datetime import date, datetime, timedelta
from statistics import median

from django.utils import timezone

logger = logging.getLogger(__name__)

PAYLOAD_VERSION = 1
WELCOME_DAYS = 60
STALE_HOURS = 12
OWNER_DENIED_MESSAGE = "Only the account owner can open Netily Wrapped."
CLOSED_MESSAGE = "Netily Wrapped isn't open yet."

# Human-translation assumptions (plan section 8)
BYTES_PER_MATCH = 3e9          # ~3 GB per 90-minute HD match
BYTES_PER_YOUTUBE_HOUR = 1e9   # ~1 GB per hour at 720p
BYTES_PER_VOICE_NOTE = 1e5     # ~100 KB per one-minute note
MATCH_MIN_BYTES = 1e9
SEATS_PER_MATATU = 14

ARCHETYPES = {
    'night_owl': ("The Night Owl Network", "Your network comes alive when the city sleeps."),
    'hotspot_hustler': ("The Hotspot Hustler", "Coins, codes and connections: you made Wi-Fi a business."),
    'fibre_builder': ("The Fibre Builder", "You're wiring homes, one strand at a time."),
    'community_pillar': ("The Community Pillar", "People don't just use you, they stay."),
    'rocket': ("The Rocket", "Year one, and already flying."),
    'steady_hand': ("The Steady Hand", "Reliable, consistent, always on. The best ISPs are."),
}

SUMMARY_PRIORITY = [
    ('customers', 'New customers', 'new_customers', None),
    ('data', 'Data delivered', 'bytes', 'bytes'),
    ('payments', 'Payments received', 'count', None),
    ('hotspot', 'Hotspot sessions', 'sessions', None),
    ('hours', 'Hours online', 'hours', None),
    ('support', 'Tickets resolved', 'resolved', None),
]


# ───────────────────────── dates / window ─────────────────────────

def wrapped_year(today):
    """Year being wrapped: January still shows last year."""
    return today.year if today.month >= 2 else today.year - 1


def live_window(year):
    return date(year, 12, 1), date(year + 1, 1, 31)


def in_live_window(today, year):
    start, end = live_window(year)
    return start <= today <= end


def period_bounds(year, today):
    """(start_date, end_date, partial). End is min(today, 31 Dec)."""
    last_day = date(year, 12, 31)
    end = min(today, last_day)
    return date(year, 1, 1), end, today <= last_day


def month_windows(start, end):
    """[(first_day, next_first_day)] covering start..end inclusive, month by month."""
    out = []
    cur = date(start.year, start.month, 1)
    while cur <= end:
        nxt = date(cur.year + (cur.month == 12), cur.month % 12 + 1, 1)
        out.append((max(cur, start), min(nxt, end + timedelta(days=1))))
        cur = nxt
    return out


# ───────────────────────── owner ─────────────────────────

def decide_owner(is_superuser, role, user_pk, earliest_admin_pk, user_email, company_email):
    if is_superuser:
        return True
    if role != 'admin':
        return False
    if earliest_admin_pk is not None and user_pk == earliest_admin_pk:
        return True
    return bool(user_email and company_email and user_email.strip().lower() == company_email.strip().lower())


def is_wrapped_owner(user, tenant):
    """Superuser, earliest-joined active admin in this schema, or the admin matching the company email."""
    if not getattr(user, 'is_authenticated', False):
        return False
    if user.is_superuser:
        return True
    if getattr(user, 'role', None) != 'admin':
        return False
    from django.contrib.auth import get_user_model
    earliest = (
        get_user_model().objects.filter(role='admin', is_active=True)
        .order_by('date_joined', 'pk').values_list('pk', flat=True).first()
    )
    company_email = getattr(getattr(tenant, 'company', None), 'email', None)
    return decide_owner(False, user.role, user.pk, earliest, getattr(user, 'email', None), company_email)


# ───────────────────────── pure card logic ─────────────────────────

def data_translations(total_bytes):
    return {
        'bytes': int(total_bytes),
        'matches': int(round(total_bytes / BYTES_PER_MATCH)),
        'youtube_hours': int(round(total_bytes / BYTES_PER_YOUTUBE_HOUR)),
        'voice_notes_millions': round(total_bytes / BYTES_PER_VOICE_NOTE / 1e6, 1),
    }


def matatus_for(new_customers):
    return math.ceil(new_customers / SEATS_PER_MATATU) if 0 < new_customers < 500 else None


def growth_ratio(active_now, active_at_start):
    if active_at_start < 5:
        return None
    g = active_now / active_at_start
    return round(g, 1) if g >= 1.1 else None


def every_minutes(minutes_in_period, count):
    return max(1, round(minutes_in_period / count)) if count else None


def pick_peak_month(month_counts, new_total):
    """month_counts: {'2026-03': 61}. None when fewer than 3 new customers."""
    if new_total < 3 or not month_counts:
        return None, None
    key = max(sorted(month_counts), key=lambda k: month_counts[k])
    return key, month_counts[key]


def median_minutes(values):
    """Median of minute values; None if no data or median is over a day."""
    vals = [v for v in values if v is not None and v >= 0]
    if not vals:
        return None
    m = median(vals)
    return None if m > 1440 else int(round(m))


def top_router_share(bytes_by_router):
    """{name: bytes} -> (name, share_pct) if >= 2 routers with traffic and top share >= 10%."""
    live = {k: v for k, v in bytes_by_router.items() if v and v > 0}
    total = sum(live.values())
    if len(live) < 2 or not total:
        return None
    name = max(sorted(live), key=lambda k: live[k])
    pct = int(round(live[name] * 100 / total))
    return (name, pct) if pct >= 10 else None


def loyalty_eligible(repeat_rate, client_count, oldest_year, year):
    rate_ok = repeat_rate is not None and client_count >= 20 and repeat_rate >= 30
    old_ok = oldest_year is not None and oldest_year < year
    return rate_ok or old_ok


def select_archetype(stats):
    """First match wins. stats keys are optional; missing means the rule can't match."""
    hour = stats.get('peak_hour')
    if hour is not None and (hour >= 21 or hour <= 1):
        return 'night_owl'
    radius_sessions = stats.get('radius_sessions') or 0
    if radius_sessions and (stats.get('hotspot_sessions') or 0) / radius_sessions > 0.70:
        return 'hotspot_hustler'
    start = stats.get('pppoe_at_start') or 0
    if start >= 5 and (stats.get('pppoe_created') or 0) >= 0.5 * start:
        return 'fibre_builder'
    if (stats.get('repeat_rate') or 0) >= 60 and (stats.get('client_count') or 0) >= 20:
        return 'community_pillar'
    if (stats.get('tenant_age_days') if stats.get('tenant_age_days') is not None else 9999) < 365 \
            and (stats.get('total_customers') or 0) >= 100:
        return 'rocket'
    return 'steady_hand'


def archetype_payload(archetype_id):
    title, line = ARCHETYPES[archetype_id]
    return {'id': archetype_id, 'title': title, 'line': line}


def build_highlights(cards, limit=4):
    by_id = {c['id']: c for c in cards}
    out = []
    for cid, label, field, unit in SUMMARY_PRIORITY:
        c = by_id.get(cid)
        if not c or c.get(field) is None:
            continue
        item = {'key': cid, 'label': label, 'value': c[field]}
        if unit:
            item['unit'] = unit
        out.append(item)
        if len(out) == limit:
            break
    return out


def assemble_cards(parts, welcome):
    """parts: {card_id: dict or None}. Orders cards, adds fixed ones and the summary."""
    order = (['tenure', 'customers', 'payments'] if welcome else
             ['tenure', 'customers', 'data', 'hours', 'peak', 'hotspot', 'payments',
              'loyalty', 'router', 'support', 'archetype'])
    cards = [{'id': 'intro'}]
    for cid in order:
        card = parts.get(cid)
        if card is not None:
            cards.append(card)
    cards.append({'id': 'thanks'})
    cards.append({'id': 'summary', 'highlights': build_highlights(cards)})
    return cards


def is_welcome(tenant_age_days):
    return tenant_age_days < WELCOME_DAYS


# ───────────────────────── platform (pure) ─────────────────────────

def aggregate_platform(entries, year, period, generated_at, currency='KES'):
    """
    entries: [{'name', 'city', 'created_year', 'payload'}] one per counted tenant.
    Sums what the per-tenant cards expose (cards under their thresholds contribute nothing).
    """
    def card(p, cid):
        return next((c for c in (p or {}).get('cards', []) if c.get('id') == cid), None)

    total = len(entries)
    new_isps = sum(1 for e in entries if e.get('created_year') == year)
    new_customers = total_customers = 0
    data_bytes = 0
    pay_count = pay_revenue = 0
    hs_sessions = hs_people = 0
    resolved = 0
    peak = None
    growth = []
    towns = {}
    for e in entries:
        p = e.get('payload')
        city = (e.get('city') or '').strip()
        if city:
            towns[city.title()] = towns.get(city.title(), 0) + 1
        c = card(p, 'customers')
        if c:
            new_customers += c.get('new_customers') or 0
            total_customers += c.get('total_active') or 0
            growth.append({'name': e['name'], 'new_customers': c.get('new_customers') or 0, 'growth': c.get('growth')})
        c = card(p, 'data')
        if c:
            data_bytes += c.get('bytes') or 0
        c = card(p, 'payments')
        if c:
            pay_count += c.get('count') or 0
            pay_revenue += c.get('revenue') or 0
        c = card(p, 'hotspot')
        if c:
            hs_sessions += c.get('sessions') or 0
            hs_people += c.get('unique_people') or 0
        c = card(p, 'support')
        if c:
            resolved += c.get('resolved') or 0
        c = card(p, 'peak')
        if c and (peak is None or (c.get('concurrent') or 0) > peak['concurrent']):
            peak = {'concurrent': c['concurrent'], 'at': c.get('at'), 'isp_name': e['name']}

    cards = [{'id': 'intro'}]
    if total:
        cards.append({'id': 'isps', 'total': total, 'new_this_year': new_isps})
    if total_customers or new_customers:
        cards.append({'id': 'people', 'total_customers': total_customers, 'new_customers': new_customers})
    if data_bytes:
        cards.append({'id': 'data', **data_translations(data_bytes)})
    if pay_count:
        cards.append({'id': 'payments', 'count': pay_count, 'revenue': pay_revenue})
    if hs_sessions:
        cards.append({'id': 'hotspot', 'sessions': hs_sessions, 'unique_people': hs_people})
    if peak:
        cards.append({'id': 'peak', **peak})
    if towns:
        top = sorted(towns.items(), key=lambda kv: (-kv[1], kv[0]))[:12]
        cards.append({'id': 'towns', 'towns': [{'name': n, 'isps': c} for n, c in top]})
    growers = sorted((g for g in growth if g['new_customers'] > 0), key=lambda g: -g['new_customers'])[:5]
    if growers:
        cards.append({'id': 'fastest_growing', 'isps': growers})
    if resolved:
        cards.append({'id': 'support', 'resolved': resolved})
    cards.append({'id': 'thanks'})
    return {
        'year': year,
        'generated_at': generated_at,
        'period': period,
        'currency': currency,
        'cards': cards,
    }


# ───────────────────────── DB metrics (tenant schema) ─────────────────────────

def _aware(d):
    return timezone.make_aware(datetime(d.year, d.month, d.day))


def _safe(name, fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except Exception:
        logger.exception("[wrapped] metric %s failed; card dropped", name)
        return None


def _customers_metrics(start_dt, end_dt, start_d, welcome):
    from django.db.models import Count, Q
    from django.db.models.functions import TruncMonth
    from apps.customers.models import Customer

    new_qs = Customer.objects.filter(created_at__gte=start_dt, created_at__lt=end_dt)
    new_total = new_qs.count()
    if new_total < 1:
        return None
    months = {}
    for r in new_qs.annotate(m=TruncMonth('created_at')).values('m').annotate(n=Count('pk')).order_by():
        months[timezone.localtime(r['m']).strftime('%Y-%m')] = r['n']
    total_active = Customer.objects.filter(status='ACTIVE').count()
    at_start = Customer.objects.filter(created_at__lt=start_dt).filter(
        Q(deactivation_date__isnull=True) | Q(deactivation_date__gte=start_d)).count()
    peak_month, peak_count = pick_peak_month(months, new_total)
    return {
        'id': 'customers', 'new_customers': new_total, 'total_active': total_active,
        'growth': growth_ratio(total_active, at_start),
        'peak_month': peak_month, 'peak_month_count': peak_count,
        'matatus': matatus_for(new_total),
    }, total_active


def _radius_totals(start_d, end_d):
    """Month-by-month RadAcct aggregation (keeps each scan on an indexed window)."""
    from django.db.models import Count, Sum
    from apps.radius.models import RadAcct

    total_bytes = seconds = sessions = 0
    by_router = {}
    for first, nxt in month_windows(start_d, end_d):
        qs = RadAcct.objects.filter(acctstarttime__gte=_aware(first), acctstarttime__lt=_aware(nxt))
        rows = qs.values('router_id', 'nasipaddress').annotate(
            i=Sum('acctinputoctets'), o=Sum('acctoutputoctets'),
            t=Sum('acctsessiontime'), n=Count('pk')).order_by()
        for r in rows:
            b = (r['i'] or 0) + (r['o'] or 0)
            total_bytes += b
            seconds += r['t'] or 0
            sessions += r['n']
            key = ('r', r['router_id']) if r['router_id'] else ('ip', str(r['nasipaddress']))
            by_router[key] = by_router.get(key, 0) + b
    return {'bytes': total_bytes, 'seconds': seconds, 'sessions': sessions, 'by_router': by_router}


def _router_names(by_router):
    """Merge bytes by Router name, resolving bare NAS IPs through Router.ip_address."""
    from apps.network.models import Router

    names = {r.pk: r.name for r in Router.objects.all()}
    ip_map = {}
    for r in Router.objects.all():
        for ip in (r.ip_address, getattr(r, 'vpn_ip_address', None)):
            if ip:
                ip_map[str(ip)] = r.name
    out = {}
    for (kind, ref), b in by_router.items():
        name = names.get(ref) if kind == 'r' else ip_map.get(ref)
        if name:
            out[name] = out.get(name, 0) + b
    return out


def _peak_metric(start_d, end_d):
    from django.db.models import Count, Q
    from django.db.models.functions import TruncHour
    from apps.radius.models import RadAcct

    qs = RadAcct.objects.filter(acctstarttime__gte=_aware(start_d),
                                acctstarttime__lt=_aware(end_d + timedelta(days=1)))
    hours = (qs.annotate(h=TruncHour('acctstarttime')).values('h')
             .annotate(n=Count('pk')).order_by('-n')[:24])
    best = None
    for row in hours:
        h = row['h']
        t = h + timedelta(minutes=30)
        n = RadAcct.objects.filter(acctstarttime__lte=t).filter(
            Q(acctstoptime__gte=t) | Q(acctstoptime__isnull=True, acctupdatetime__gte=t)).count()
        if best is None or n > best[0]:
            best = (n, h)
    if not best or best[0] < 5:
        return None
    local = timezone.localtime(best[1])
    return {'id': 'peak', 'at': local.isoformat(), 'concurrent': best[0]}, local.hour


def _hotspot_metric(start_dt, end_dt):
    from django.db.models import Count
    from apps.billing.models.hotspot_models import HotspotSession

    qs = HotspotSession.objects.filter(status__in=('paid', 'active', 'expired'),
                                       created_at__gte=start_dt, created_at__lt=end_dt)
    sessions = qs.count()
    if sessions < 50:
        return None
    clients = qs.exclude(hotspot_client__isnull=True).values('hotspot_client').distinct().count()
    phones = qs.filter(hotspot_client__isnull=True).values('phone_number').distinct().count()
    top = (qs.exclude(plan__isnull=True).values('plan__name', 'plan__price')
           .annotate(n=Count('pk')).order_by('-n').first())
    top_plan = None
    if top:
        price = float(top['plan__price'])
        top_plan = {'name': top['plan__name'], 'price': int(price) if price.is_integer() else price,
                    'count': top['n']}
    return {'id': 'hotspot', 'sessions': sessions, 'unique_people': clients + phones, 'top_plan': top_plan}


def _payments_metric(start_dt, end_dt, minimum):
    from django.db.models import Count, Sum
    from apps.billing.models.payment_models import Payment

    agg = Payment.objects.filter(status='COMPLETED', payment_date__gte=start_dt,
                                 payment_date__lt=end_dt).aggregate(n=Count('pk'), s=Sum('amount'))
    count = agg['n'] or 0
    if count < minimum:
        return None
    minutes = (end_dt - start_dt).total_seconds() / 60
    revenue = float(agg['s'] or 0)
    return {'id': 'payments', 'count': count, 'every_minutes': every_minutes(minutes, count),
            'revenue': int(revenue) if revenue.is_integer() else round(revenue, 2)}


def _loyalty_metric(start_dt, end_dt, year):
    from django.db.models import Min
    from apps.billing.models.hotspot_models import HotspotClient
    from apps.customers.models import Customer

    seen = HotspotClient.objects.filter(last_seen_at__gte=start_dt, last_seen_at__lt=end_dt)
    clients = seen.count()
    repeat = seen.filter(total_sessions__gt=1).count()
    rate = int(round(repeat * 100 / clients)) if clients else None
    oldest = Customer.objects.filter(status='ACTIVE').aggregate(d=Min('activation_date'))['d']
    oldest_year = oldest.year if oldest and oldest.year != year else None
    if not loyalty_eligible(rate, clients, oldest_year, year):
        return None
    return {'id': 'loyalty', 'repeat_rate': rate if clients >= 20 else None,
            'oldest_customer_year': oldest_year}, (rate, clients)


def _support_metric(start_dt, end_dt):
    from apps.support.models import SupportTicket

    qs = SupportTicket.objects.filter(resolved_at__gte=start_dt, resolved_at__lt=end_dt)
    resolved = qs.count()
    if resolved < 20:
        return None
    mins = [(t.first_response_at - t.created_at).total_seconds() / 60
            for t in qs.exclude(first_response_at__isnull=True).only('created_at', 'first_response_at')]
    return {'id': 'support', 'resolved': resolved, 'median_first_response_minutes': median_minutes(mins)}


def _archetype_stats(start_dt, start_d, tenant_age_days, radius_sessions, hotspot_sessions,
                     peak_hour, repeat_info, total_customers):
    from apps.customers.models import ServiceConnection

    pppoe = ServiceConnection.objects.filter(auth_connection_type='PPPOE')
    return {
        'peak_hour': peak_hour,
        'radius_sessions': radius_sessions,
        'hotspot_sessions': hotspot_sessions,
        'pppoe_at_start': pppoe.filter(created_at__lt=start_dt).count(),
        'pppoe_created': pppoe.filter(created_at__gte=start_dt).count(),
        'repeat_rate': repeat_info[0] if repeat_info else None,
        'client_count': repeat_info[1] if repeat_info else 0,
        'tenant_age_days': tenant_age_days,
        'total_customers': total_customers,
    }


def _brand_color():
    from apps.billing.models.hotspot_models import HotspotBranding

    b = HotspotBranding.objects.filter(is_default=True).first()
    return b.primary_color if b and b.primary_color else None


def _logo_url(company):
    logo = getattr(company, 'logo', None)
    return logo.url if logo else None


def compute_wrapped(year, tenant, today=None):
    """Build the PAYLOAD for one ISP. Call inside the tenant schema."""
    today = today or timezone.localdate()
    start_d, end_d, partial = period_bounds(year, today)
    start_dt, end_dt = _aware(start_d), _aware(end_d + timedelta(days=1))
    company = tenant.company
    joined = timezone.localtime(tenant.created_at).date()
    age_at_end = (end_d - joined).days
    welcome = is_welcome(age_at_end)

    parts = {'tenure': {'id': 'tenure', 'days': max(age_at_end, 0), 'joined_on': joined.isoformat(),
                        'first_year': joined.year == year}}
    cust = _safe('customers', _customers_metrics, start_dt, end_dt, start_d, welcome)
    parts['customers'] = cust[0] if cust else None
    parts['payments'] = _safe('payments', _payments_metric, start_dt, end_dt, 1 if welcome else 10)

    archetype = None
    if not welcome:
        radius = _safe('radius', _radius_totals, start_d, end_d)
        if radius:
            if radius['bytes'] >= 1e9:
                parts['data'] = {'id': 'data', **data_translations(radius['bytes'])}
            hours = int(radius['seconds'] / 3600)
            if hours >= 100:
                parts['hours'] = {'id': 'hours', 'hours': hours, 'years': round(hours / 8760, 1)}
            top = _safe('router', lambda: top_router_share(_router_names(radius['by_router'])))
            if top:
                parts['router'] = {'id': 'router', 'name': top[0], 'share_pct': top[1]}
        peak = _safe('peak', _peak_metric, start_d, end_d)
        parts['peak'] = peak[0] if peak else None
        parts['hotspot'] = _safe('hotspot', _hotspot_metric, start_dt, end_dt)
        loyalty = _safe('loyalty', _loyalty_metric, start_dt, end_dt, year)
        parts['loyalty'] = loyalty[0] if loyalty else None
        parts['support'] = _safe('support', _support_metric, start_dt, end_dt)

        stats = _safe('archetype', _archetype_stats, start_dt, start_d, age_at_end,
                      radius['sessions'] if radius else 0,
                      parts['hotspot']['sessions'] if parts.get('hotspot') else 0,
                      peak[1] if peak else None,
                      loyalty[1] if loyalty else None,
                      cust[1] if cust else 0) or {}
        archetype = archetype_payload(select_archetype(stats))
        parts['archetype'] = {'id': 'archetype'}

    return {
        'year': year,
        'edition': 'welcome' if welcome else 'full',
        'generated_at': timezone.localtime().isoformat(),
        'period': {'start': start_d.isoformat(), 'end': end_d.isoformat(), 'partial': partial},
        'currency': getattr(company, 'base_currency', None) or 'KES',
        'isp': {
            'name': company.name,
            'logo_url': _safe('logo', _logo_url, company),
            'brand_color': _safe('brand', _brand_color),
            'joined_on': joined.isoformat(),
            'days_with_netily': max(age_at_end, 0),
            'first_year': joined.year == year,
        },
        'archetype': archetype,
        'cards': assemble_cards(parts, welcome),
    }


# ───────────────────────── storage / orchestration ─────────────────────────

def is_fresh(computed_at, year, now, max_age_hours=STALE_HOURS):
    """Fresh if younger than max age; a row computed after the year ended is the frozen final."""
    if computed_at is None:
        return False
    if timezone.localtime(computed_at).date() > date(year, 12, 31):
        return True
    return (now - computed_at) < timedelta(hours=max_age_hours)


def get_or_compute(year, tenant, max_age_hours=STALE_HOURS, refresh=False):
    from django_tenants.utils import schema_context
    from apps.analytics.models import NetilyWrapped

    with schema_context(tenant.schema_name):
        row = NetilyWrapped.objects.filter(year=year).first()
        now = timezone.now()
        if row and not refresh and is_fresh(row.computed_at, year, now, max_age_hours) and row.payload:
            return row.payload
        payload = compute_wrapped(year, tenant)
        NetilyWrapped.objects.update_or_create(
            year=year, defaults={'payload': payload, 'version': PAYLOAD_VERSION, 'computed_at': now})
        return payload


def counted_tenants():
    from django_tenants.utils import get_tenant_model

    return (get_tenant_model().objects.exclude(schema_name='public')
            .filter(status__in=('trial', 'active', 'suspended')).select_related('company'))


def _stored_payload(year, tenant):
    from django_tenants.utils import schema_context
    from apps.analytics.models import NetilyWrapped

    with schema_context(tenant.schema_name):
        row = NetilyWrapped.objects.filter(year=year).only('payload').first()
        return row.payload if row and row.payload else None


def compute_platform_wrapped(year, refresh=False):
    """
    Public-schema aggregate over every counted tenant, built from the stored per-tenant rows.
    Tenants without a row (or all of them on refresh) are queued to Celery rather than
    computed here: RADIUS aggregation for every ISP would time out a web request.
    """
    from django_tenants.utils import get_public_schema_name, schema_context

    today = timezone.localdate()
    start_d, end_d, partial = period_bounds(year, today)
    entries, to_queue = [], []
    with schema_context(get_public_schema_name()):
        tenants = list(counted_tenants())
    for t in tenants:
        payload = _safe(f'platform:{t.schema_name}', _stored_payload, year, t)
        if refresh or payload is None:
            to_queue.append(str(t.pk))
        entries.append({
            'name': t.company.name, 'city': t.company.city,
            'created_year': timezone.localtime(t.created_at).year, 'payload': payload,
        })
    if to_queue:
        from apps.analytics.tasks import compute_wrapped_tenant
        for i, tenant_id in enumerate(to_queue):
            _safe('platform:queue', compute_wrapped_tenant.apply_async,
                  args=(tenant_id, year), countdown=i * 5)
    result = aggregate_platform(
        entries, year,
        {'start': start_d.isoformat(), 'end': end_d.isoformat(), 'partial': partial},
        timezone.localtime().isoformat())
    result['pending'] = len(to_queue)
    return result


def absolutize_logo(payload, request):
    """Return a copy whose isp.logo_url is absolute when a request is available."""
    if not request or not payload:
        return payload
    logo = (payload.get('isp') or {}).get('logo_url')
    if logo and logo.startswith('/'):
        payload = {**payload, 'isp': {**payload['isp'], 'logo_url': request.build_absolute_uri(logo)}}
    return payload


def wrapped_enabled():
    from django_tenants.utils import get_public_schema_name, schema_context
    from apps.core.models import GlobalSystemSettings

    with schema_context(get_public_schema_name()):
        return bool(GlobalSystemSettings.get_solo().wrapped_enabled)
