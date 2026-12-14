"""Agent-executed writes, durable deduplication and in-chat risk challenges."""
import hashlib
import json
import uuid
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.core import signing
from django.core.serializers.json import DjangoJSONEncoder
from django.db import connection, transaction
from django.utils import timezone
from mcp import types
from oauth2_provider.models import get_access_token_model
from rest_framework.exceptions import PermissionDenied, ValidationError

from appointments.models import Appointment
from appointments.querysets import visible_appointment_queryset
from appointments.serializers import AppointmentSerializer
from appointments.services import lock_appointment_invoice, save_scheduled_appointment
from clinics.access import resolve_membership
from clinics.models import ClinicMembership
from patients.models import PatientProfile
from patients.serializers import PatientSerializer
from patients.services import lock_patient_creation
from .appointment_tools import AppointmentQueryError
from .models import ClinicAction
from .read_tools import ID
from .billing_writes import OPERATIONS as BILLING_OPERATIONS, validate_billing, billing_warning, save_billing

REQUEST_ID = {'type': 'string', 'minLength': 36, 'maxLength': 36,
              'description': 'A fresh UUID per intended action. Reuse it unchanged when retrying.'}
TEXT = lambda size, minimum=0: {'type': 'string', 'minLength': minimum, 'maxLength': size}
CONTACT = {'full_name': TEXT(120, 1), 'phone': TEXT(30), 'email': TEXT(254)}
WHEN = {'date_time': TEXT(40, 20), 'timezone': TEXT(64, 1)}
DURATION = {'type': 'integer', 'minimum': 5, 'maximum': 480}
EMERGENCY = {'is_emergency_overbook': {'type': 'boolean', 'default': False},
             'emergency_reason': TEXT(500)}
BILLING_FIELDS = {'appointment_id': ID, 'amount': TEXT(13, 1),
                  'currency': {'type': 'string', 'enum': ['USD', 'EGP'], 'maxLength': 3},
                  'payment_method': TEXT(20, 1)}
INVOICE_TARGET = {'appointment_id': ID, 'currency': BILLING_FIELDS['currency']}
CHARGE_FIELDS = {'description': TEXT(255, 1), 'procedure_code': TEXT(50),
                 'quantity': TEXT(9, 1), 'unit_price': TEXT(13, 1)}


def draft_tool(name, scope, description, fields, required, destructive=False):
    return types.Tool(name=name, title=name.replace('_', ' ').title(),
        description=description + ' Executes directly when valid, authorized and without a risk flag. '
            'If confirmation_required is returned, explain the warning and exact proposed change, '
            'ask the user in this conversation, and call confirm_clinic_action only after they agree. '
            'Never ask the user to enter the clinic app to approve. Never claim success unless status is applied. '
            'Use a fresh request_id UUID for a new intended action; reuse it only for an exact retry. '
            'Use explicit record IDs from read tools, not guessed identities.',
        inputSchema={'type': 'object', 'additionalProperties': False,
            'properties': {'clinic_id': ID, 'request_id': REQUEST_ID, **fields},
            'required': ['clinic_id', 'request_id', *required]},
        annotations=types.ToolAnnotations(readOnlyHint=False, destructiveHint=destructive,
            idempotentHint=True, openWorldHint=False),
        _meta={'securitySchemes': [{'type': 'oauth2', 'scopes': ['clinic:read', scope]}]})


WRITE_TOOLS = [
    draft_tool('create_patient', 'patients:write',
        'Create a new patient name and optional phone/email. Admin/reception only. '
        'Search existing patients first; no medical history can be submitted.', CONTACT, ['full_name']),
    draft_tool('update_patient_contact', 'patients:write',
        'Change an existing patient name, phone or email. Omitted fields stay unchanged. '
        'An empty phone/email clears it. All three clinic staff roles may edit contacts, as in REST.',
        {'patient_id': ID, **CONTACT}, ['patient_id'], True),
    draft_tool('book_appointment', 'appointments:write',
        'Book a scheduled visit. Admin/reception only. date_time must include an explicit UTC '
        'offset matching the supplied IANA timezone. Duration is 5-480 minutes. '
        'Emergency overbooking must be explicitly requested with a reason; never infer it from a conflict.',
        {'patient_id': ID, 'dentist_id': ID, **WHEN, 'duration_minutes': DURATION, **EMERGENCY},
        ['patient_id', 'dentist_id', 'date_time', 'timezone', 'duration_minutes']),
    draft_tool('reschedule_appointment', 'appointments:write',
        'Set a new time/duration for a scheduled appointment. Admin/reception only. '
        'Cannot change patient or dentist. Requires an explicit offset matching the IANA timezone. '
        'Existing emergency flag is preserved; emergency bypass cannot be added by rescheduling.',
        {'appointment_id': ID, **WHEN, 'duration_minutes': DURATION},
        ['appointment_id', 'date_time', 'timezone', 'duration_minutes'], True),
    draft_tool('cancel_appointment', 'appointments:write',
        'Cancel a scheduled visit. This does not delete the visit, invoice or ledger. '
        'Dentists may cancel their own assigned visits only.',
        {'appointment_id': ID}, ['appointment_id'], True),
    draft_tool('record_payment', 'billing:write',
        'Record a payment the clinic has already received; never charge a customer. '
        'Use the invoice currency and a decimal string amount. Admin/reception only.',
        BILLING_FIELDS, list(BILLING_FIELDS)),
    draft_tool('record_refund', 'billing:write',
        'Record a refund already issued outside the app; never transfer money. '
        'Always requires in-chat agreement. Admin/reception only.',
        BILLING_FIELDS, list(BILLING_FIELDS), True),
    draft_tool('add_invoice_item', 'billing:write',
        'Add one invoice charge. Admin/reception only. Use the actual invoice currency, a decimal '
        'quantity and the price per unit, not the total. Matching charges require confirmation.',
        {**INVOICE_TARGET, **CHARGE_FIELDS},
        ['appointment_id', 'currency', 'description', 'quantity', 'unit_price']),
    draft_tool('update_invoice_item', 'billing:write',
        'Correct one charge before any payment or refund has been recorded. Admin/reception only. '
        'Omitted fields stay unchanged. Read invoice items first to resolve the exact item ID.',
        {**INVOICE_TARGET, 'item_id': ID, **CHARGE_FIELDS},
        ['appointment_id', 'currency', 'item_id'], True),
    draft_tool('remove_invoice_item', 'billing:write',
        'Remove one charge before any payment or refund has been recorded. Admin/reception only. '
        'Read invoice items first to identify the exact charge. Always requires in-chat agreement.',
        {**INVOICE_TARGET, 'item_id': ID},
        ['appointment_id', 'currency', 'item_id'], True),
]
WRITE_BY_NAME = {tool.name: tool for tool in WRITE_TOOLS}
WRITE_SCOPES = {name: tool.model_dump(by_alias=True)['_meta']['securitySchemes'][0]['scopes'][-1]
                for name, tool in WRITE_BY_NAME.items()}
ACTION_STATUS_TOOL = types.Tool(name='get_action_status', title='Get action status',
    description='Read the signed-in user\'s own action status for this OAuth client. '
        'Only applied means the clinic change was committed. Pending/expired/rejected/failed do not. '
        'Do not invent success or automatically create another action after an unknown outcome.',
    inputSchema={'type': 'object', 'additionalProperties': False,
        'properties': {'action_id': TEXT(36, 36)}, 'required': ['action_id']},
    annotations=types.ToolAnnotations(readOnlyHint=True, destructiveHint=False,
        idempotentHint=True, openWorldHint=False),
    _meta={'securitySchemes': [{'type': 'oauth2', 'scopes': ['clinic:read']}]})


CONFIRM_ACTION_TOOL = types.Tool(name='confirm_clinic_action', title='Confirm flagged clinic action',
    description='Execute an exact flagged action ONLY after explaining the warning and receiving '
        'the user\'s explicit agreement in this conversation. Never silently confirm. '
        'Pass the action_id and confirmation_token returned by the original tool. '
        'No clinic webpage is needed. Does not bypass validation or permissions. '
        'Repeated confirmation returns the committed outcome without applying twice.',
    inputSchema={'type': 'object', 'additionalProperties': False,
        'properties': {'action_id': TEXT(36, 36), 'confirmation_token': TEXT(2048, 1)},
        'required': ['action_id', 'confirmation_token']},
    annotations=types.ToolAnnotations(readOnlyHint=False, destructiveHint=True,
        idempotentHint=True, openWorldHint=False),
    _meta={'securitySchemes': [
        {'type': 'oauth2', 'scopes': ['clinic:read', 'patients:write']},
        {'type': 'oauth2', 'scopes': ['clinic:read', 'appointments:write']},
        {'type': 'oauth2', 'scopes': ['clinic:read', 'billing:write']}]})


def available_write_tools():
    return WRITE_TOOLS


def validate_arguments(name, arguments):
    schema = WRITE_BY_NAME[name].inputSchema
    if (not isinstance(arguments, dict) or set(arguments) - set(schema['properties'])
            or not set(schema['required']) <= set(arguments)):
        raise AppointmentQueryError('Missing required arguments or unsupported fields.')
    for field, value in arguments.items():
        rule = schema['properties'][field]
        kind = rule['type']
        if kind == 'integer':
            valid = type(value) is int and rule['minimum'] <= value <= rule['maximum']
        elif kind == 'boolean':
            valid = type(value) is bool
        else:
            valid = isinstance(value, str) and rule.get('minLength', 0) <= len(value) <= rule['maxLength']
        if not valid:
            raise AppointmentQueryError('Invalid field type or length: ' + field)
    try:
        request_id = uuid.UUID(arguments['request_id'])
        if str(request_id) != arguments['request_id'].lower():
            raise ValueError
    except (ValueError, TypeError, AttributeError):
        raise AppointmentQueryError('request_id must be a canonical UUID.') from None
    payload = {k: v for k, v in arguments.items() if k not in {'clinic_id', 'request_id'}}
    if name == 'update_patient_contact' and not set(payload) - {'patient_id'}:
        raise AppointmentQueryError('Provide at least one contact field to change.')
    if 'date_time' in payload:
        try:
            value = datetime.fromisoformat(payload['date_time'])
            zone = ZoneInfo(payload['timezone'])
            actual = value.astimezone(zone)
            if (value.tzinfo is None or value.utcoffset() != actual.utcoffset()
                    or value.replace(tzinfo=None) != actual.replace(tzinfo=None)):
                raise ValueError
        except (ValueError, TypeError, OverflowError, ZoneInfoNotFoundError):
            raise AppointmentQueryError('Use an offset-aware date_time that matches the IANA timezone (including DST).') from None
        payload['date_time'] = actual.isoformat()
    return request_id, payload


def grant_for(user, grant_id, scope, *, lock=False):
    queryset = get_access_token_model().objects
    if lock:
        queryset = queryset.select_for_update()
    grant = queryset.filter(pk=grant_id, user_id=user.pk, expires__gt=timezone.now()).first()
    if (grant is None or grant.expires <= timezone.now()
            or grant.resource != [settings.CHATGPT_MCP_RESOURCE]
            or not {'clinic:read', scope} <= set(grant.scope.split())):
        raise AppointmentQueryError('Authorization expired or revoked. Link again and prepare a new action.')
    return grant


def version_for(instance):
    fields = (['full_name', 'phone', 'email', 'updated_at'] if isinstance(instance, PatientProfile)
        else ['patient_id', 'dentist_id', 'date_time', 'duration_minutes', 'status',
              'is_emergency_overbook', 'emergency_reason', 'updated_at'])
    value = {key: getattr(instance, key) for key in fields}
    return hashlib.sha256(json.dumps(value, sort_keys=True, cls=DjangoJSONEncoder).encode()).hexdigest()


def serializer_for(user, membership, operation, payload, *, lock=False):
    if operation in {'create_patient', 'book_appointment', 'reschedule_appointment'}:
        if membership.role not in {'admin', 'receptionist'}:
            raise AppointmentQueryError('Your clinic role does not permit this action.')
    elif membership.role not in {'admin', 'receptionist', 'dentist'}:
        raise AppointmentQueryError('Your clinic role does not permit this action.')
    request = SimpleNamespace(user=user, clinic_membership=membership,
        method='POST' if operation in {'create_patient', 'book_appointment'} else 'PATCH')
    instance = None
    if operation in {'create_patient', 'update_patient_contact'}:
        if operation == 'update_patient_contact':
            queryset = PatientProfile.objects.filter(clinic_id=membership.clinic_id)
            if lock:
                queryset = queryset.select_for_update()
            instance = queryset.filter(pk=payload['patient_id']).first()
            if instance is None:
                raise AppointmentQueryError('Patient unavailable or not permitted.')
        data = {key: value for key, value in payload.items() if key in CONTACT}
        serializer = PatientSerializer(instance=instance, data=data,
            partial=instance is not None, context={'request': request})
    else:
        if operation != 'book_appointment':
            # Re-resolve role-dependent visibility, never trust draft IDs alone.
            queryset = visible_appointment_queryset(membership)
            # The shared scheduling service locks dentists before appointments.
            # Do not take the appointment lock here and invert that order.
            instance = queryset.filter(pk=payload['appointment_id']).first()
            if instance is None:
                raise AppointmentQueryError('Appointment unavailable or not permitted.')
            if instance.status != 'scheduled':
                raise AppointmentQueryError('Only scheduled appointments can be rescheduled or cancelled.')
        if operation == 'cancel_appointment':
            data = {'status': 'cancelled'}
        else:
            data = {key: value for key, value in payload.items()
                    if key not in {'patient_id', 'dentist_id', 'appointment_id', 'timezone'}}
            if operation == 'book_appointment':
                data.update(patient=payload['patient_id'], dentist=payload['dentist_id'])
        serializer = AppointmentSerializer(instance=instance, data=data,
            partial=instance is not None, context={'request': request})
    try:
        serializer.is_valid(raise_exception=True)
    except ValidationError as error:
        # Serializer messages for these allowlisted fields are intentional input
        # errors. Never expose arbitrary DB/backend exception strings.
        raise AppointmentQueryError('Change is invalid: ' + str(error.detail)) from None
    return serializer, version_for(instance) if instance else ''


def action_result(action):
    status = action.status
    if status == 'pending' and action.expires_at <= timezone.now():
        status = 'expired'
    elif status == 'pending':
        status = 'confirmation_required'
    result = {'action_id': str(action.pk), 'clinic_id': action.clinic_id,
              'operation': action.operation, 'status': status, 'result': action.result}
    if status == 'confirmation_required':
        result.update(proposed_change=action.payload, expires_at=action.expires_at.isoformat(),
            confirmation_token=signing.dumps({'id': str(action.pk), 'user': action.user_id,
                'application': action.application_id, 'payload': hashlib.sha256(
                    json.dumps(action.payload, sort_keys=True).encode()).hexdigest()}, salt='mcp-action-confirm-v1'),
            instruction='NOT saved. Explain the warning and proposed change; ask for agreement in this conversation. '
                'Only then call confirm_clinic_action. Do not silently confirm.')
    return result


def bound_database_waits():
    """Limit individual SQL statements and lock waits in this MCP transaction."""
    if connection.vendor == 'postgresql':
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT set_config('lock_timeout', %s, true), "
                "set_config('statement_timeout', %s, true)",
                ['2s', '5s'],
            )


def prepare_action(user, grant_id, operation, arguments):
    if not settings.CHATGPT_MCP_WRITES_ENABLED:
        raise AppointmentQueryError('MCP writes are disabled.')
    request_id, payload = validate_arguments(operation, arguments)
    try:
        membership = resolve_membership(user, arguments['clinic_id'])
    except PermissionDenied:
        raise AppointmentQueryError('Clinic unavailable or not permitted.') from None
    with transaction.atomic():
        bound_database_waits()
        # Serialize duplicate preparations, even when they arrive on different
        # workers. The unique constraint is a second line of defense.
        ClinicMembership.objects.select_for_update().get(pk=membership.pk)
        membership = resolve_membership(user, membership.clinic_id)
        grant = grant_for(user, grant_id, WRITE_SCOPES[operation], lock=True)
        existing = ClinicAction.objects.filter(user=user, clinic=membership.clinic, request_id=request_id).first()
        if existing:
            if (existing.operation != operation or existing.payload != payload
                    or existing.application_id != grant.application_id):
                raise AppointmentQueryError('request_id was already used for a different action.')
            return action_result(existing)
        if ClinicAction.objects.filter(user=user, clinic=membership.clinic, status='pending',
                expires_at__gt=timezone.now()).count() >= 20:
            raise AppointmentQueryError('Too many pending actions. Approve/reject them or wait for expiry.')
        if operation == 'create_patient':
            lock_patient_creation(membership.clinic_id)
        if operation in BILLING_OPERATIONS:
            billing_serializer, invoice, version = validate_billing(membership, operation, payload)
            warning = billing_warning(operation, invoice, billing_serializer)
        else:
            serializer, version = serializer_for(user, membership, operation, payload,
                lock=operation == 'update_patient_contact')
        if operation == 'cancel_appointment':
            # Serialize the risk decision with payment/refund insertion, which
            # uses the same invoice lock in REST. A new ledger entry must not
            # silently turn a normal cancellation into a financial-risk action.
            try:
                lock_appointment_invoice(payload['appointment_id'], membership.clinic_id)
            except ValidationError:
                raise AppointmentQueryError('Appointment invoice unavailable; review it before cancelling.') from None
        action = ClinicAction.objects.create(user=user, clinic=membership.clinic,
            application_id=grant.application_id, grant_id=grant.pk, request_id=request_id,
            operation=operation, payload=payload, target_version=version,
            expires_at=min(grant.expires, timezone.now() + timedelta(minutes=5)))
        if operation not in BILLING_OPERATIONS:
            warning = confirmation_reason(membership, operation, payload, serializer=serializer)
        if warning:
            action.result = {'warning': warning}
        else:
            # The connected agent has delegated write authority. Persist the
            # business mutation and idempotent outcome in the SAME transaction.
            try:
                action.result = apply_action(action, user)
            except ActionExpired:
                return action_result(action)
            except (PermissionDenied, ValidationError):
                raise AppointmentQueryError('Change not saved. Permissions or scheduling data changed; review before retrying.') from None
            action.status = 'applied'
            action.decided_at = timezone.now()
        action.save(update_fields=['result', 'status', 'decided_at'])
        return action_result(action)


def get_action_status(user, grant_id, arguments):
    try:
        if not isinstance(arguments, dict) or set(arguments) != {'action_id'}:
            raise ValueError
        action_id = uuid.UUID(arguments['action_id'])
    except (ValueError, TypeError, AttributeError):
        raise AppointmentQueryError('Provide one valid action_id UUID.') from None
    grant = grant_for(user, grant_id, 'clinic:read')
    action = ClinicAction.objects.filter(pk=action_id, user=user, application_id=grant.application_id).first()
    if not action:
        raise AppointmentQueryError('Action unavailable or not permitted.')
    try:
        resolve_membership(user, action.clinic_id)
    except PermissionDenied:
        raise AppointmentQueryError('Action unavailable or not permitted.') from None
    result = action_result(action)
    if WRITE_SCOPES[action.operation] not in grant.scope.split():
        # Base clinic-read consent is not patient-contact or schedule consent.
        # Status may be inspected, but the old action payload/result may not.
        for key in ('proposed_change', 'confirmation_token', 'instruction'):
            result.pop(key, None)
        result['result'] = {}
    return result


class ActionExpired(Exception):
    """The proposed change expired before the write began."""


def require_current_action(action, grant):
    now = timezone.now()
    if action.expires_at <= now:
        raise ActionExpired
    if grant.expires <= now:
        raise AppointmentQueryError('Authorization expired. Link again and prepare a new action.')


def apply_action(action, user, grant_id=None):
    """Execute the allowlisted operation inside the action's transaction."""
    membership = resolve_membership(user, action.clinic_id)
    ClinicMembership.objects.select_for_update().get(pk=membership.pk)
    membership = resolve_membership(user, action.clinic_id)
    grant = grant_for(user, grant_id or action.grant_id, WRITE_SCOPES[action.operation], lock=True)
    if action.operation == 'create_patient':
        lock_patient_creation(membership.clinic_id)
    if action.operation in BILLING_OPERATIONS:
        serializer, invoice, version = validate_billing(membership, action.operation, action.payload)
        if version != action.target_version:
            raise AppointmentQueryError('Invoice changed since the proposal. Review the ledger before submitting a new request.')
        require_current_action(action, grant)
        return save_billing(action.operation, serializer, invoice, user)
    serializer, version = serializer_for(user, membership, action.operation, action.payload, lock=True)
    if version != action.target_version:
        raise AppointmentQueryError('Record changed since preparation. Prepare a new action after reviewing it.')
    if action.operation in {'create_patient', 'update_patient_contact'}:
        require_current_action(action, grant)
        instance = serializer.save(clinic=membership.clinic)
        return {'patient_id': instance.pk}
    # This service rechecks all serializer rules after locking the dentist and
    # current appointment. A version precondition is checked under that lock too.
    instance = save_scheduled_appointment(serializer, user=user, clinic=membership.clinic,
        expected_version=action.target_version or None, version_function=version_for,
        before_save=lambda: require_current_action(action, grant))
    return {'appointment_id': instance.pk, 'status': instance.status,
            'date_time': instance.date_time.isoformat(), 'duration_minutes': instance.duration_minutes}


def confirmation_reason(membership, operation, payload, *, serializer):
    """Concrete risk rules, not a model-supplied confidence/confirmed boolean."""
    if operation == 'create_patient':
        from django.db.models import Q
        matches = Q(full_name__iexact=payload['full_name'].strip())
        if payload.get('phone'):
            matches |= Q(phone=payload['phone'].strip())
        if payload.get('email'):
            matches |= Q(email__iexact=payload['email'].strip())
        if PatientProfile.objects.filter(matches, clinic_id=membership.clinic_id).exists():
            return 'A patient with matching name or contact details already exists. Check for duplicates.'
    if operation == 'update_patient_contact':
        patient = serializer.instance
        changes = serializer.validated_data
        if ((patient.phone or patient.email) and not changes.get('phone', patient.phone)
                and not changes.get('email', patient.email)):
            return 'This request clears all existing phone/email contact details.'
    if operation == 'book_appointment' and payload.get('is_emergency_overbook'):
        return 'Emergency overbooking bypasses the normal appointment conflict rule.'
    if operation == 'reschedule_appointment' and Appointment.objects.filter(
            pk=payload['appointment_id'], is_emergency_overbook=True).exists():
        return 'This appointment uses emergency conflict bypass; verify the new time.'
    if operation == 'cancel_appointment' and Appointment.objects.filter(
            pk=payload['appointment_id'], invoice__transactions__isnull=False).exists():
        return 'This appointment has payment/refund history. Cancellation does not refund or delete its ledger.'
    return ''


def confirm_action(user, grant_id, arguments):
    if not settings.CHATGPT_MCP_WRITES_ENABLED:
        raise AppointmentQueryError('MCP writes are disabled.')
    try:
        if not isinstance(arguments, dict) or set(arguments) != {'action_id', 'confirmation_token'}:
            raise ValueError
        action_id = uuid.UUID(arguments['action_id'])
        token = arguments['confirmation_token']
        if not isinstance(token, str) or not 1 <= len(token) <= 2048:
            raise ValueError
        decoded = signing.loads(token, salt='mcp-action-confirm-v1', max_age=300)
    except (ValueError, TypeError, AttributeError, signing.BadSignature):
        raise AppointmentQueryError('Invalid or expired action confirmation.') from None
    with transaction.atomic():
        bound_database_waits()
        action = ClinicAction.objects.select_for_update().filter(pk=action_id, user=user).first()
        if action is None:
            raise AppointmentQueryError('Action unavailable or not permitted.')
        grant = grant_for(user, grant_id, WRITE_SCOPES[action.operation])
        expected = {'id': str(action.pk), 'user': user.pk, 'application': grant.application_id,
            'payload': hashlib.sha256(json.dumps(action.payload, sort_keys=True).encode()).hexdigest()}
        if decoded != expected or action.application_id != grant.application_id:
            raise AppointmentQueryError('Action unavailable or not permitted.')
        try:
            resolve_membership(user, action.clinic_id)
        except PermissionDenied:
            raise AppointmentQueryError('Action unavailable or not permitted.') from None
        if action.status != 'pending' or action.expires_at <= timezone.now():
            return action_result(action)
        try:
            action.result = apply_action(action, user, grant_id=grant_id)
        except ActionExpired:
            return action_result(action)
        except (PermissionDenied, ValidationError):
            raise AppointmentQueryError('Change not saved. Permissions or scheduling data changed; review before retrying.') from None
        action.status = 'applied'
        action.decided_at = timezone.now()
        action.save(update_fields=['result', 'status', 'decided_at'])
        return action_result(action)
