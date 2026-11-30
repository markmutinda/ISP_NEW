from django.db import models


class SmartOLTConfig(models.Model):
    """One row per tenant schema. API key is Fernet-encrypted at rest."""
    subdomain = models.CharField(max_length=63)
    api_key_encrypted = models.TextField()
    api_key_hint = models.CharField(max_length=8, blank=True, default='')
    is_active = models.BooleanField(default=True)
    last_verified_at = models.DateTimeField(null=True, blank=True)
    last_error = models.CharField(max_length=255, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'SmartOLT Configuration'
        verbose_name_plural = 'SmartOLT Configurations'

    def __str__(self):
        return f"SmartOLT ({self.subdomain})"