"""Centralized complaint workflow extending ConversationReport; no general chat access."""
import hashlib
import json
from datetime import timedelta
from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models import Q, Count
from django.http import FileResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers, permissions
from rest_framework.exceptions import PermissionDenied, Throttled
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response
from rest_framework.views import APIView
from apps.core.services import log_audit_event
from apps.notifications.models import Notification
from apps.shelters.models import Shelter
from apps.pets.models import Pet
from apps.adoptions.models import AdoptionInquiry
from .models import ConversationReport, ComplaintEvent, ComplaintEvidence, ConversationBlock, Conversation
from .serializers import validate_messaging_attachments

User = get_user_model()
CATEGORIES = [
    'Animal abuse or neglect', 'Fraud or suspicious activity', 'False or misleading animal information',
    'Harassment or inappropriate communication', 'Suspicious adoption fees', 'Inappropriate adoption process',
    'Unsafe shelter conditions', 'Privacy or personal information concerns', 'Discrimination or unfair treatment',
    'Other concerns', 'Harassment', 'Threats', 'Spam', 'Inappropriate content', 'Privacy violations',
    'Abusive language', 'Suspicious adoption requests', 'Abusive conduct', 'Spam or solicitation', 'Suspicious activity',
]
TRANSITIONS = {
    'submitted': {'pending_review', 'under_investigation', 'awaiting_information', 'dismissed'},
    'pending_review': {'under_investigation', 'awaiting_information', 'dismissed'},
    'under_investigation': {'awaiting_information', 'resolved', 'dismissed'},
    'awaiting_information': {'under_investigation', 'resolved', 'dismissed'},
    'withdrawn': {'under_investigation'}, 'resolved': {'under_investigation'}, 'dismissed': {'under_investigation'},
}


def is_admin(user):
    return user.is_active and user.role == 'platform_admin'


def is_subject(user, report):
    if report.target == 'user':
        return report.reported_user_id == user.id
    return bool(report.shelter_id and user.role == 'shelter_admin' and (
        report.shelter.owner_id == user.id or report.shelter.administrators.filter(pk=user.pk).exists()))


def reports_for(user):
    qs = ConversationReport.objects.select_related('reporter', 'shelter', 'reported_user', 'related_pet', 'related_inquiry')
    if is_admin(user):
        return qs
    own = Q(reporter=user)
    shared = Q(shared_at__isnull=False)
    if user.role == 'shelter_admin':
        shared &= Q(target='shelter') & (Q(shelter__owner=user) | Q(shelter__administrators=user))
    else:
        shared &= Q(target='user', reported_user=user)
    return qs.filter(own | shared).distinct()


def notify(users, report, title):
    for user in {u.pk: u for u in users if u}.values():
        Notification.objects.create(user=user, notification_type='system', title=title,
            message=f'{report.reference}: open your private report page for the update.',
            related_resource_type='user_complaint' if report.target == 'user' else 'complaint', related_resource_id=str(report.pk))


def admins():
    return User.objects.filter(role='platform_admin', is_active=True)


def subjects(report):
    if report.target == 'user':
        return [report.reported_user] if report.reported_user else []
    return User.objects.filter(Q(administered_shelters=report.shelter) | Q(owned_shelters=report.shelter), role='shelter_admin').distinct() if report.shelter_id else []


def event(request, report, action, text='', visibility='reporter'):
    action = {'status': 'investigation_status_changed', 'priority': 'investigation_priority_changed', 'note': 'private_investigation_note', 'respond': 'investigation_response_received', 'share_summary': 'investigation_notice_shared', 'withdraw': 'complaint_withdrawn', 'warning': 'warning_issued', 'suspend': 'shelter_suspended', 'restore': 'shelter_restored', 'restrict_user': 'user_restricted', 'restore_user': 'user_restored'}.get(action, action)
    item = ComplaintEvent.objects.create(report=report, actor=request.user, action=action,
        text=text, visibility=visibility, status=report.status)
    log_audit_event(request, action, 'Complaint', report.pk, {'reference': report.reference, 'status': report.status})
    return item


def visible_events(report, user):
    qs = report.events.all()
    if is_admin(user):
        return qs
    return qs.filter(visibility='reporter' if report.reporter_id == user.pk else 'subject')


def evidence_for(report, user):
    if is_admin(user):
        return report.evidence.all()
    if report.reporter_id == user.pk:
        return report.evidence.filter(Q(event__isnull=True) | Q(event__visibility='reporter'))
    return report.evidence.filter(event__visibility='subject')


def serialize_report(report, user, detail=False):
    full = is_admin(user) or report.reporter_id == user.pk
    data = {'id': str(report.pk), 'reference': report.reference, 'target': report.target,
        'shelter_id': str(report.shelter_id) if report.shelter_id else None,
        'shelter_name': report.shelter.name if report.shelter_id else 'Unavailable shelter',
        'status': report.status, 'priority': report.priority, 'created_at': report.created_at,
        'updated_at': report.updated_at, 'withdrawn_at': report.withdrawn_at, 'is_reporter': report.reporter_id == user.pk,
        'historical': report.historical, 'shared_summary': report.shared_summary if not full or is_admin(user) else '',
        'allowed_transitions': sorted(TRANSITIONS.get(report.status, set())) if is_admin(user) else []}
    if full:
        data.update(reason=report.reason, source=report.source,
            reported_user_name=report.reported_user.full_name if report.reported_user_id else None)
    if is_admin(user):
        data.update(reporter_name=report.reporter.full_name if report.reporter_id else 'Unavailable reporter',
            reporter_id=str(report.reporter_id) if report.reporter_id else None,
            reported_user_id=str(report.reported_user_id) if report.reported_user_id else None,
            reporter_email=report.reporter.email if report.reporter_id else None)
    if detail:
        if full:
            data.update(details=report.details, incident_date=report.incident_date,
                related_pet=report.related_pet.name if report.related_pet_id else None,
                related_inquiry=report.related_inquiry.reference_number if report.related_inquiry_id else None,
                accuracy_confirmed=report.accuracy_confirmed,
                shelter_status=report.shelter.verification_status if report.shelter_id else None,
                shelter_logo=report.shelter.profile_image if report.shelter_id else '')
        if is_admin(user):
            data['shelter_administrators'] = list(report.shelter.administrators.values_list('full_name', flat=True)) if report.shelter_id else []
            data['potential_duplicate_count'] = ConversationReport.objects.filter(shelter_id=report.shelter_id, target=report.target, reason=report.reason).exclude(pk=report.pk).count()
            data['related_complaints'] = list(ConversationReport.objects.filter(
                Q(shelter_id=report.shelter_id, target='shelter') if report.target == 'shelter' else Q(reported_user_id=report.reported_user_id, target='user')
            ).exclude(pk=report.pk).values('id', 'reference', 'status')[:20])
        data['events'] = [{'id': str(e.pk), 'action': e.action, 'text': e.text, 'status': e.status,
            'visibility': e.visibility, 'created_at': e.created_at,
            'actor': e.actor.full_name if is_admin(user) and e.actor else ('Platform Administrator' if e.actor and e.actor.role == 'platform_admin' else 'Participant')}
            for e in visible_events(report, user)]
        data['evidence'] = [{'id': str(e.pk), 'name': e.original_filename, 'mime_type': e.mime_type,
            'file_size': e.file_size, 'message': e.message_snapshot,
            'download_url': f'/messaging/complaints/evidence/{e.pk}/' if e.file else None,
            'original_download_url': f'/messaging/complaints/evidence/{e.pk}/?original=1' if e.original_file else None,
            'original_sha256': e.original_sha256}
            for e in evidence_for(report, user)]
    return data


class Submission(serializers.Serializer):
    shelter_id = serializers.UUIDField(required=False)
    conversation_id = serializers.UUIDField(required=False)
    reason = serializers.ChoiceField(choices=CATEGORIES)
    details = serializers.CharField(min_length=10, max_length=5000)
    accuracy_confirmed = serializers.BooleanField()
    client_id = serializers.UUIDField()
    source = serializers.ChoiceField(choices=['shelter_profile', 'animal', 'chat', 'application', 'history'], default='chat')
    incident_date = serializers.DateField(required=False, allow_null=True)
    related_pet = serializers.UUIDField(required=False)
    related_inquiry = serializers.UUIDField(required=False)
    message_ids = serializers.ListField(child=serializers.UUIDField(), max_length=10, required=False)
    reported_message_id = serializers.UUIDField(required=False)

    def validate_accuracy_confirmed(self, value):
        if not value:
            raise serializers.ValidationError('Confirm the accuracy statement before submitting.')
        return value

    def validate_incident_date(self, value):
        if value and value > timezone.localdate():
            raise serializers.ValidationError('Incident date cannot be in the future.')
        return value


def payload(request):
    data = request.data.copy()
    if isinstance(data.get('message_ids'), str):
        try:
            values = json.loads(data['message_ids'])
            if not isinstance(values, list):
                raise ValueError('Selected messages must be a list.')
            if hasattr(data, 'setlist'):
                data.setlist('message_ids', values)
            else:
                data['message_ids'] = values
        except (ValueError, TypeError):
            raise serializers.ValidationError({'message_ids': 'Provide a list of selected messages.'})
    return data


def save_files(report, files, item=None):
    saved = []
    try:
        for original, (file, name, kind, mime, size) in zip(files, validate_messaging_attachments(files)):
            evidence = ComplaintEvidence(report=report, event=item, original_filename=original.name[:255], mime_type=mime, file_size=size)
            original.seek(0)
            original_bytes = original.read()
            original.seek(0)
            evidence.original_sha256 = hashlib.sha256(original_bytes).hexdigest()
            if kind == 'image':
                evidence.original_file.save(original.name, ContentFile(original_bytes), save=False)
                saved.append(evidence.original_file)
            evidence.file.save(name, file, save=False)
            saved.append(evidence.file)
            evidence.save()
    except Exception:
        for file in saved:
            file.delete(save=False)
        raise
    return saved


@transaction.atomic
def submit(request, conversation_id=None):
    if request.user.role not in ('adopter', 'shelter_admin'):
        raise PermissionDenied('Only adopters and Shelter Administrators may submit complaints.')
    User.objects.select_for_update().get(pk=request.user.pk)
    data = payload(request)
    if conversation_id:
        data['conversation_id'] = str(conversation_id)
        data['source'] = 'chat'
    form = Submission(data=data)
    form.is_valid(raise_exception=True)
    values = form.validated_data
    conv = None
    if values.get('conversation_id'):
        from .views import _get_authorized_user_conversation
        conv = _get_authorized_user_conversation(request.user, values['conversation_id'])
    shelter = conv.shelter if conv else get_object_or_404(Shelter, pk=values.get('shelter_id'))
    if values.get('shelter_id') and shelter.pk != values['shelter_id']:
        raise serializers.ValidationError('Shelter does not match the conversation.')
    if request.user.role == 'shelter_admin' and not conv:
        raise serializers.ValidationError('Select an authorized user conversation to report a user.')
    pet = get_object_or_404(Pet, pk=values['related_pet'], shelter=shelter) if values.get('related_pet') else None
    inquiry = get_object_or_404(AdoptionInquiry, pk=values['related_inquiry'], shelter=shelter,
        applicant=request.user if request.user.role == 'adopter' else conv.participant_user) if values.get('related_inquiry') else None
    if inquiry and pet and inquiry.pet_id != pet.pk:
        raise serializers.ValidationError('The animal does not match the application.')
    ids = set(values.get('message_ids', []))
    reported_message_id = values.get('reported_message_id')
    if reported_message_id:
        if not conv:
            raise serializers.ValidationError('Reporting a message requires an authorized conversation.')
        reported_message = get_object_or_404(conv.messages, pk=reported_message_id)
        if reported_message.sender_id == request.user.pk or (
            request.user.role == 'shelter_admin' and reported_message.sender.role == 'shelter_admin'
        ):
            raise serializers.ValidationError('You may only report received messages from the other participant.')
        ids.add(reported_message_id)
        if len(ids) > 10:
            raise serializers.ValidationError('Select at most ten messages including the reported message.')
    if ids and not conv:
        raise serializers.ValidationError('Selected messages require an authorized conversation.')
    messages = list(conv.messages.filter(pk__in=ids).select_related('sender').prefetch_related('attachments')) if ids else []
    if len(messages) != len(ids):
        raise serializers.ValidationError('Selected messages are not in this conversation.')
    files = request.FILES.getlist('evidence')
    hashes = []
    if len(files) > 5 or sum(f.size for f in files) > 20 * 1024 * 1024:
        raise serializers.ValidationError('Up to five evidence files, 20 MB total.')
    for file in files:
        hashes.append(hashlib.sha256(file.read()).hexdigest()); file.seek(0)
    fingerprint = hashlib.sha256(json.dumps({**{k: str(v) for k, v in values.items() if k != 'client_id'},
        'shelter': str(shelter.pk), 'files': hashes}, sort_keys=True).encode()).hexdigest()
    existing = ConversationReport.objects.filter(reporter=request.user, client_id=values['client_id']).first()
    if existing:
        if existing.fingerprint != fingerprint:
            raise serializers.ValidationError('This submission key was already used for different content.')
        return existing, False
    recent = ConversationReport.objects.filter(reporter=request.user, created_at__gte=timezone.now()-timedelta(hours=1))
    duplicate = recent.filter(fingerprint=fingerprint).first()
    if duplicate:
        return duplicate, False
    if recent.count() >= 5:
        raise Throttled(detail='Maximum five complaints per hour. Please try again later.')
    # Validate all uploaded evidence before creating the complaint.
    validate_messaging_attachments(files)
    selected_bytes = sum(a.file_size for m in messages for a in m.attachments.all())
    if selected_bytes + sum(f.size for f in files) > 20 * 1024 * 1024:
        raise serializers.ValidationError('Selected and uploaded evidence cannot exceed 20 MB.')
    report = ConversationReport.objects.create(conversation=conv, reporter=request.user, shelter=shelter,
        target='user' if request.user.role == 'shelter_admin' else 'shelter',
        reported_user=conv.participant_user if request.user.role == 'shelter_admin' else None,
        reason=values['reason'], details=values['details'], source=values['source'],
        incident_date=values.get('incident_date'), related_pet=pet, related_inquiry=inquiry,
        accuracy_confirmed=True, client_id=values['client_id'], fingerprint=fingerprint)
    stored = []
    try:
        stored.extend(save_files(report, files))
        for message in messages:
            ComplaintEvidence.objects.create(report=report, original_message_id=message.pk,
                message_snapshot={'content': message.content, 'sender_name': message.sender.full_name,
                    'sender_role': message.sender.role, 'created_at': message.created_at.isoformat()})
            for attachment in message.attachments.all():
                evidence = ComplaintEvidence(report=report, original_message_id=message.pk,
                    original_filename=attachment.original_filename, mime_type=attachment.mime_type, file_size=attachment.file_size)
                with attachment.file.open('rb') as stream:
                    evidence.file.save(attachment.original_filename, ContentFile(stream.read()), save=False)
                stored.append(evidence.file); evidence.save()
        event(request, report, 'complaint_submitted', 'Complaint received. Allegations have not yet been reviewed.')
        if conv:
            log_audit_event(request, 'conversation_reported', 'Conversation', conv.pk,
                {'report_id': str(report.pk), 'reference': report.reference})
        notify(list(admins()) + [request.user], report, 'Complaint received')
    except Exception:
        for file in stored:
            file.delete(save=False)
        raise
    return report, True


class ComplaintList(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        qs = reports_for(request.user)
        for key in ('status', 'priority', 'target', 'reason'):
            if request.query_params.get(key):
                qs = qs.filter(**{key: request.query_params[key]}) if is_admin(request.user) or key != 'reason' else qs.filter(reporter=request.user, reason=request.query_params[key])
        if request.query_params.get('shelter'):
            qs = qs.filter(shelter_id=serializers.UUIDField().run_validation(request.query_params['shelter']))
        for key, lookup in [('from', 'created_at__date__gte'), ('to', 'created_at__date__lte')]:
            if request.query_params.get(key):
                qs = qs.filter(**{lookup: serializers.DateField().run_validation(request.query_params[key])})
        search = request.query_params.get('search', '').strip()[:200]
        if search:
            search_filter = Q(reference__icontains=search) | Q(shelter__name__icontains=search)
            if is_admin(request.user):
                search_filter |= Q(reported_user__full_name__icontains=search)
            qs = qs.filter(search_filter)
        ordering = request.query_params.get('ordering', '-created_at')
        if ordering not in ('created_at', '-created_at', 'updated_at', '-updated_at', 'priority', 'status'):
            ordering = '-created_at'
        paginator = PageNumberPagination(); paginator.page_size = 20
        page = paginator.paginate_queryset(qs.order_by(ordering, 'id'), request)
        return paginator.get_paginated_response([serialize_report(r, request.user) for r in page])

    def post(self, request):
        report, created = submit(request)
        return Response(serialize_report(report, request.user, True), status=201 if created else 200)


class ComplaintStats(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        if not is_admin(request.user):
            raise PermissionDenied()
        qs = ConversationReport.objects.all()
        if request.query_params.get('target') in ('shelter', 'user'):
            qs = qs.filter(target=request.query_params['target'])
        counts = dict(qs.values('status').annotate(count=Count('id')).values_list('status', 'count'))
        active = qs.exclude(status__in=['resolved', 'dismissed', 'withdrawn'])
        return Response({'total': qs.count(), **{s: counts.get(s, 0) for s, _ in ConversationReport.STATUSES},
            'pending': active.count(), 'high_priority': qs.filter(priority__in=['high', 'urgent']).count(),
            'shelters_with_active_investigations': qs.filter(target='shelter', shelter__isnull=False,
                status__in=['under_investigation', 'awaiting_information']).values('shelter').distinct().count()})


class ComplaintDetail(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, pk):
        report = get_object_or_404(reports_for(request.user), pk=pk)
        if evidence_for(report, request.user).filter(original_message_id__isnull=False).exists():
            log_audit_event(request, 'complaint_evidence_accessed', 'Complaint', report.pk, {'reference': report.reference, 'kind': 'selected_message_snapshot'})
        return Response(serialize_report(report, request.user, True))

    @transaction.atomic
    def post(self, request, pk):
        report = get_object_or_404(reports_for(request.user), pk=pk)
        report = ConversationReport.objects.select_for_update().get(pk=report.pk)
        client_id = serializers.UUIDField().run_validation(request.data.get('client_id'))
        attachments = request.FILES.getlist('evidence')
        if len(attachments) > 5 or sum(f.size for f in attachments) > 20*1024*1024:
            raise serializers.ValidationError('Up to five evidence files, 20 MB total.')
        hashes = []
        for file in attachments:
            hashes.append(hashlib.sha256(file.read()).hexdigest()); file.seek(0)
        fingerprint = hashlib.sha256(json.dumps({**{k: str(v) for k, v in request.data.items() if k not in ('client_id', 'evidence')}, 'files': hashes}, sort_keys=True).encode()).hexdigest()
        prior = report.events.filter(actor=request.user, client_id=client_id).first()
        if prior:
            if prior.fingerprint != fingerprint:
                raise serializers.ValidationError('Submission key already used for a different action.')
            return Response(serialize_report(report, request.user, True))
        if report.events.filter(actor=request.user, created_at__gte=timezone.now()-timedelta(hours=1)).count() >= 30:
            raise Throttled(detail='Too many investigation updates. Please try again later.')
        action = request.data.get('action')
        text = serializers.CharField(min_length=3, max_length=5000).run_validation(request.data.get('text', ''))
        visibility = 'reporter'
        recipients = []
        if action == 'withdraw' and report.reporter_id == request.user.pk:
            if report.withdrawn_at or report.status in ('resolved', 'dismissed'):
                raise serializers.ValidationError('This complaint cannot be withdrawn again or after a final decision.')
            report.withdrawn_at = timezone.now()
            if report.status in ('submitted', 'pending_review'):
                report.status = 'withdrawn'
            recipients = list(admins())
        elif action == 'respond':
            if report.reporter_id == request.user.pk:
                recipients = list(admins())
            elif is_subject(request.user, report) and report.shared_at:
                visibility = 'subject'; recipients = list(admins())
            else:
                raise PermissionDenied()
        elif is_admin(request.user):
            if action == 'status':
                new_status = request.data.get('status')
                if new_status not in TRANSITIONS.get(report.status, set()):
                    raise serializers.ValidationError('Invalid investigation status transition.')
                report.status = new_status; recipients = [report.reporter]
                if report.shared_at and new_status in ('resolved', 'dismissed'):
                    recipients.extend(subjects(report))
            elif action == 'priority':
                report.priority = serializers.ChoiceField(choices=['normal', 'high', 'urgent']).run_validation(request.data.get('priority'))
                visibility = 'admin'
            elif action == 'note':
                visibility = 'admin'
            elif action in ('share_summary', 'warning', 'suspend', 'restore', 'restrict_user', 'restore_user'):
                if request.data.get('confirmed') not in (True, 'true'):
                    raise serializers.ValidationError('Confirm this administrative action.')
                visibility = 'subject'; recipients = list(subjects(report))
                if action == 'share_summary':
                    report.shared_summary = text; report.shared_at = timezone.now()
                elif action == 'warning':
                    report.shared_at = report.shared_at or timezone.now()
                elif action in ('suspend', 'restore'):
                    if report.target != 'shelter' or not report.shelter_id:
                        raise serializers.ValidationError('This action requires a shelter complaint.')
                    from apps.core.moderation import moderate_shelter
                    moderate_shelter(request, report.shelter, 'suspend' if action == 'suspend' else 'reactivate', text, report.reference)
                    report.shared_at = report.shared_at or timezone.now()
                else:
                    if report.target != 'user' or not report.reported_user_id or report.reported_user.role != 'adopter':
                        raise serializers.ValidationError('Only the reported adopter account may be restricted.')
                    report.reported_user.is_active = action == 'restore_user'
                    report.reported_user.save(update_fields=['is_active'])
                    log_audit_event(request, 'user_activated' if action == 'restore_user' else 'user_deactivated', 'User', report.reported_user_id, {'complaint_reference': report.reference})
                    report.shared_at = report.shared_at or timezone.now()
            else:
                raise serializers.ValidationError('Unsupported action.')
        else:
            raise PermissionDenied('Only the Platform Administrator may investigate or moderate complaints.')
        report.save()
        item = event(request, report, action, text, visibility)
        item.client_id = client_id; item.fingerprint = fingerprint; item.save(update_fields=['client_id', 'fingerprint'])
        files = request.FILES.getlist('evidence')
        stored = []
        try:
            if files:
                stored = save_files(report, files, item)
                log_audit_event(request, 'complaint_evidence_added', 'Complaint', report.pk, {'reference': report.reference})
            notify(recipients, report, 'Complaint investigation update')
        except Exception:
            for file in stored:
                file.delete(save=False)
            raise
        return Response(serialize_report(report, request.user, True))


class EvidenceDownload(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, pk):
        evidence = get_object_or_404(ComplaintEvidence.objects.select_related('report'), pk=pk)
        report = get_object_or_404(reports_for(request.user), pk=evidence.report_id)
        get_object_or_404(evidence_for(report, request.user), pk=pk)
        if not evidence.file:
            raise serializers.ValidationError('This evidence is a message snapshot, not a file.')
        log_audit_event(request, 'complaint_evidence_accessed', 'Complaint', report.pk, {'reference': report.reference, 'evidence_id': str(pk)})
        original = request.query_params.get('original') == '1'
        if original and not evidence.original_file:
            raise serializers.ValidationError('An original file is not available for this evidence.')
        file = evidence.original_file if original else evidence.file
        filename = evidence.original_filename if original or not evidence.mime_type.startswith('image/') else 'preview-' + file.name.rsplit('/', 1)[-1]
        response = FileResponse(file.open('rb'), content_type='application/octet-stream' if original else evidence.mime_type,
            as_attachment=original or not evidence.mime_type.startswith('image/'), filename=filename)
        response['Cache-Control'] = 'private, no-store'
        response['X-Content-Type-Options'] = 'nosniff'
        response['Content-Security-Policy'] = "default-src 'none'; sandbox"
        return response


class BlockConversation(APIView):
    permission_classes = [permissions.IsAuthenticated]

    @transaction.atomic
    def post(self, request, pk):
        if request.user.role not in ('adopter', 'shelter_admin'):
            raise PermissionDenied()
        from .views import _get_authorized_user_conversation
        conv = _get_authorized_user_conversation(request.user, pk)
        Conversation.objects.select_for_update().get(pk=conv.pk)
        blocked = serializers.BooleanField().run_validation(request.data.get('blocked'))
        side = 'shelter' if request.user.role == 'shelter_admin' else 'adopter'
        if blocked:
            _, changed = ConversationBlock.objects.get_or_create(conversation=conv, side=side, defaults={'initiated_by': request.user})
        else:
            changed, _ = ConversationBlock.objects.filter(conversation=conv, side=side).delete()
        if changed:
            log_audit_event(request, 'conversation_blocked' if blocked else 'conversation_unblocked', 'Conversation', conv.pk)
        return Response({'blocked': conv.blocks.exists(), 'blocked_by_me': conv.blocks.filter(side=side).exists()})
