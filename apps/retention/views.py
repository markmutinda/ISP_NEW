from datetime import datetime, time, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.mail import send_mail
from django.db import transaction
from django.db.models import Count, DateField, F, Max, Q, Sum
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.db.models.functions import Coalesce, TruncDate, TruncMonth
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from apps.core.permissions import IsAdminOrStaff

from apps.customers.models import Customer, ServiceConnection
from apps.billing.models.payment_models import Payment
from apps.billing.models.subscription_models import Subscription
from apps.billing.models.hotspot_models import HotspotClient, HotspotSession
from apps.radius.models import CustomerRadiusCredentials
from apps.messaging.models import SMSMessage
from apps.messaging.services.gateway_dispatcher import GatewayDispatcher
from .models import ChaseItem, RetentionActivity, RetentionCampaign, RetentionPlaybook


def _member(c, now, cred, payments, renewals_count, lifetime, paid_subscription=None):
    services = c.services.all()  # prefetched by dataset()
    service = next((s for s in services if s.status == 'ACTIVE'), None) or next(iter(services), None)
    expiry = paid_subscription['expires_at'] if paid_subscription else (cred.expiration_date if cred else None)
    expiry_days = (expiry.date() - now.date()).days if expiry else 3650
    paid = [p for p in payments if p.status == 'COMPLETED']
    last = paid[0] if paid else None
    tenure = max(0, (now.date() - (c.activation_date or c.created_at.date())).days // 30)
    late_count = sum(1 for p in payments if p.status in ('FAILED', 'CANCELLED') and p.payment_date >= now-timedelta(days=90))
    risk = min(95, max(5, (45 if expiry_days < 0 else 20 if expiry_days <= 3 else 0) + min(late_count*12, 36) + (15 if c.status != 'ACTIVE' else 0)))
    loyalty = max(5, min(98, 35 + min(tenure*3, 45) + (15 if len(paid) >= 3 else 0)))
    monthly = Decimal(str(service.monthly_price if service else 0))
    plan = service.plan if service else None
    segments = []
    if expiry_days < 0: segments.append('expired')
    elif expiry_days <= 7: segments.append('expiring')
    if paid_subscription and 0 <= expiry_days <= 7: segments.append('at_risk')
    if tenure < 1: segments.append('new')
    factors = [{'label': f'{tenure} months with us', 'delta': min(tenure*3, 30)},
               {'label': 'Expiry overdue' if expiry_days < 0 else f'Expires in {expiry_days} days', 'delta': -30 if expiry_days < 0 else -10 if expiry_days <= 3 else 5}]
    return {
        'id': str(c.pk), 'name': c.user.get_full_name() or getattr(c.user, 'phone_number', '') or c.customer_code,
        'phone': getattr(c.user, 'phone_number', '') or c.alternative_phone,
        'email': c.user.email or '', 'town': c.location or '',
        'planName': plan.name if plan else 'No plan', 'planCycle': 'mo',
        'planPrice': float(monthly), 'monthlyValue': float(monthly),
        'lifetimeValue': float(lifetime), 'kind': service.auth_connection_type.title() if service else 'Internet',
        'expiryDays': expiry_days, 'lastPaymentDaysAgo': max(0, (now.date()-last.payment_date.date()).days) if last else None,
        'lastPaymentAmount': float(last.amount) if last else 0, 'tenureMonths': tenure,
        'renewalsCount': renewals_count,
        'stat': 0, 'statTrendPct': 0, 'churnRisk': risk, 'loyalty': loyalty,
        'tags': [c.status.title()], 'segments': segments,
        'payments': [{'daysAgo': max(0, (now.date()-p.payment_date.date()).days), 'amount': float(p.amount), 'method': p.payment_method.name if p.payment_method else 'Payment', 'status': 'paid'} for p in paid[:6]],
        'factors': factors,
    }


def _retention_period_stats(now):
    """Build 30/90-day KPIs from immutable paid-subscription history."""
    today = timezone.localdate(now)
    history_start = today - timedelta(days=180)
    history_start_at = timezone.make_aware(datetime.combine(history_start, time.min), timezone.get_current_timezone())
    paid_subscriptions = Subscription.objects.filter(payment__status='COMPLETED')
    fields = ('customer_id', 'id', 'started_at', 'expires_at',
              'service_connection__monthly_price', 'plan__base_price')

    # One prior record per customer seeds the state; subsequent renewals are
    # read only for the bounded 180-day reporting window.
    prior = paid_subscriptions.filter(started_at__lt=history_start_at).order_by(
        'customer_id', '-started_at', '-id',
    ).distinct('customer_id').values(*fields)
    recent = paid_subscriptions.filter(
        started_at__gte=history_start_at, started_at__lte=now,
    ).order_by('customer_id', 'started_at', 'id').values(*fields)

    state = {row['customer_id']: row for row in prior}
    events = {}
    for row in recent:
        events.setdefault(row['customer_id'], []).append(row)
    event_offsets = {customer_id: 0 for customer_id in events}

    snapshot_dates = {today, today - timedelta(days=7)}
    period_dates = {}
    for days in (30, 90):
        start = today - timedelta(days=days)
        previous_start = today - timedelta(days=days * 2)
        previous_end = start
        spark_dates = [start + timedelta(days=round(i * days / 6)) for i in range(7)]
        period_dates[days] = (start, previous_start, previous_end, spark_dates)
        snapshot_dates.update(spark_dates)
        snapshot_dates.update((start, previous_start, previous_end))

    baselines = {}
    retention_points = {days: {} for days in (30, 90)}
    expired_points = {days: {} for days in (30, 90)}
    risk_points = {days: {} for days in (30, 90)}
    risk_values = {}
    expired_values = {}
    retained_counts = {}
    previous_retained_counts = {}
    expired_counts = {}
    previous_expired_counts = {}
    current_state = {}
    for as_of in sorted(snapshot_dates):
        for customer_id, customer_events in events.items():
            offset = event_offsets[customer_id]
            while offset < len(customer_events) and timezone.localdate(customer_events[offset]['started_at']) <= as_of:
                state[customer_id] = customer_events[offset]
                offset += 1
            event_offsets[customer_id] = offset

        active_ids = set()
        risk_value = Decimal('0')
        risk_count = 0
        expired_at_point = {}
        expired_value_at_point = {}
        for customer_id, row in state.items():
            expiry = timezone.localdate(row['expires_at']) if row['expires_at'] else None
            monthly_value = row['service_connection__monthly_price'] or row['plan__base_price'] or Decimal('0')
            if expiry is None or expiry >= as_of:
                active_ids.add(customer_id)
                if expiry is not None and 0 <= (expiry - as_of).days <= 7:
                    risk_count += 1
                    risk_value += monthly_value
            for days in (30, 90):
                start, previous_start, previous_end, spark_dates = period_dates[days]
                if start <= as_of and expiry is not None and start <= expiry < as_of:
                    expired_at_point[days] = expired_at_point.get(days, 0) + 1
                    expired_value_at_point[days] = expired_value_at_point.get(days, Decimal('0')) + monthly_value
                if previous_start <= as_of and expiry is not None and previous_start <= expiry < as_of:
                    # Count the previous comparison window only at its end.
                    if as_of == previous_end:
                        previous_expired_counts[days] = previous_expired_counts.get(days, 0) + 1
        for days in (30, 90):
            start, previous_start, previous_end, spark_dates = period_dates[days]
            if as_of in spark_dates:
                risk_points[days][as_of] = risk_count
                expired_points[days][as_of] = expired_at_point.get(days, 0)
            if as_of == start:
                baselines[(days, 'current')] = active_ids.copy()
            if as_of == previous_start:
                baselines[(days, 'previous')] = active_ids.copy()
            if as_of in spark_dates and (days, 'current') in baselines:
                retention_points[days][as_of] = len(baselines[(days, 'current')] & active_ids)
            if as_of == today:
                retained_counts[days] = len(baselines.get((days, 'current'), set()) & active_ids)
                expired_counts[days] = expired_at_point.get(days, 0)
                expired_values[days] = expired_value_at_point.get(days, Decimal('0'))
                risk_values[days] = risk_value
                current_state = state.copy()
            if as_of == previous_end:
                previous_retained_counts[days] = len(baselines.get((days, 'previous'), set()) & active_ids)
            if as_of == today - timedelta(days=7):
                risk_points[days][as_of] = risk_count

    stats = {}
    for days in (30, 90):
        start, previous_start, previous_end, spark_dates = period_dates[days]
        baseline_ids = baselines.get((days, 'current'), set())
        previous_baseline = baselines.get((days, 'previous'), set())
        retention_rate = (retained_counts.get(days, 0) * 100 / len(baseline_ids)) if baseline_ids else 0
        previous_retention = (previous_retained_counts.get(days, 0) * 100 / len(previous_baseline)) if previous_baseline else 0
        retention_spark = [
            round(retention_points[days].get(point, 0) * 100 / len(baseline_ids), 1) if baseline_ids else 0
            for point in spark_dates
        ]
        risk_spark = [risk_points[days].get(point, 0) for point in spark_dates]
        expired_spark = [expired_points[days].get(point, 0) for point in spark_dates]
        current_risk = risk_points[days].get(today, 0)
        risk_week_ago = risk_points[days].get(today - timedelta(days=7), 0)

        stats[days] = {
            'retentionRate': round(retention_rate, 1),
            'retentionDelta': round(retention_rate - previous_retention, 1),
            'atRisk': current_risk,
            'atRiskDelta': current_risk - risk_week_ago,
            'atRiskValue': float(risk_values.get(days, Decimal('0'))),
            'expired': expired_counts.get(days, 0),
            'expiredDelta': expired_counts.get(days, 0) - previous_expired_counts.get(days, 0),
            'expiredValue': float(expired_values.get(days, Decimal('0'))),
            'sparkRetention': retention_spark,
            'sparkAtRisk': risk_spark,
            'sparkExpired': expired_spark,
        }
    return stats, current_state


def _chase_json(row):
    return {'id': str(row.pk), 'memberId': str(row.customer_id), 'status': row.status, 'goal': row.goal,
            'ownerId': str(row.owner_id or ''), 'due': row.due.isoformat() if row.due else '', 'note': row.note,
            'value': float(row.value), 'lastTouchAt': int(row.last_touch_at.timestamp()*1000) if row.last_touch_at else None,
            'log': row.log}


def _campaign_json(row, now):
    return {'id': str(row.pk), 'name': row.name, 'segmentId': row.segment_id, 'channel': row.channel,
            'offer': row.offer, 'status': row.status, 'sent': row.sent, 'responded': row.responded,
            'renewed': row.renewed, 'recovered': row.recovered, 'cost': float(row.cost),
            'startedDaysAgo': (now.date()-row.created_at.date()).days if row.created_at <= now else -max(1,(row.created_at.date()-now.date()).days)}


@api_view(['GET'])
@permission_classes([IsAuthenticated, IsAdminOrStaff])
def dataset(request):
    now = timezone.now()
    customers = list(Customer.objects.select_related('user').prefetch_related('services__plan').filter(status__in=['ACTIVE','SUSPENDED','INACTIVE']).order_by('-id')[:5000])
    customer_ids = [c.pk for c in customers]
    credentials = {x.customer_id:x for x in CustomerRadiusCredentials.objects.filter(customer_id__in=customer_ids).only('customer_id','expiration_date')}
    payment_map = {}
    for p in Payment.objects.filter(customer_id__in=customer_ids, payment_date__gte=now-timedelta(days=365)).select_related('payment_method').only('id','customer_id','status','payment_date','amount','payment_method__name').order_by('-payment_date'):
        bucket = payment_map.setdefault(p.customer_id, [])
        if len(bucket) < 12: bucket.append(p)
    renewals = Subscription.objects.filter(
        payment__status='COMPLETED',
    ).annotate(
        joined_on=Coalesce(
            'customer__activation_date',
            TruncDate('customer__created_at'),
            output_field=DateField(),
        ),
    ).filter(
        payment__payment_date__date__gt=F('joined_on'),
    ).order_by()
    renewals_map = dict(
        renewals.filter(customer_id__in=customer_ids)
        .values('customer_id')
        .annotate(n=Count('payment_id', distinct=True))
        .values_list('customer_id', 'n')
    )
    period_stats, current_paid_subscriptions = _retention_period_stats(now)
    lifetime_map = dict(
        Payment.objects.filter(customer_id__in=customer_ids, status='COMPLETED')
        .order_by()
        .values('customer_id')
        .annotate(total=Sum('amount'))
        .values_list('customer_id', 'total')
    )

    month_start = timezone.localtime(now).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    renewed_ids = {
        str(pk) for pk in renewals.filter(payment__payment_date__gte=month_start)
        .values_list('customer_id', flat=True).distinct()
    }
    members = [
        _member(c, now, credentials.get(c.pk), payment_map.get(c.pk, []),
                renewals_map.get(c.pk, 0), lifetime_map.get(c.pk) or 0,
                current_paid_subscriptions.get(c.pk))
        for c in customers
    ]

    top = sorted(
        (m for m in members if m['renewalsCount'] > 0),
        key=lambda m: (m['renewalsCount'], m['lifetimeValue']), reverse=True,
    )[:20]
    for member in top:
        member['segments'].append('top')

    high_value = sorted(
        (m for m in members if m['monthlyValue'] > 0),
        key=lambda m: (m['monthlyValue'], m['lifetimeValue']), reverse=True,
    )[:20]
    for member in high_value:
        member['segments'].append('high_value')

    for member in members:
        if member['id'] in renewed_ids:
            member['segments'].append('winbacks')
    ids = [m['id'] for m in members]
    chase = [_chase_json(x) for x in ChaseItem.objects.filter(customer_id__in=ids).select_related('owner').order_by('-created_at')[:1000]]
    activity = [{'id': str(a.pk), 'memberId': str(a.customer_id), 'kind': a.kind, 'text': a.text,
                 'at': int(a.created_at.timestamp()*1000), 'by': a.actor.get_full_name() if a.actor else 'System'}
                for a in RetentionActivity.objects.filter(customer_id__in=ids).select_related('actor').order_by('-created_at')[:500]]
    campaigns = [_campaign_json(x, now) for x in RetentionCampaign.objects.order_by('-created_at')[:100]]
    defaults = [('expiry_reminders','Expiry reminders'),('at_risk_checkin','At risk check-ins'),('loyalty_thanks','Loyalty thank-you'),('new_customer_checkin','New customer check-in'),('winback_followup','Win-back follow-up')]
    saved = {x.key:x for x in RetentionPlaybook.objects.all()}
    playbooks = [{'id':key,'name':label,'description':label,'icon':'calendar','enabled':saved[key].enabled if key in saved else True,
                  'lastRun':saved[key].last_run_at.isoformat() if key in saved and saved[key].last_run_at else '', 'stat':''} for key,label in defaults]
    months = []
    year, month = month_start.year, month_start.month
    for _ in range(6):
        months.append((year, month))
        year, month = (year, month - 1) if month > 1 else (year - 1, 12)
    months.reverse()
    since = month_start.replace(year=months[0][0], month=months[0][1])
    renewal_payment_ids = renewals.values('payment_id')
    monthly_rows = {}
    for row in (
        Payment.objects.filter(pk__in=renewal_payment_ids, payment_date__gte=since)
        .order_by()
        .annotate(month=TruncMonth('payment_date'))
        .values('month')
        .annotate(customers=Count('customer_id', distinct=True), revenue=Sum('amount'))
    ):
        local_month = timezone.localtime(row['month'])
        monthly_rows[(local_month.year, local_month.month)] = row

    monthly_counts = [monthly_rows.get(key, {}).get('customers', 0) for key in months]
    recovered = float(monthly_rows.get(months[-1], {}).get('revenue') or 0)
    for days in (30, 90):
        period_stats[days].update({
            'winbacks': monthly_counts[-1],
            'winbacksDelta': monthly_counts[-1] - monthly_counts[-2],
            'recovered': recovered,
            'sparkWinbacks': monthly_counts,
            'sparkChase': [0] * 7,
        })
    return Response({'members':members,'chase':chase,'campaigns':campaigns,'playbooks':playbooks,'activity':activity,'periodStats':period_stats,
                     'staff':[{'id':str(u.pk),'name':u.get_full_name() or u.phone_number} for u in get_user_model().objects.filter(is_active=True,role__in=['admin','staff','technician','accountant','support']).only('id','first_name','last_name','phone_number')[:100]]})


@api_view(['GET'])
@permission_classes([IsAuthenticated, IsAdminOrStaff])
def hotspot_dataset(request):
    """Return a bounded, tenant-local overview of hotspot customer activity."""
    now = timezone.now()
    successful = Q(sessions__status__in=('paid', 'active', 'expired'))
    clients = (
        HotspotClient.objects
        .annotate(
            paid_sessions=Count('sessions', filter=successful, distinct=True),
            active_sessions=Count('sessions', filter=Q(sessions__status='active', sessions__expires_at__gt=now), distinct=True),
            hotspot_spend=Sum('sessions__amount', filter=successful),
            last_purchase=Max('sessions__created_at', filter=successful),
            latest_expiry=Max('sessions__expires_at', filter=successful),
        )
        .filter(paid_sessions__gt=0)
        .order_by('-last_seen_at', '-pk')
    )
    search = request.query_params.get('q', '').strip()[:100]
    if search:
        clients = clients.filter(
            Q(canonical_phone__icontains=search)
            | Q(email__icontains=search)
            | Q(canonical_username__icontains=search)
        )
    total = clients.count()
    all_customers = HotspotClient.objects.filter(sessions__status__in=('paid', 'active', 'expired')).distinct().count()
    active_customers = HotspotClient.objects.filter(
        sessions__status='active', sessions__expires_at__gt=now,
    ).distinct().count()
    recent_customers = HotspotClient.objects.filter(
        sessions__status__in=('paid', 'active', 'expired'),
        sessions__created_at__gte=now - timedelta(days=30),
    ).distinct().count()
    revenue = HotspotSession.objects.filter(status__in=('paid', 'active', 'expired')).aggregate(total=Sum('amount'))['total']
    try:
        page = max(int(request.query_params.get('page', 1)), 1)
        page_size = min(max(int(request.query_params.get('limit', 100)), 1), 200)
    except (TypeError, ValueError):
        return Response({'detail': 'page and limit must be integers.'}, status=400)
    page = min(page, max(1, (total + page_size - 1) // page_size))
    rows = clients[(page - 1) * page_size:page * page_size]
    results = [{
        'id': str(client.pk),
        'name': client.canonical_phone or client.email or client.canonical_username or 'Anonymous hotspot user',
        'phone': client.canonical_phone or '',
        'email': client.email or '',
        'username': client.canonical_username or '',
        'sessions': client.paid_sessions,
        'activeSessions': client.active_sessions,
        'spend': float(client.hotspot_spend or 0),
        'lastSeen': client.last_seen_at.isoformat() if client.last_seen_at else None,
        'lastPurchase': client.last_purchase.isoformat() if client.last_purchase else None,
        'latestExpiry': client.latest_expiry.isoformat() if client.latest_expiry else None,
    } for client in rows]
    return Response({
        'summary': {'customers': all_customers, 'activeCustomers': active_customers,
                    'purchases30d': recent_customers, 'revenue': float(revenue or 0)},
        'results': results, 'page': page, 'pageSize': page_size, 'total': total,
    })


@api_view(['POST'])
@permission_classes([IsAuthenticated, IsAdminOrStaff])
def chase_collection(request):
    ids = request.data.get('memberIds', [])
    if not isinstance(ids,list) or not ids or len(ids)>500: return Response({'detail':'memberIds must contain 1–500 customer IDs.'},status=400)
    due_raw = request.data.get('due') or ''
    due = parse_date(due_raw) if isinstance(due_raw, str) and due_raw else None
    if due_raw and due is None:
        return Response({'detail':'due must be a valid date in YYYY-MM-DD format.'},status=400)
    customers = {str(c.pk):c for c in Customer.objects.filter(pk__in=ids)}
    created=[]; skipped=0
    with transaction.atomic():
        for cid in ids:
            c=customers.get(str(cid))
            if not c: skipped+=1; continue
            if ChaseItem.objects.filter(customer=c,status__in=['todo','contacted','promised']).exists(): skipped+=1; continue
            row=ChaseItem.objects.create(customer=c, status='todo', goal=str(request.data.get('goal','Renewal'))[:80],
                owner_id=request.data.get('ownerId') or None, due=due,
                note=str(request.data.get('note',''))[:5000], value=getattr(c.services.order_by('-created_at').first(),'monthly_price',0) or 0)
            RetentionActivity.objects.create(customer=c,kind='chase',text='Added to retention chase list',actor=request.user)
            created.append(_chase_json(row))
    return Response({'added':len(created),'skipped':skipped,'items':created},status=status.HTTP_201_CREATED)


@api_view(['PATCH','DELETE'])
@permission_classes([IsAuthenticated, IsAdminOrStaff])
def chase_detail(request,pk):
    try: row=ChaseItem.objects.select_related('customer').get(pk=pk)
    except ChaseItem.DoesNotExist: return Response(status=404)
    if request.method=='DELETE': row.delete(); return Response(status=204)
    if 'status' in request.data:
        if request.data['status'] not in dict(ChaseItem.STATUS_CHOICES): return Response({'detail':'Invalid status.'},status=400)
        row.status=request.data['status']
        row.last_touch_at=timezone.now()
        row.log=[*row.log,{'at':int(row.last_touch_at.timestamp()*1000),'text':f"Moved to {row.status}",'by':request.user.get_full_name() or request.user.phone_number}]
    if 'note' in request.data:
        text=str(request.data['note']).strip()
        if not text or len(text)>2000:return Response({'detail':'Note is required and must be under 2000 characters.'},status=400)
        row.last_touch_at=timezone.now(); row.log=[*row.log,{'at':int(row.last_touch_at.timestamp()*1000),'text':text,'by':request.user.get_full_name() or request.user.phone_number}]
        RetentionActivity.objects.create(customer=row.customer,kind='note',text=text[:500],actor=request.user)
    row.save(); return Response(_chase_json(row))


@api_view(['POST'])
@permission_classes([IsAuthenticated, IsAdminOrStaff])
def activity_collection(request):
    ids=request.data.get('memberIds',[]); kind=request.data.get('kind'); text=str(request.data.get('text','')).strip()
    if kind not in dict(RetentionActivity.KINDS) or not text or len(text)>500 or not isinstance(ids,list) or len(ids)>500:return Response({'detail':'Invalid activity payload.'},status=400)
    customers=Customer.objects.filter(pk__in=ids)
    created=RetentionActivity.objects.bulk_create([RetentionActivity(customer=c,kind=kind,text=text,actor=request.user) for c in customers],batch_size=500)
    return Response({'created':len(created)},status=201)


@api_view(['POST'])
@permission_classes([IsAuthenticated, IsAdminOrStaff])
def gift_collection(request):
    ids=request.data.get('memberIds',[]); gift_id=request.data.get('giftId'); amount=request.data.get('amount')
    if not isinstance(ids,list) or not ids or len(ids)>500 or gift_id not in {'free_days','discount_pct','discount_kes'}:
        return Response({'detail':'Invalid gift payload.'},status=400)
    try: amount=Decimal(str(amount))
    except Exception: return Response({'detail':'Gift amount must be numeric.'},status=400)
    limits={'free_days':(1,30),'discount_pct':(1,50),'discount_kes':(1,2000)}
    low,high=limits[gift_id]
    if amount != amount.to_integral_value() or amount < low or amount > high:return Response({'detail':f'Amount must be between {low} and {high}.'},status=400)
    customers=list(Customer.objects.filter(pk__in=ids).prefetch_related('services').select_related('user'))
    creds={x.customer_id:x for x in CustomerRadiusCredentials.objects.filter(customer_id__in=[c.pk for c in customers])}
    changed=0
    with transaction.atomic():
        for c in customers:
            if gift_id=='free_days':
                cred=creds.get(c.pk)
                if not cred or not cred.expiration_date:continue
                cred.expiration_date=max(cred.expiration_date,timezone.now())+timedelta(days=int(amount))
                cred.save(update_fields=['expiration_date']); phrase=f'{int(amount)} free service days applied'
            else:
                service=c.services.order_by('-created_at').first()
                credit=(service.monthly_price*amount/100) if gift_id=='discount_pct' and service else amount if gift_id=='discount_kes' else Decimal('0')
                if credit <= 0:continue
                c.prepaid_credit=Decimal(c.prepaid_credit or 0)+credit
                c.save(update_fields=['prepaid_credit','updated_at'])
                phrase=f'KES {credit:.2f} prepaid credit applied'
            RetentionActivity.objects.create(customer=c,kind='gift',text=f'{phrase}. {str(request.data.get("note",""))[:350]}'.strip(),actor=request.user)
            changed+=1
    return Response({'count':changed,'skipped':len(ids)-changed},status=200)


@api_view(['POST'])
@permission_classes([IsAuthenticated, IsAdminOrStaff])
def message_collection(request):
    channel=request.data.get('channel'); messages=request.data.get('messages')
    if channel not in ('sms','email') or not isinstance(messages,list) or not messages or len(messages)>100:
        return Response({'detail':'Send at most 100 personalized messages per request.'},status=400)
    ids=[str(m.get('memberId','')) for m in messages if isinstance(m,dict)]
    customers={str(c.pk):c for c in Customer.objects.filter(pk__in=ids).select_related('user').only('id','receive_sms','receive_email','receive_promotions','user__first_name','user__last_name','user__phone_number','user__email')}
    try: dispatcher=GatewayDispatcher() if channel=='sms' else None
    except ValueError as exc:return Response({'detail':str(exc)},status=400)
    sent=0; failed=0; cost=Decimal('0'); sent_ids=[]
    for item in messages:
        if not isinstance(item,dict): failed+=1; continue
        customer=customers.get(str(item.get('memberId',''))); body=str(item.get('body','')).strip()
        if not customer or not body or len(body)>3000 or not customer.receive_promotions or (channel=='sms' and not customer.receive_sms) or (channel=='email' and not customer.receive_email):
            failed+=1; continue
        if channel=='sms':
            phone=customer.user.phone_number
            record=SMSMessage.objects.create(recipient=phone[:20],recipient_name=customer.user.get_full_name()[:120],customer=customer,message=body,status='pending',type='bulk')
            try: result=dispatcher.send_sms(to=phone,message=body)
            except Exception as exc: result={'success':False,'error':str(exc)}
            if not result.get('success'):
                record.mark_failed(str(result.get('error','Send failed'))[:500]); failed+=1; continue
            record.provider=dispatcher.config.provider; record.mark_sent(result.get('provider_id',''),Decimal(str(result.get('cost','0'))))
            cost+=record.cost
        else:
            try: delivered=send_mail(str(request.data.get('subject',''))[:200],body,'', [customer.user.email], fail_silently=False)
            except Exception: delivered=0
            if not delivered: failed+=1; continue
        RetentionActivity.objects.create(customer=customer,kind=channel,text=f'Retention {channel.upper()} sent: {body[:450]}',actor=request.user)
        sent+=1; sent_ids.append(str(customer.pk))
    return Response({'count':sent,'failed':failed,'cost':float(cost),'sentMemberIds':sent_ids},status=200)


@api_view(['POST'])
@permission_classes([IsAuthenticated, IsAdminOrStaff])
def campaign_collection(request):
    d=request.data
    try:
        row=RetentionCampaign.objects.create(name=str(d['name'])[:160],segment_id=str(d['segmentId'])[:40],channel=d['channel'],
            offer=str(d.get('offer',''))[:160],body=str(d.get('body',''))[:10000],status='scheduled' if d.get('scheduleAt') else 'running',
            scheduled_at=timezone.datetime.fromtimestamp(int(d['scheduleAt'])/1000,tz=timezone.get_current_timezone()) if d.get('scheduleAt') else None,
            audience=max(0,int(d.get('audience',0))),sent=0 if d.get('scheduleAt') else max(0,int(d.get('audience',0))),
            cost=Decimal(str(d.get('cost',0))),created_by=request.user)
    except (KeyError,ValueError,TypeError,ArithmeticError): return Response({'detail':'Invalid campaign payload.'},status=400)
    return Response(_campaign_json(row,timezone.now()),status=201)


@api_view(['PATCH'])
@permission_classes([IsAuthenticated, IsAdminOrStaff])
def playbook_detail(request,key):
    if key not in {'expiry_reminders','at_risk_checkin','loyalty_thanks','new_customer_checkin','winback_followup'}:return Response(status=404)
    if not isinstance(request.data.get('enabled'),bool):return Response({'detail':'enabled must be boolean.'},status=400)
    row,_=RetentionPlaybook.objects.update_or_create(key=key,defaults={'enabled':request.data['enabled']})
    return Response({'id':row.key,'enabled':row.enabled})
