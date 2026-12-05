import os
import uuid
from django.conf import settings
from django.core.files.storage import FileSystemStorage
from django.db import models
from django.utils import timezone
from apps.pets.models import Pet
from apps.shelters.models import Shelter

private_messaging_storage = FileSystemStorage(
    location=settings.BASE_DIR / 'private_media'
)


def unread_after(read_state):
    condition = models.Q(created_at__gt=read_state.last_read_at)
    if read_state.last_read_message_id:
        condition |= models.Q(created_at=read_state.last_read_at, id__gt=read_state.last_read_message_id)
    return condition


def get_private_messaging_storage():
    return private_messaging_storage


def messaging_attachment_path(instance, filename):
    ext = os.path.splitext(filename or '')[1].lower()
    if ext not in ('.jpg', '.jpeg', '.png', '.webp', '.pdf'):
        ext = '.bin'
    return f"messaging/{instance.message.conversation_id}/{uuid.uuid4().hex}{ext}"


class Conversation(models.Model):
    class ConversationType(models.TextChoices):
        ADMIN_SHELTER = 'admin_shelter', 'Administrator to Shelter'
        USER_SHELTER = 'user_shelter', 'User to Shelter'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    conversation_type = models.CharField(
        max_length=24,
        choices=ConversationType.choices,
        default=ConversationType.ADMIN_SHELTER,
        db_index=True,
    )
    shelter = models.ForeignKey(
        Shelter,
        on_delete=models.CASCADE,
        related_name='conversations',
    )
    participant_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='shelter_conversations',
    )
    is_archived_by_shelter = models.BooleanField(default=False)
    is_archived_by_user = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    last_activity_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        db_table = 'messaging_conversations'
        ordering = ['-last_activity_at']
        constraints = [
            models.UniqueConstraint(
                fields=['shelter'],
                condition=models.Q(conversation_type='admin_shelter'),
                name='messaging_unique_admin_shelter_conv',
            ),
            models.UniqueConstraint(
                fields=['shelter', 'participant_user'],
                condition=models.Q(conversation_type='user_shelter', participant_user__isnull=False),
                name='messaging_unique_user_shelter_conv',
            ),
        ]

    def __str__(self):
        if self.conversation_type == self.ConversationType.USER_SHELTER and self.participant_user_id:
            return f"UserConversation({self.participant_user_id} -> {self.shelter.name})"
        return f"Conversation({self.shelter.name})"


class Message(models.Model):
    class RequestType(models.TextChoices):
        GENERAL = 'general', 'General Inquiry'
        ADD_ANIMAL = 'add_animal', 'Request to Add an Animal'
        UPDATE_ANIMAL = 'update_animal', 'Request Animal Information Update'
        UPDATE_SHELTER = 'update_shelter', 'Request Shelter Information Update'
        UPDATE_PHOTO = 'update_photo', 'Request Photograph Update'
        REMOVE_ANIMAL = 'remove_animal', 'Request Animal Listing Removal'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    conversation = models.ForeignKey(
        Conversation,
        on_delete=models.CASCADE,
        related_name='messages',
    )
    sender = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='sent_shelter_messages',
    )
    content = models.TextField(blank=True)
    request_type = models.CharField(
        max_length=32,
        choices=RequestType.choices,
        default=RequestType.GENERAL,
    )
    related_pet = models.ForeignKey(
        Pet,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='messaging_references',
    )
    related_inquiry = models.ForeignKey(
        'adoptions.AdoptionInquiry',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='messaging_references',
    )
    request_metadata = models.JSONField(default=dict, blank=True)
    client_id = models.CharField(max_length=64, blank=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        db_table = 'messaging_messages'
        ordering = ['created_at']
        constraints = [
            models.UniqueConstraint(
                fields=['conversation', 'sender', 'client_id'],
                condition=~models.Q(client_id=''),
                name='messaging_unique_client_submission',
            ),
        ]

    def __str__(self):
        return f"Message({self.id}, {self.request_type})"


class MessageAttachment(models.Model):
    class FileType(models.TextChoices):
        IMAGE = 'image', 'Image'
        PDF = 'pdf', 'PDF Document'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    message = models.ForeignKey(
        Message,
        on_delete=models.CASCADE,
        related_name='attachments',
    )
    file = models.FileField(
        upload_to=messaging_attachment_path,
        storage=get_private_messaging_storage,
    )
    original_filename = models.CharField(max_length=255)
    file_type = models.CharField(max_length=16, choices=FileType.choices)
    mime_type = models.CharField(max_length=100)
    file_size = models.PositiveIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'messaging_attachments'
        ordering = ['created_at']


class MessageReadState(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    conversation = models.ForeignKey(
        Conversation,
        on_delete=models.CASCADE,
        related_name='read_states',
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='messaging_read_states',
    )
    last_read_message = models.ForeignKey(
        Message,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
    )
    last_read_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = 'messaging_read_states'
        unique_together = ('conversation', 'user')


class ConversationReport(models.Model):
    """Fix 24 chat reports, retaining dormant Fix 25 columns for data compatibility.

    Applied migrations 0005-0008 and their stored records must not be reversed.
    The extra columns and archive models below expose no complaint workflow/API.
    """
    STATUSES = [(v, v.replace('_', ' ').title()) for v in (
        'submitted', 'pending_review', 'under_investigation', 'awaiting_information',
        'resolved', 'dismissed', 'withdrawn')]
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    reference = models.CharField(max_length=40, unique=True, null=True, blank=True)
    conversation = models.ForeignKey(Conversation, on_delete=models.SET_NULL, null=True, blank=True, related_name='reports')
    reporter = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name='reported_conversations')
    shelter = models.ForeignKey(Shelter, on_delete=models.SET_NULL, null=True, related_name='complaints')
    reported_user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='complaints_against')
    target = models.CharField(max_length=12, choices=[('shelter', 'Shelter'), ('user', 'User')], default='shelter')
    reason = models.CharField(max_length=120)
    details = models.TextField(blank=True)
    source = models.CharField(max_length=32, default='chat')
    incident_date = models.DateField(null=True, blank=True)
    related_pet = models.ForeignKey(Pet, on_delete=models.SET_NULL, null=True, blank=True, related_name='complaints')
    related_inquiry = models.ForeignKey('adoptions.AdoptionInquiry', on_delete=models.SET_NULL, null=True, blank=True, related_name='complaints')
    status = models.CharField(max_length=30, choices=STATUSES, default='submitted', db_index=True)
    priority = models.CharField(max_length=10, choices=[('normal', 'Normal'), ('high', 'High'), ('urgent', 'Urgent')], default='normal')
    accuracy_confirmed = models.BooleanField(default=False)
    historical = models.BooleanField(default=False)
    legacy_audit_id = models.PositiveBigIntegerField(null=True, blank=True, unique=True)
    client_id = models.UUIDField(null=True, blank=True)
    fingerprint = models.CharField(max_length=64, blank=True, db_index=True)
    withdrawn_at = models.DateTimeField(null=True, blank=True)
    shared_summary = models.TextField(blank=True)
    shared_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'messaging_conversation_reports'
        ordering = ['-created_at']
        constraints = [models.UniqueConstraint(fields=['reporter', 'client_id'], name='complaint_client_submission')]

class ComplaintEvent(models.Model):
    """Inactive historical storage; retained to preserve existing private data."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    report = models.ForeignKey(ConversationReport, on_delete=models.PROTECT, related_name='events')
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True)
    client_id = models.UUIDField(null=True, blank=True)
    fingerprint = models.CharField(max_length=64, blank=True)
    action = models.CharField(max_length=40)
    text = models.TextField(blank=True)
    visibility = models.CharField(max_length=12, choices=[('reporter', 'Reporter'), ('subject', 'Subject'), ('admin', 'Administrator')])
    status = models.CharField(max_length=30, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at', 'id']
        constraints = [models.UniqueConstraint(fields=['report', 'actor', 'client_id'], name='complaint_action_submission')]


def complaint_evidence_path(instance, filename):
    return f'complaints/{instance.report_id}/{uuid.uuid4().hex}{os.path.splitext(filename)[1].lower()}'


class ComplaintEvidence(models.Model):
    """Inactive private evidence storage; no download or management routes remain."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    report = models.ForeignKey(ConversationReport, on_delete=models.PROTECT, related_name='evidence')
    event = models.ForeignKey(ComplaintEvent, on_delete=models.PROTECT, null=True, blank=True, related_name='evidence')
    file = models.FileField(upload_to=complaint_evidence_path, storage=get_private_messaging_storage, blank=True)
    original_file = models.FileField(upload_to=complaint_evidence_path, storage=get_private_messaging_storage, blank=True)
    original_sha256 = models.CharField(max_length=64, blank=True)
    original_filename = models.CharField(max_length=255, blank=True)
    mime_type = models.CharField(max_length=100, blank=True)
    file_size = models.PositiveIntegerField(default=0)
    message_snapshot = models.JSONField(default=dict, blank=True)
    original_message_id = models.UUIDField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)


class ConversationBlock(models.Model):
    """Inactive historical storage; these rows no longer affect messaging."""
    conversation = models.ForeignKey(Conversation, on_delete=models.CASCADE, related_name='blocks')
    side = models.CharField(max_length=12, choices=[('adopter', 'Adopter'), ('shelter', 'Shelter')])
    initiated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['conversation', 'side'], name='conversation_independent_block')]
