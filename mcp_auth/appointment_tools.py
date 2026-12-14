"""Bounded, read-only scheduling projection. No writes or clinical notes."""
from datetime import date, datetime, time, timedelta, timezone
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.core import signing
from django.db.models import Q
from mcp import types
from rest_framework.exceptions import PermissionDenied

from appointments.querysets import visible_appointment_queryset
from clinics.access import resolve_membership

MAX_DAYS = 31
MAX_LIMIT = 20
CURSOR_SALT = 'dental-mcp-appointments-v1'
CURSOR_MAX_AGE = 900


class AppointmentQueryError(ValueError):
    """An intentionally safe, user-facing validation/authorization message."""


APPOINTMENT_TOOL = types.Tool(
    name='list_appointments', title='List clinic appointments',
    description='Use this to read appointments in an authorized clinic and explicit date range. '
        'First use list_my_clinics to select a permitted clinic. Supply exact YYYY-MM-DD '
        'dates and an explicit IANA timezone such as Africa/Cairo; do not guess a clinic timezone. '
        'Dates include both days and select appointment START times, at most 31 calendar days. '
        'Dentists see only assigned visits; admin/reception see their clinic. '
        'All statuses are included unless filtered. Follow next_cursor with identical filters '
        'when has_more is true; never present a truncated page as the complete schedule. '
        'No clinical notes, contact details, billing or appointment changes are available.',
    inputSchema={
        'type': 'object', 'additionalProperties': False,
        'required': ['clinic_id', 'date_from', 'date_to', 'timezone'],
        'properties': {
            'clinic_id': {'type': 'integer', 'minimum': 1, 'maximum': 9223372036854775807},
            'date_from': {'type': 'string', 'pattern': '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'},
            'date_to': {'type': 'string', 'pattern': '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'},
            'timezone': {'type': 'string', 'minLength': 1, 'maxLength': 64},
            'dentist_id': {'type': 'integer', 'minimum': 1, 'maximum': 9223372036854775807},
            'status': {'type': 'string', 'enum': ['scheduled', 'completed', 'cancelled', 'no_show']},
            'limit': {'type': 'integer', 'minimum': 1, 'maximum': MAX_LIMIT, 'default': 20},
            'cursor': {'type': 'string', 'minLength': 1, 'maxLength': 2048},
        },
    },
    outputSchema={
        'type': 'object', 'additionalProperties': False,
        'required': ['clinic_id', 'timezone', 'date_from', 'date_to', 'appointments', 'has_more', 'next_cursor'],
        'properties': {
            'clinic_id': {'type': 'integer'}, 'timezone': {'type': 'string'},
            'date_from': {'type': 'string'}, 'date_to': {'type': 'string'},
            'has_more': {'type': 'boolean'}, 'next_cursor': {'type': ['string', 'null']},
            'appointments': {'type': 'array', 'maxItems': MAX_LIMIT, 'items': {
                'type': 'object', 'additionalProperties': False,
                'required': ['id', 'date_time', 'duration_minutes', 'status',
                             'is_emergency_overbook', 'patient_name', 'dentist'],
                'properties': {
                    'id': {'type': 'integer'}, 'date_time': {'type': 'string'},
                    'duration_minutes': {'type': 'integer'}, 'status': {'type': 'string'},
                    'is_emergency_overbook': {'type': 'boolean'}, 'patient_name': {'type': 'string'},
                    'dentist': {'type': 'object', 'required': ['id', 'name'], 'additionalProperties': False,
                        'properties': {'id': {'type': 'integer'}, 'name': {'type': 'string'}}},
                },
            }},
        },
    },
    annotations=types.ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                      idempotentHint=True, openWorldHint=False),
    _meta={'securitySchemes': [{'type': 'oauth2', 'scopes': ['clinic:read', 'appointments:read']}]},
)


def _positive_integer(value):
    return type(value) is int and 0 < value <= 9223372036854775807


def _day_boundary(day, zone):
    # A local midnight can be skipped or repeated by a timezone transition.
    # Normalize through UTC: choose the first candidate at/after that wall time.
    wall = datetime.combine(day, time.min)
    candidates = [wall.replace(tzinfo=zone, fold=fold).astimezone(timezone.utc) for fold in (0, 1)]
    return min(value for value in candidates
               if value.astimezone(zone).replace(tzinfo=None) >= wall)


def list_appointments_for(user, arguments):
    allowed = set(APPOINTMENT_TOOL.inputSchema['properties'])
    required = set(APPOINTMENT_TOOL.inputSchema['required'])
    if not isinstance(arguments, dict) or set(arguments) - allowed or not required <= set(arguments):
        raise AppointmentQueryError('Provide clinic_id, exact dates and timezone; unsupported arguments are not allowed.')
    if not _positive_integer(arguments['clinic_id']):
        raise AppointmentQueryError('clinic_id must be a positive integer.')
    dentist_id = arguments.get('dentist_id')
    if dentist_id is not None and not _positive_integer(dentist_id):
        raise AppointmentQueryError('dentist_id must be a positive integer.')
    limit = arguments.get('limit', 20)
    if type(limit) is not int or not 1 <= limit <= MAX_LIMIT:
        raise AppointmentQueryError('limit must be an integer between 1 and 20.')
    status = arguments.get('status')
    if status is not None and status not in ('scheduled', 'completed', 'cancelled', 'no_show'):
        raise AppointmentQueryError('Unsupported appointment status.')
    try:
        for name in ('date_from', 'date_to'):
            if not isinstance(arguments[name], str) or not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', arguments[name]):
                raise ValueError
        first, last = date.fromisoformat(arguments['date_from']), date.fromisoformat(arguments['date_to'])
        if not 0 <= (last - first).days < MAX_DAYS:
            raise ValueError
        zone_name = arguments['timezone']
        if not isinstance(zone_name, str) or not 1 <= len(zone_name) <= 64:
            raise ValueError
        zone = ZoneInfo(zone_name)
        start, end = _day_boundary(first, zone), _day_boundary(last + timedelta(days=1), zone)
    except (ValueError, TypeError, OverflowError, ZoneInfoNotFoundError):
        raise AppointmentQueryError('Use valid YYYY-MM-DD dates (inclusive range at most 31 days) and an IANA timezone.') from None
    try:
        membership = resolve_membership(user, arguments['clinic_id'])
    except PermissionDenied:
        raise AppointmentQueryError('Clinic unavailable or not permitted.') from None
    context = {
        'user_id': user.pk, 'clinic_id': membership.clinic_id, 'role': membership.role,
        'date_from': first.isoformat(), 'date_to': last.isoformat(), 'timezone': zone.key,
        'dentist_id': dentist_id, 'status': status, 'limit': limit,
    }
    queryset = visible_appointment_queryset(membership).filter(date_time__gte=start, date_time__lt=end)
    if dentist_id is not None:
        queryset = queryset.filter(dentist_id=dentist_id)
    if status is not None:
        queryset = queryset.filter(status=status)
    cursor = arguments.get('cursor')
    if cursor is not None:
        try:
            if not isinstance(cursor, str) or not 1 <= len(cursor) <= 2048:
                raise ValueError
            payload = signing.loads(cursor, salt=CURSOR_SALT, max_age=CURSOR_MAX_AGE)
            if payload['context'] != context or not _positive_integer(payload['id']):
                raise ValueError
            after = datetime.fromisoformat(payload['date_time'])
            if after.tzinfo is None:
                raise ValueError
            queryset = queryset.filter(Q(date_time__gt=after) | Q(date_time=after, pk__gt=payload['id']))
        except (signing.BadSignature, KeyError, TypeError, ValueError):
            raise AppointmentQueryError('Invalid, expired or mismatched cursor; restart the query.') from None
    # Project only needed fields and apply LIMIT in SQL. No invoices, contact
    # data, clinical text, total COUNT, or unbounded evaluation is performed.
    rows = list(queryset.order_by('date_time', 'pk').values(
        'id', 'date_time', 'duration_minutes', 'status', 'is_emergency_overbook',
        'patient__full_name', 'dentist_id', 'dentist__first_name', 'dentist__last_name',
    )[:limit + 1])
    has_more = len(rows) > limit
    rows = rows[:limit]
    next_cursor = None
    if has_more:
        next_cursor = signing.dumps({'context': context, 'id': rows[-1]['id'],
            'date_time': rows[-1]['date_time'].isoformat()}, salt=CURSOR_SALT, compress=True)
    return {
        'clinic_id': membership.clinic_id, 'timezone': zone.key,
        'date_from': first.isoformat(), 'date_to': last.isoformat(),
        'appointments': [{
            'id': row['id'], 'date_time': row['date_time'].astimezone(zone).isoformat(),
            'duration_minutes': row['duration_minutes'], 'status': row['status'],
            'is_emergency_overbook': row['is_emergency_overbook'],
            'patient_name': row['patient__full_name'],
            'dentist': {'id': row['dentist_id'], 'name': ' '.join(filter(None, (
                row['dentist__first_name'], row['dentist__last_name'],
            ))) or 'Dentist'},
        } for row in rows],
        'has_more': has_more, 'next_cursor': next_cursor,
    }
