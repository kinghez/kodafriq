from django.db import models
from django.conf import settings

class AuditLog(models.Model):
    class Category(models.TextChoices):
        AUTH = 'AUTH', 'Authentication & Security'
        STAFF_ACTION = 'STAFF_ACTION', 'Staff Operation'
        ADMIN_ACTION = 'ADMIN_ACTION', 'Admin Control Panel'
        VERIFICATION = 'VERIFICATION', 'Credential Verification'
        SUSPENSION = 'SUSPENSION', 'Account Suspension'
        SCORING = 'SCORING', 'Score Weight Calibration'
        MODERATION = 'MODERATION', 'Content Moderation'
        DATA_EXPORT = 'DATA_EXPORT', 'Data Export'
        SYSTEM = 'SYSTEM', 'System Automated Event'

    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='audit_actions'
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='legacy_audit_logs'
    )
    action_category = models.CharField(
        max_length=40,
        choices=Category.choices,
        default=Category.STAFF_ACTION,
        db_index=True
    )
    action = models.CharField(max_length=200, db_index=True)
    target_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='audit_targets'
    )
    target_entity = models.CharField(max_length=100, blank=True, default='')
    target_id = models.CharField(max_length=50, blank=True, default='')
    details = models.TextField(blank=True, default='')
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    device_info = models.CharField(max_length=150, blank=True, default='')
    http_method = models.CharField(max_length=10, blank=True, default='')
    path = models.CharField(max_length=255, blank=True, default='')
    status_code = models.PositiveIntegerField(null=True, blank=True)
    timestamp = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-timestamp']
        verbose_name = 'Audit Log'
        verbose_name_plural = 'Audit Logs'

    def save(self, *args, **kwargs):
        if self.actor and not self.user:
            self.user = self.actor
        elif self.user and not self.actor:
            self.actor = self.user
        super().save(*args, **kwargs)

    def __str__(self):
        actor_name = self.actor.username if self.actor else (self.user.username if self.user else 'System')
        return f"[{self.timestamp:%Y-%m-%d %H:%M}] {self.action} by {actor_name}"


def log_staff_action(actor, action, action_category=AuditLog.Category.STAFF_ACTION, target_user=None, target_entity="", target_id="", details="", request=None):
    """Helper to record staff and admin actions with exact actor, target_user, IP, device, and telemetry context."""
    ip = None
    device_info = ""
    path = ""
    http_method = ""
    if request:
        try:
            from apps.core.utils.geo_device import get_client_ip, parse_device_info
            ip = get_client_ip(request)
            ua = request.META.get('HTTP_USER_AGENT', '') if hasattr(request, 'META') else ''
            device_info = parse_device_info(ua).get('summary', '')
            path = getattr(request, 'path', '') or ""
            http_method = getattr(request, 'method', '') or ""
            request._audit_logged = True
            if not actor and getattr(request, 'user', None) and request.user.is_authenticated:
                actor = request.user
        except Exception:
            pass

    if not ip and actor:
        ip = getattr(actor, 'last_login_ip', None) or getattr(actor, 'registration_ip', None)

    return AuditLog.objects.create(
        actor=actor if actor and actor.is_authenticated else None,
        action_category=action_category,
        action=str(action or "")[:200],
        target_user=target_user,
        target_entity=str(target_entity or "")[:100],
        target_id=str(target_id or "")[:50],
        details=str(details or ""),
        ip_address=ip,
        device_info=str(device_info or "")[:150],
        http_method=str(http_method or "")[:10],
        path=str(path or "")[:255],
        status_code=200
    )


class Notification(models.Model):
    class NotificationType(models.TextChoices):
        CERTIFICATE = 'CERTIFICATE', 'Certificate Earned'
        ASSESSMENT = 'ASSESSMENT', 'Assessment Result'
        SCORE_BOOST = 'SCORE_BOOST', 'Verified Score Update'
        APPLICATION = 'APPLICATION', 'Application Status'
        JOB_MATCH = 'JOB_MATCH', 'Job Opportunity'
        SECURITY = 'SECURITY', 'Security & Account Notice'
        SYSTEM = 'SYSTEM', 'System Notice'

    recipient = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='notifications'
    )
    title = models.CharField(max_length=255)
    message = models.TextField()
    notification_type = models.CharField(
        max_length=30,
        choices=NotificationType.choices,
        default=NotificationType.SYSTEM
    )
    link = models.CharField(max_length=255, blank=True)
    is_read = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"[{self.notification_type}] {self.title} for {self.recipient}"


def send_notification(recipient, title, message, notification_type=Notification.NotificationType.SYSTEM, link="", send_email=True):
    """Helper function to dispatch persistent in-app notifications and trigger email."""
    notif = Notification.objects.create(
        recipient=recipient,
        title=title,
        message=message,
        notification_type=notification_type,
        link=link
    )
    if send_email and getattr(recipient, 'email', None):
        try:
            from apps.core.utils.email import send_kodafriq_email
            send_kodafriq_email(
                subject=title,
                template_name='emails/notification_email.html',
                context={
                    'title': title,
                    'recipient_name': recipient.get_full_name() or recipient.username,
                    'message': message,
                    'action_url': link,
                },
                recipient_list=[recipient.email]
            )
        except Exception:
            pass
    return notif


class Conversation(models.Model):
    class Status(models.TextChoices):
        OPEN = 'OPEN', 'Open'
        CLOSED = 'CLOSED', 'Closed'

    employer = models.ForeignKey(
        'accounts.EmployerProfile',
        on_delete=models.CASCADE,
        related_name='conversations'
    )
    candidate = models.ForeignKey(
        'accounts.CandidateProfile',
        on_delete=models.CASCADE,
        related_name='conversations'
    )
    job = models.ForeignKey(
        'employers.Job',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='conversations'
    )
    subject = models.CharField(max_length=200, default='Direct Candidate Discussion')
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.OPEN
    )
    closed_at = models.DateTimeField(null=True, blank=True)
    closed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='closed_conversations'
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-updated_at']

    def __str__(self):
        return f"Thread: {self.employer.company_name} <-> {self.candidate.full_name} ({self.status})"

    def unread_count_for_user(self, user):
        return self.messages.filter(is_read=False).exclude(sender=user).count()

    def last_message(self):
        return self.messages.order_by('-created_at').first()


class DirectMessage(models.Model):
    conversation = models.ForeignKey(
        Conversation,
        on_delete=models.CASCADE,
        related_name='messages'
    )
    sender = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='sent_direct_messages'
    )
    body = models.TextField()
    is_read = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at']

    def __str__(self):
        return f"Msg by {self.sender.username} in Thread #{self.conversation_id} at {self.created_at:%Y-%m-%d %H:%M}"

class FlaggedMessageLog(models.Model):
    """
    Anti-circumvention audit record:
    Stores messages blocked for containing phone numbers, emails, URLs, handles, or addresses.
    """
    sender = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='flagged_messages'
    )
    recipient = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='received_flagged_attempts'
    )
    conversation = models.ForeignKey(
        Conversation,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='flagged_messages'
    )
    original_body = models.TextField()
    detected_reasons = models.CharField(max_length=255)
    flagged_snippets = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"Circumvention Block: {self.sender.username} -> {self.recipient.username} ({self.detected_reasons})"



class SupportTicket(models.Model):
    class Priority(models.TextChoices):
        NORMAL = 'NORMAL', 'Normal'
        HIGH = 'HIGH', 'High'
        URGENT = 'URGENT', 'Urgent Priority'

    class Status(models.TextChoices):
        OPEN = 'OPEN', 'Open'
        IN_PROGRESS = 'IN_PROGRESS', 'In Progress'
        RESOLVED = 'RESOLVED', 'Resolved'

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='support_tickets'
    )
    name = models.CharField(max_length=150)
    email = models.EmailField()
    category = models.CharField(max_length=100)
    subject = models.CharField(max_length=255)
    priority = models.CharField(
        max_length=20,
        choices=Priority.choices,
        default=Priority.NORMAL
    )
    message = models.TextField()
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.OPEN
    )
    admin_notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"Ticket #{self.id} [{self.priority}]: {self.subject} ({self.status})"


class StaffDashboardAccess(models.Model):
    """
    Role-Based Access Control (RBAC) permission anchor for the Kodafriq Admin Dashboard.
    Enables superusers to configure and assign discrete page permissions to staff members
    via standard Django Admin user permissions or group permissions.
    """
    class Meta:
        managed = False
        default_permissions = ()
        permissions = [
            ("access_notifications", "Can access staff notifications hub"),
            ("access_contracts", "Can access client contracts docket"),
            ("access_disputes", "Can access dispute mediation center"),
            ("access_payments", "Can access payments & payouts command center"),
            ("access_automation", "Can access scheduled automation engine"),
            ("access_analytics", "Can access staff analytics & reports"),
            ("access_broadcasts", "Can access broadcasts & alert center"),
            ("access_security_audit", "Can access security telemetry & audit logs"),
            ("access_growth_os", "Can access GrowthOS acquisition engine"),
        ]
        verbose_name = "Dashboard Page Access Permission"
        verbose_name_plural = "Dashboard Page Access Permissions"
