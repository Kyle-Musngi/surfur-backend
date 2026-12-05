from rest_framework.exceptions import ValidationError
from apps.core.services import log_audit_event


def moderate_shelter(request, shelter, action, reason, reference=''):
    """Shared non-destructive suspension/restoration semantics for admin workflows."""
    if not reason.strip():
        raise ValidationError('An administrative reason is required.')
    if action == 'suspend':
        shelter.verification_status = 'suspended'
        shelter.is_public = False
    elif action == 'reactivate':
        if shelter.is_archived:
            raise ValidationError('Restore archived shelter records through Shelter Management first.')
        shelter.verification_status = 'verified'
        shelter.is_active = True
        shelter.is_public = True
    else:
        raise ValidationError('Unsupported moderation action.')
    shelter.save()
    log_audit_event(request, f'shelter_{action}', 'Shelter', shelter.pk,
        {'reason': reason, 'complaint_reference': reference, 'verification_status': shelter.verification_status})

    if not reference:
        from django.contrib.auth import get_user_model
        from django.db.models import Q
        from apps.notifications.models import Notification
        recipients = get_user_model().objects.filter(Q(administered_shelters=shelter) | Q(owned_shelters=shelter), role='shelter_admin').distinct()
        for user in recipients:
            Notification.objects.create(user=user, notification_type='system', title='Shelter status updated',
                message='The Platform Administrator updated your shelter status. Contact the administrator for clarification.',
                related_resource_type='shelter', related_resource_id=str(shelter.pk))
