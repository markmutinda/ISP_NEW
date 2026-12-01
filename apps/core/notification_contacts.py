"""Pure helpers for tenant notification contacts (no database access)."""
import re

from django.core.exceptions import ValidationError
from django.core.validators import validate_email

MAX_PER_KIND = 5
KINDS = ('phone', 'email')

_KE_MOBILE = re.compile(r'254[17]\d{8}')


def normalize_phone(value):
    """Return a Kenyan mobile number as 2547XXXXXXXX / 2541XXXXXXXX, or None."""
    raw = str(value or '').strip()
    if not raw or not re.fullmatch(r'\+?[\d\s()-]+', raw):
        return None
    digits = re.sub(r'\D', '', raw)
    if digits.startswith('0') and len(digits) == 10:
        digits = '254' + digits[1:]
    elif len(digits) == 9 and digits[0] in '17':
        digits = '254' + digits
    return digits if _KE_MOBILE.fullmatch(digits) else None


def normalize_email(value):
    """Return a lowercased valid email, or None."""
    email = str(value or '').strip().lower()
    if not email or len(email) > 254:
        return None
    try:
        validate_email(email)
    except ValidationError:
        return None
    return email


def normalize_value(kind, value):
    if kind == 'phone':
        return normalize_phone(value)
    if kind == 'email':
        return normalize_email(value)
    return None


def validate_contact(kind, raw_value, existing_values=(), exclude_value=None):
    """
    Validate one contact. `existing_values` are already-stored normalised values
    of the same kind for the tenant; `exclude_value` is the contact's own value
    when editing. Returns (normalised_value, error_message).
    """
    if kind not in KINDS:
        return None, 'Contact type must be "phone" or "email".'
    value = normalize_value(kind, raw_value)
    if value is None:
        if kind == 'phone':
            return None, 'Enter a valid Kenyan mobile number, e.g. 0712 345 678, 0112 345 678 or +254 712 345 678.'
        return None, 'Enter a valid email address, e.g. accounts@yourisp.co.ke.'
    others = [v for v in existing_values if v != exclude_value]
    if value in others:
        return None, 'This %s is already in your notification contacts.' % ('number' if kind == 'phone' else 'email')
    if exclude_value is None and len(others) >= MAX_PER_KIND:
        label = 'phone numbers' if kind == 'phone' else 'email addresses'
        return None, f'You can add up to {MAX_PER_KIND} {label}. Remove one to add another.'
    return value, None


def dedupe_values(kind, values):
    """Normalise and de-duplicate while preserving order; invalid values are dropped."""
    seen, out = set(), []
    for raw in values:
        value = normalize_value(kind, raw)
        if value and value not in seen:
            seen.add(value)
            out.append(value)
    return out


def merge_extra_recipients(owner_recipients, contacts):
    """
    Append extra contacts to the owner recipient list.

    `contacts` is an iterable of (kind, value) with already-selected flags.
    Phones are returned in '+254...' form to match the owner recipient shape.
    Anything equal to an address the owner already receives is skipped, and
    each destination appears once. Owner entries are never modified or removed.
    """
    recipients = list(owner_recipients)
    seen_phones = {normalize_phone(r.get('phone_number')) for r in recipients if r.get('phone_number')}
    seen_emails = {normalize_email(r.get('email')) for r in recipients if r.get('email')}
    for kind, value in contacts:
        if kind == 'phone':
            phone = normalize_phone(value)
            if phone and phone not in seen_phones:
                seen_phones.add(phone)
                recipients.append({'id': None, 'email': '', 'phone_number': '+' + phone,
                                   'first_name': '', 'last_name': '', 'is_extra_contact': True})
        elif kind == 'email':
            email = normalize_email(value)
            if email and email not in seen_emails:
                seen_emails.add(email)
                recipients.append({'id': None, 'email': email, 'phone_number': None,
                                   'first_name': '', 'last_name': '', 'is_extra_contact': True})
    return recipients
