import uuid
from django.db import migrations


def preserve(apps, schema_editor):
    Report = apps.get_model('messaging', 'ConversationReport')
    Conversation = apps.get_model('messaging', 'Conversation')
    User = apps.get_model('accounts', 'User')
    Audit = apps.get_model('core', 'AuditLog')
    for report in Report.objects.filter(reference__isnull=True).select_related('conversation', 'reporter'):
        report.reference = 'SR-' + report.id.hex.upper()
        report.historical = True
        report.source = 'historical'
        report.updated_at = report.created_at
        if report.conversation_id:
            report.shelter_id = report.conversation.shelter_id
            if report.reporter_id and report.reporter.role == 'shelter_admin':
                report.target = 'user'
                report.reported_user_id = report.conversation.participant_user_id
        report.save()
        Report.objects.filter(pk=report.pk).update(updated_at=report.created_at)
    for audit in Audit.objects.filter(action='conversation_reported').iterator():
        meta = audit.metadata if isinstance(audit.metadata, dict) else {}
        try:
            report_id = uuid.UUID(str(meta.get('report_id')))
        except (ValueError, TypeError, AttributeError):
            report_id = None
        existing = Report.objects.filter(pk=report_id).first() if report_id else None
        if existing:
            if existing.legacy_audit_id is None:
                Report.objects.filter(pk=existing.pk).update(legacy_audit_id=audit.pk)
            continue
        if Report.objects.filter(legacy_audit_id=audit.pk).exists():
            continue
        try:
            conv = Conversation.objects.filter(pk=uuid.UUID(audit.resource_id), conversation_type='user_shelter').first()
        except (ValueError, TypeError, AttributeError):
            continue
        reporter = User.objects.filter(email=audit.actor_email).first()
        reason = meta.get('reason')
        if not conv or not reporter or not isinstance(reason, str) or not reason.strip():
            continue  # Keep original audit intact; missing data is never invented.
        authorized = reporter.pk == conv.participant_user_id or (reporter.role == 'shelter_admin' and (
            conv.shelter.owner_id == reporter.pk or conv.shelter.administrators.filter(pk=reporter.pk).exists()))
        if not authorized:
            continue
        identifier = report_id or uuid.uuid4()
        report = Report.objects.create(id=identifier, reference='SR-' + identifier.hex.upper(),
            reporter=reporter, conversation=conv, shelter_id=conv.shelter_id, reason=reason[:120],
            details=meta.get('details', '') if isinstance(meta.get('details', ''), str) else '',
            target='user' if reporter.role == 'shelter_admin' else 'shelter',
            reported_user_id=conv.participant_user_id if reporter.role == 'shelter_admin' else None,
            historical=True, source='historical', legacy_audit_id=audit.pk)
        Report.objects.filter(pk=report.pk).update(created_at=audit.timestamp, updated_at=audit.timestamp)


class Migration(migrations.Migration):
    dependencies = [('messaging', '0005_complaintevent_complaintevidence_conversationblock_and_more')]
    operations = [migrations.RunPython(preserve, migrations.RunPython.noop)]
