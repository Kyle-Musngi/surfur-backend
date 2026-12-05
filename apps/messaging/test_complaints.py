import uuid
import tempfile
import importlib
from unittest.mock import patch
from datetime import timedelta
from django.apps import apps
from django.utils import timezone
from rest_framework.test import APITestCase
from django.contrib.auth import get_user_model
from apps.core.models import CebuLocation, AuditLog
from apps.shelters.models import Shelter
from apps.notifications.models import Notification
from apps.adoptions.models import AdoptionInquiry
from apps.pets.models import Pet
from .models import Conversation, ConversationReport, Message, MessageAttachment, ComplaintEvidence, ComplaintEvent, private_messaging_storage
from .tests import make_test_png, make_test_pdf

User = get_user_model()
BASE = '/api/v1/messaging/complaints/'

class ComplaintTests(APITestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        storage = patch.object(private_messaging_storage, 'location', temp.name); storage.start(); self.addCleanup(storage.stop)
        self.users = [User.objects.create_user(email=f'{name}@demo.test', full_name=name, role=role) for name, role in [('Adopter', 'adopter'), ('Other', 'adopter'), ('Shelter', 'shelter_admin'), ('OtherShelter', 'shelter_admin'), ('Admin', 'platform_admin')]]
        self.adopter,self.other,self.staff,self.other_staff,self.admin = self.users
        city = CebuLocation.objects.create(name='Demo city',location_type='city')
        self.shelter = Shelter.objects.create(name='DEMO Shelter',slug='demo',city=city,latitude=10,longitude=123,owner=self.staff,is_active=True,is_public=True,verification_status='verified')
        self.shelter.administrators.add(self.staff)
        self.conv = Conversation.objects.create(shelter=self.shelter,participant_user=self.adopter,conversation_type='user_shelter')
        self.message = Message.objects.create(conversation=self.conv,sender=self.staff,content='Selected demonstration message')
        self.unrelated = Conversation.objects.create(shelter=self.shelter,participant_user=self.other,conversation_type='user_shelter')
        self.secret = Message.objects.create(conversation=self.unrelated,sender=self.other,content='Unrelated private message')
        self.client.force_authenticate(self.adopter)

    def body(self, **values):
        return {'shelter_id':str(self.shelter.pk),'reason':'Other concerns','details':'Demonstration complaint for automated tests.', 'accuracy_confirmed':True,'client_id':str(uuid.uuid4()),'source':'shelter_profile',**values}

    def submit(self, **values):
        response=self.client.post(BASE,self.body(**values),format='json')
        self.assertEqual(response.status_code,201,response.data)
        return ConversationReport.objects.get(pk=response.data['id'])

    def action(self, report, action, **data):
        return self.client.post(f'{BASE}{report.pk}/',{'client_id':str(uuid.uuid4()),'action':action,'text':'Demonstration administrative explanation',**data},format='json')

    def test_chat_integration_notifications_audit_and_idempotency(self):
        body=self.body(message_ids=[str(self.message.pk)])
        url=f'/api/v1/messaging/user-conversations/{self.conv.pk}/report/'
        first=self.client.post(url,body,format='json');self.assertEqual(first.status_code,201,first.data)
        second=self.client.post(url,body,format='json');self.assertEqual(second.status_code,200)
        self.assertEqual(ConversationReport.objects.count(),1)
        report=ConversationReport.objects.get();self.assertEqual(report.shelter,self.shelter)
        self.assertEqual(report.evidence.count(),1);self.assertEqual(report.evidence.first().message_snapshot['content'],self.message.content)
        self.assertTrue(AuditLog.objects.filter(action='conversation_reported').exists())
        self.assertEqual(Notification.objects.filter(related_resource_id=str(report.pk)).count(),2)
        self.assertEqual(self.client.get(BASE).data['count'],1)
        self.client.force_authenticate(self.admin);self.assertEqual(self.client.get(BASE).data['count'],1)
        self.assertEqual(self.shelter.verification_status,'verified')

    def test_privacy_ownership_and_no_unrestricted_admin_chat_access(self):
        report=self.submit()
        for actor in [self.other,self.staff,self.other_staff]:
            self.client.force_authenticate(actor)
            self.assertEqual(self.client.get(f'{BASE}{report.pk}/').status_code,404)
            self.assertEqual(self.client.get(BASE).data['count'],0)
            self.assertEqual(self.action(report,'status',status='under_investigation').status_code,404)
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.get(f'/api/v1/messaging/user-conversations/{self.conv.pk}/messages/').status_code,403)
        self.client.force_authenticate(None);self.assertEqual(self.client.post(BASE,self.body(),format='json').status_code,401)

    def test_message_scope_and_reference_validation(self):
        for malformed in ['null', '123', '"message"', '{"id": "invalid"}']:
            response = self.client.post(BASE, self.body(message_ids=malformed), format='multipart')
            self.assertEqual(response.status_code, 400)
        response=self.client.post(BASE,self.body(conversation_id=str(self.conv.pk),message_ids=[str(self.secret.pk)]),format='json')
        self.assertEqual(response.status_code,400)
        response=self.client.post(BASE,self.body(conversation_id=str(self.unrelated.pk)),format='json');self.assertEqual(response.status_code,404)
        response=self.client.post(BASE,self.body(message_ids=[str(self.message.pk)]),format='json');self.assertEqual(response.status_code,400)
        self.assertFalse(ConversationReport.objects.exists())

    def test_validation_and_rate_limits_do_not_punish_other_reporters(self):
        for change in [{'accuracy_confirmed':False},{'details':'short'},{'reason':'invalid'},{'incident_date':'2999-01-01'}]:
            self.assertEqual(self.client.post(BASE,self.body(**change),format='json').status_code,400)
        for i in range(5):self.submit(details=f'Demonstration complaint number {i}')
        self.assertEqual(self.client.post(BASE,self.body(details='Distinct sixth report denied'),format='json').status_code,429)
        self.client.force_authenticate(self.other);self.submit()

    def test_evidence_private_validation_and_preserved_snapshot(self):
        upload=make_test_png();response=self.client.post(BASE,self.body(evidence=[upload]),format='multipart')
        self.assertEqual(response.status_code,201,response.data);report=ConversationReport.objects.get(pk=response.data['id']);e=report.evidence.get()
        url=f'{BASE}evidence/{e.pk}/'
        self.assertNotIn('/media/',str(response.data));self.assertTrue(e.file.name.startswith('complaints/'));self.assertTrue(e.original_file.name.startswith('complaints/'));self.assertEqual(len(e.original_sha256),64)
        original=self.client.get(url+'?original=1');self.assertEqual(original.status_code,200);self.assertEqual(original['Content-Type'],'application/octet-stream');original.close()
        download=self.client.get(url);self.assertEqual(download.status_code,200);self.assertEqual(download['Cache-Control'],'private, no-store');download.close()
        for actor in [self.other,self.staff,self.other_staff]:
            self.client.force_authenticate(actor);self.assertEqual(self.client.get(url).status_code,404);self.assertEqual(self.client.get(url+'?original=1').status_code,404)
        self.client.force_authenticate(self.admin);download=self.client.get(url);self.assertEqual(download.status_code,200);download.close()
        self.assertTrue(AuditLog.objects.filter(action='complaint_evidence_accessed').exists())
        self.client.force_authenticate(self.adopter)
        from django.core.files.uploadedfile import SimpleUploadedFile
        for file in [SimpleUploadedFile('malware.exe',b'MZbad'),SimpleUploadedFile('bad.png',b'bad'),SimpleUploadedFile('bad.pdf',b'%PDF-broken')]:
            self.assertEqual(self.client.post(BASE,self.body(evidence=[file]),format='multipart').status_code,400)
        self.assertEqual(ConversationReport.objects.count(),1)

    def test_selected_message_survives_conversation_deletion_and_archive(self):
        report=self.submit(conversation_id=str(self.conv.pk),message_ids=[str(self.message.pk)])
        self.conv.is_archived_by_user=True;self.conv.save()
        self.conv.delete();report.refresh_from_db()
        self.assertIsNone(report.conversation_id);self.assertEqual(report.evidence.get().message_snapshot['content'],'Selected demonstration message')

    def test_redacted_notice_and_subject_evidence_visibility(self):
        report=self.submit();self.client.force_authenticate(self.admin)
        self.assertEqual(self.action(report,'note',text='Private investigation note').status_code,200)
        self.assertEqual(self.action(report,'share_summary',text='Redacted allegation summary',confirmed=True).status_code,200)
        self.client.force_authenticate(self.staff);data=self.client.get(f'{BASE}{report.pk}/').data
        self.assertEqual(data['shared_summary'],'Redacted allegation summary')
        for key in ['reporter_name','reporter_email','details','reason']:self.assertNotIn(key,data)
        self.assertNotIn('Private investigation note',str(data))
        response=self.client.post(f'{BASE}{report.pk}/',{'client_id':str(uuid.uuid4()),'action':'respond','text':'Demonstration shelter response','evidence':[make_test_pdf()]},format='multipart');self.assertEqual(response.status_code,200,response.data)
        evidence=report.evidence.get();self.client.force_authenticate(self.adopter)
        data=self.client.get(f'{BASE}{report.pk}/').data;self.assertEqual(data['evidence'],[]);self.assertNotIn('Demonstration shelter response',str(data))
        self.assertEqual(self.client.get(f'{BASE}evidence/{evidence.pk}/').status_code,404)
        self.client.force_authenticate(self.other_staff);self.assertEqual(self.client.get(f'{BASE}{report.pk}/').status_code,404)

    def test_investigation_transitions_withdrawal_and_significant_decisions(self):
        report=self.submit();self.assertEqual(self.action(report,'status',status='resolved').status_code,403)
        self.client.force_authenticate(self.admin);self.assertEqual(self.action(report,'status',status='resolved').status_code,400)
        self.assertEqual(self.action(report,'status',status='under_investigation').status_code,200)
        self.client.force_authenticate(self.adopter);self.assertEqual(self.action(report,'withdraw').status_code,200)
        report.refresh_from_db();self.assertEqual(report.status,'under_investigation');self.assertIsNotNone(report.withdrawn_at)
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.action(report,'suspend').status_code,400)
        self.assertEqual(self.action(report,'suspend',confirmed=True).status_code,200)
        self.shelter.refresh_from_db();self.assertEqual(self.shelter.verification_status,'suspended')
        self.assertEqual(self.action(report,'restore',confirmed=True).status_code,200)
        self.shelter.refresh_from_db();self.assertEqual(self.shelter.verification_status,'verified')
        self.assertEqual(self.action(report,'status',status='resolved').status_code,200)
        self.assertTrue(AuditLog.objects.filter(action='shelter_suspend').exists())

    def test_user_reporting_and_moderation_permissions(self):
        self.client.force_authenticate(self.staff);report=self.submit(conversation_id=str(self.conv.pk))
        self.assertEqual(report.target,'user');self.assertEqual(report.reported_user,self.adopter)
        self.assertEqual(self.action(report,'restrict_user',confirmed=True).status_code,403)
        self.client.force_authenticate(self.admin);self.assertEqual(self.action(report,'warning',confirmed=True).status_code,200)
        self.assertEqual(self.action(report,'restrict_user',confirmed=True).status_code,200)
        self.adopter.refresh_from_db();self.assertFalse(self.adopter.is_active)
        self.assertEqual(self.action(report,'restore_user',confirmed=True).status_code,200)
        self.adopter.refresh_from_db();self.assertTrue(self.adopter.is_active)

    def test_independent_blocks_preserve_history_and_prevent_bypass(self):
        url=f'/api/v1/messaging/user-conversations/{self.conv.pk}/'
        self.assertEqual(self.client.post(url+'block/',{'blocked':True},format='json').status_code,200)
        self.client.force_authenticate(self.staff);self.client.post(url+'block/',{'blocked':True},format='json')
        self.assertEqual(self.client.post(url+'messages/',{'content':'Denied'},format='json').status_code,403)
        self.client.force_authenticate(self.adopter);self.client.post(url+'block/',{'blocked':False},format='json')
        self.assertEqual(self.client.post(url+'messages/',{'content':'Still denied'},format='json').status_code,403)
        same=self.client.post('/api/v1/messaging/user-conversations/',{'shelter_id':str(self.shelter.pk)},format='json');self.assertEqual(str(same.data['id']),str(self.conv.pk));self.assertTrue(same.data['blocked'])
        self.assertEqual(self.client.get(url+'messages/').status_code,200)
        self.client.force_authenticate(self.other);self.assertEqual(self.client.post(url+'block/',{'blocked':False},format='json').status_code,404)
        self.client.force_authenticate(self.staff);self.client.post(url+'block/',{'blocked':False},format='json')
        self.assertEqual(self.client.post(url+'messages/',{'content':'Allowed again'},format='json').status_code,201)
        self.assertEqual(self.conv.messages.count(),2)

    def test_historical_preservation_is_repeatable_and_does_not_fabricate(self):
        old=ConversationReport.objects.create(conversation=self.conv,reporter=self.adopter,reason='Spam',details='Original details')
        original=timezone.now()-timedelta(days=20)
        ConversationReport.objects.filter(pk=old.pk).update(reference=None,created_at=original)
        log=AuditLog.objects.create(actor_email=self.adopter.email,action='conversation_reported',resource_type='Conversation',resource_id=str(self.conv.pk),metadata={'report_id':str(old.pk),'reason':'Spam'})
        incomplete=AuditLog.objects.create(actor_email='',action='conversation_reported',resource_type='Conversation',resource_id=str(self.conv.pk),metadata={})
        preserve=importlib.import_module('apps.messaging.migrations.0006_preserve_historical_reports').preserve
        preserve(apps,None);preserve(apps,None);old.refresh_from_db()
        self.assertEqual(ConversationReport.objects.count(),1);self.assertTrue(old.historical);self.assertEqual(old.created_at,original);self.assertEqual(old.details,'Original details');self.assertEqual(old.status,'submitted');self.assertFalse(old.accuracy_confirmed)
        self.assertEqual(AuditLog.objects.filter(pk__in=[log.pk,incomplete.pk]).count(),2)
        # Reliably structured audit-only report is imported once with its original timestamp.
        audit=AuditLog.objects.create(actor_email=self.adopter.email,action='conversation_reported',resource_type='Conversation',resource_id=str(self.conv.pk),metadata={'report_id':str(uuid.uuid4()),'reason':'Harassment'})
        preserve(apps,None);preserve(apps,None)
        imported=ConversationReport.objects.get(legacy_audit_id=audit.pk);self.assertEqual(imported.created_at,audit.timestamp);self.assertEqual(imported.details,'');self.assertEqual(ConversationReport.objects.count(),2)

    def test_statistics_require_admin_and_use_database_counts(self):
        report=self.submit();self.assertEqual(self.client.get(BASE+'stats/').status_code,403)
        self.client.force_authenticate(self.admin);stats=self.client.get(BASE+'stats/').data
        self.assertEqual(stats['submitted'],1);self.assertEqual(stats['pending'],1)
        self.assertEqual(stats['shelters_with_active_investigations'], 0)
        self.action(report, 'status', status='under_investigation')
        self.assertEqual(self.client.get(BASE+'stats/').data['shelters_with_active_investigations'], 1)
        self.action(report,'status',status='dismissed');self.assertEqual(self.client.get(BASE+'stats/').data['pending'],0)

    def test_action_idempotency_and_transaction_rollback(self):
        report=self.submit();self.client.force_authenticate(self.admin)
        body={'client_id':str(uuid.uuid4()),'action':'status','status':'under_investigation','text':'Demonstration review begins'}
        url=f'{BASE}{report.pk}/'
        self.assertEqual(self.client.post(url,body,format='json').status_code,200)
        notices=Notification.objects.count();events=ComplaintEvent.objects.count()
        self.assertEqual(self.client.post(url,body,format='json').status_code,200)
        self.assertEqual(Notification.objects.count(),notices);self.assertEqual(ComplaintEvent.objects.count(),events)
        with patch('apps.messaging.complaints.notify',side_effect=RuntimeError('simulated notification failure')):
            with self.assertRaises(RuntimeError):self.action(report,'suspend',confirmed=True)
        self.shelter.refresh_from_db();self.assertEqual(self.shelter.verification_status,'verified')
        self.assertFalse(AuditLog.objects.filter(action='shelter_suspend').exists())
        self.assertEqual(self.client.delete(url).status_code,405)

    def test_provisioning_does_not_undo_account_restriction(self):
        from apps.accounts.provisioning import provision_demo_accounts_from_env
        self.adopter.email='adopter@surfur.test';self.adopter.is_active=False;self.adopter.save()
        with patch.dict('os.environ', {'DEMO_ADOPTER_PASSWORD': 'temporary-test-only-value'}):
            provision_demo_accounts_from_env()
        self.adopter.refresh_from_db();self.assertFalse(self.adopter.is_active)

    def test_received_message_reporting_rejects_self_and_unrelated_but_preserves_context(self):
        own = Message.objects.create(conversation=self.conv, sender=self.adopter, content='Own contextual evidence')
        url = f'/api/v1/messaging/user-conversations/{self.conv.pk}/report/'
        self.assertEqual(self.client.post(url, self.body(reported_message_id=str(own.pk)), format='json').status_code, 400)
        self.assertEqual(self.client.post(url, self.body(reported_message_id=str(self.secret.pk)), format='json').status_code, 404)
        self.assertEqual(ConversationReport.objects.count(), 0)
        response = self.client.post(url, self.body(reported_message_id=str(self.message.pk), message_ids=[str(own.pk)]), format='json')
        self.assertEqual(response.status_code, 201, response.data)
        report = ConversationReport.objects.get(pk=response.data['id'])
        self.assertEqual(report.evidence.count(), 2)
        self.client.force_authenticate(self.staff)
        self.assertEqual(self.client.post(url, self.body(reported_message_id=str(self.message.pk)), format='json').status_code, 400)
        self.assertEqual(self.client.post(url, self.body(reported_message_id=str(own.pk)), format='json').status_code, 201)

    def test_admin_alert_resource_filter_preserves_history_and_ownership(self):
        shelter_report = self.submit()
        self.client.force_authenticate(self.staff)
        user_report = self.submit(conversation_id=str(self.conv.pk))
        self.client.force_authenticate(self.admin)
        shelter_alerts = self.client.get('/api/v1/notifications/?resource=complaint')
        user_alerts = self.client.get('/api/v1/notifications/?resource=user_complaint')
        self.assertEqual(shelter_alerts.status_code, 200)
        self.assertEqual({n['related_resource_id'] for n in shelter_alerts.data['results']}, {str(shelter_report.pk)})
        self.assertEqual({n['related_resource_id'] for n in user_alerts.data['results']}, {str(user_report.pk)})
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.get('/api/v1/notifications/?resource=complaint').data['count'], 0)
        self.assertTrue(Notification.objects.filter(related_resource_id=shelter_report.pk).exists())

    def test_status_lifecycle_persistence_reporter_visibility_statistics_and_audit(self):
        report = self.submit()
        self.client.force_authenticate(self.admin)
        for next_status in ['pending_review', 'under_investigation', 'awaiting_information', 'resolved']:
            response = self.action(report, 'status', status=next_status, confirmed=True)
            self.assertEqual(response.status_code, 200, response.data)
            report.refresh_from_db()
            self.assertEqual(report.status, next_status)
            self.assertEqual(self.client.get(f'{BASE}{report.pk}/').data['status'], next_status)
            self.assertEqual(self.client.get(BASE+'stats/?target=shelter').data[next_status], 1)
            self.client.force_authenticate(self.adopter)
            self.assertEqual(self.client.get(f'{BASE}{report.pk}/').data['status'], next_status)
            self.client.force_authenticate(self.admin)
        self.assertEqual(report.events.filter(action='investigation_status_changed').count(), 4)
        self.assertEqual(AuditLog.objects.filter(action='investigation_status_changed').count(), 4)
        self.assertEqual(self.action(report, 'status', status='withdrawn', confirmed=True).status_code, 400)
