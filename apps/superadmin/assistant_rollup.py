"""Build daily counters without moving tenant content to the public schema."""
import json
from datetime import datetime, time, timedelta

from django.utils import timezone

from apps.ai_assistant.tools.base import all_tools

from apps.core.models import Tenant
from .models import AIUsageDaily
from .perf import run_across_schemas


DAILY_SQL = """
(WITH bounds AS (
    SELECT %s::timestamptz AS start_at, %s::timestamptz AS end_at,
           %s::text[] AS known_tools
),
messages AS (
    SELECT role, conversation_id, model_id, input_tokens, output_tokens,
           unanswered, topic, redaction_hits, fallback_used, model_attempts
    FROM "{schema}".ai_assistant_aimessage, bounds
    WHERE created_at >= start_at AND created_at < end_at
),
tools AS (
    SELECT CASE WHEN tool = ANY(known_tools) THEN tool ELSE 'unknown' END AS tool,
           status, duration_ms, redaction_hits
    FROM "{schema}".ai_assistant_aitoolcall, bounds
    WHERE created_at >= start_at AND created_at < end_at
),
events AS (
    SELECT kind, code, model_attempts FROM "{schema}".ai_assistant_aievent, bounds
    WHERE created_at >= start_at AND created_at < end_at
)
SELECT '{schema}', jsonb_build_object(
    'questions', (SELECT count(*) FROM messages WHERE role = 'user'),
    'turns', (SELECT count(*) FROM messages WHERE role = 'assistant'),
    'conversations', (SELECT count(DISTINCT conversation_id) FROM messages),
    'active_users', (
        SELECT count(DISTINCT c.user_id) FROM messages m
        JOIN "{schema}".ai_assistant_aiconversation c ON c.id = m.conversation_id
        WHERE m.role = 'user'
    ),
    'input_tokens', (SELECT coalesce(sum(input_tokens), 0) FROM messages WHERE role = 'assistant'),
    'output_tokens', (SELECT coalesce(sum(output_tokens), 0) FROM messages WHERE role = 'assistant'),
    'unanswered', (SELECT count(*) FROM messages WHERE role = 'assistant' AND unanswered),
    'classified_turns', (SELECT count(unanswered) FROM messages WHERE role = 'assistant'),
    'fallback_turns', (SELECT count(*) FROM messages WHERE role = 'assistant' AND fallback_used),
    'redaction_hits', (SELECT coalesce(sum(redaction_hits), 0) FROM messages WHERE role = 'assistant')
        + (SELECT coalesce(sum(redaction_hits), 0) FROM tools),
    'ratings', (SELECT jsonb_object_agg(rating, n) FROM (
        SELECT rating, count(*) AS n FROM "{schema}".ai_assistant_aifeedback, bounds
        WHERE created_at >= start_at AND created_at < end_at GROUP BY rating
    ) counts),
    'topics', (SELECT jsonb_object_agg(topic, n) FROM (
        SELECT topic, count(*) AS n FROM messages
        WHERE role = 'assistant' AND topic <> '' GROUP BY topic
    ) counts),
    'models', (SELECT jsonb_object_agg(model_id, jsonb_build_object(
        'turns', n, 'input_tokens', input_tokens, 'output_tokens', output_tokens
    )) FROM (
        SELECT model_id, count(*) AS n, sum(input_tokens) AS input_tokens,
               sum(output_tokens) AS output_tokens
        FROM messages WHERE role = 'assistant' GROUP BY model_id
    ) counts),
    'tools', (SELECT jsonb_object_agg(tool, jsonb_build_object(
        'ok', ok, 'denied', denied, 'error', errors, 'p95_ms', p95_ms
    )) FROM (
        SELECT tool, count(*) FILTER (WHERE status = 'ok') AS ok,
               count(*) FILTER (WHERE status = 'denied') AS denied,
               count(*) FILTER (WHERE status = 'error') AS errors,
               percentile_disc(0.95) WITHIN GROUP (ORDER BY duration_ms) AS p95_ms
        FROM tools GROUP BY tool
    ) counts),
    'events', (SELECT jsonb_agg(jsonb_build_object('kind', kind, 'code', code, 'count', n))
        FROM (SELECT kind, code, count(*) AS n FROM events GROUP BY kind, code) counts),
    'model_attempt_codes', (SELECT jsonb_object_agg(code, n) FROM (
        SELECT attempt->>'code' AS code, count(*) AS n
        FROM (
            SELECT model_attempts FROM messages WHERE role = 'assistant'
            UNION ALL SELECT model_attempts FROM events
        ) sources CROSS JOIN LATERAL jsonb_array_elements(model_attempts) AS attempts(attempt)
        GROUP BY attempt->>'code'
    ) counts)
))
"""


def collect_usage_day(day, tenants):
    """Return one aggregate row per successfully scanned schema."""
    tz = timezone.get_default_timezone()
    start = datetime.combine(day, time.min, tzinfo=tz)
    end = datetime.combine(day + timedelta(days=1), time.min, tzinfo=tz)
    computed_at = timezone.now()
    result = run_across_schemas(DAILY_SQL, list(tenants), (start, end, sorted(all_tools())))
    return [
        AIUsageDaily(
            tenant_id=tenants[schema], date=day,
            metrics=json.loads(metrics) if isinstance(metrics, str) else metrics,
            computed_at=computed_at,
        )
        for schema, metrics in result
    ]


def refresh_usage_day(day, tenants):
    """Upsert successful scans only; a failed tenant scan keeps its previous data."""
    rows = collect_usage_day(day, tenants)
    AIUsageDaily.objects.bulk_create(
        rows, batch_size=200, update_conflicts=True,
        unique_fields=["tenant", "date"], update_fields=["metrics", "computed_at"],
    )
    return len(rows)


def refresh_recent_usage(public_schema):
    tenants = dict(Tenant.objects.exclude(schema_name=public_schema).values_list("schema_name", "pk"))
    today = timezone.localdate(timezone=timezone.get_default_timezone())
    return {
        "tenants": len(tenants),
        "today": refresh_usage_day(today, tenants),
        "yesterday": refresh_usage_day(today - timedelta(days=1), tenants),
    }
