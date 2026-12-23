"""
Tenant-schema storage for the AI assistant.

Everything stored here is the *redacted* form of the data. Raw tool rows and
raw user text containing PII are never persisted. All tables live in the tenant
schema, so ``tenant_purge`` (which drops the schema CASCADE) removes them with
the tenant; no explicit model list needs updating there.
"""
import uuid

from django.conf import settings
from django.db import models


class AIConversation(models.Model):
    SCOPE_TENANT = "tenant"
    # TODO(superadmin): a "superadmin_scope" value is intentionally NOT offered in
    # this release (owner decision). Do not add it without the scope-token design.
    SCOPE_CHOICES = [(SCOPE_TENANT, "Tenant")]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="ai_conversations"
    )
    title = models.CharField(max_length=160, blank=True, default="")
    scope = models.CharField(max_length=20, choices=SCOPE_CHOICES, default=SCOPE_TENANT)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True, db_index=True)

    class Meta:
        ordering = ["-updated_at"]
        indexes = [models.Index(fields=["user", "-updated_at"], name="ai_conv_user_updated_idx")]

    def __str__(self):
        return f"{self.title or 'Conversation'} ({self.id})"


class AIMessage(models.Model):
    ROLE_CHOICES = [("user", "User"), ("assistant", "Assistant")]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    conversation = models.ForeignKey(
        AIConversation, on_delete=models.CASCADE, related_name="messages"
    )
    role = models.CharField(max_length=12, choices=ROLE_CHOICES)
    content = models.TextField()  # redacted
    sources = models.JSONField(default=list, blank=True)
    input_tokens = models.PositiveIntegerField(default=0)
    output_tokens = models.PositiveIntegerField(default=0)
    model_id = models.CharField(max_length=80, blank=True, default="")
    latency_ms = models.PositiveIntegerField(null=True)
    model_ms = models.PositiveIntegerField(null=True)
    model_attempts = models.JSONField(default=list, blank=True)
    fallback_used = models.BooleanField(default=False)
    unanswered = models.BooleanField(null=True)
    topic = models.CharField(max_length=20, blank=True, default="")
    redaction_hits = models.PositiveIntegerField(default=0)
    rounds = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["created_at"]
        indexes = [
            models.Index(fields=["conversation", "created_at"], name="ai_msg_conv_created_idx"),
            models.Index(fields=["role", "created_at"], name="ai_msg_role_created_idx"),
        ]


class AIToolCall(models.Model):
    STATUS_CHOICES = [("ok", "OK"), ("denied", "Denied"), ("error", "Error")]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    conversation = models.ForeignKey(
        AIConversation, on_delete=models.CASCADE, related_name="tool_calls"
    )
    message = models.ForeignKey(
        AIMessage, on_delete=models.SET_NULL, null=True, blank=True, related_name="tool_calls"
    )
    tool = models.CharField(max_length=80)
    args = models.JSONField(default=dict, blank=True)  # scrubbed
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="ok")
    duration_ms = models.PositiveIntegerField(default=0)
    error = models.CharField(max_length=300, blank=True, default="")
    redaction_hits = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at"]
        indexes = [models.Index(fields=["created_at"], name="ai_tool_created_idx")]


class AIEvent(models.Model):
    kind = models.CharField(max_length=24)
    code = models.CharField(max_length=40)
    model_attempts = models.JSONField(default=list, blank=True)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)


class AIInsightDismissal(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="ai_insight_dismissals"
    )
    insight_id = models.CharField(max_length=160)
    until = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "insight_id"], name="uniq_ai_dismissal_user_insight")
        ]
        indexes = [models.Index(fields=["user", "until"], name="ai_dismiss_user_until_idx")]


class AIFeedback(models.Model):
    RATING_CHOICES = [("up", "Up"), ("down", "Down")]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    message = models.ForeignKey(AIMessage, on_delete=models.CASCADE, related_name="feedback")
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="ai_feedback"
    )
    rating = models.CharField(max_length=4, choices=RATING_CHOICES)
    reason = models.CharField(max_length=300, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["message", "user"], name="uniq_ai_feedback_message_user")
        ]
