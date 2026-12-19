from django.db.models import Q
from apps.dashboard.models import DirectMessage

def notification_context(request):
    """
    Context processor to inject unread notification count, unread message count,
    recent notifications, and per-admin GrowthOS tab counters into templates.
    """
    empty_gos_tabs = {'contacts': 0, 'discovery': 0, 'outreach': 0}
    if not hasattr(request, 'user') or not request.user.is_authenticated:
        return {
            'unread_notifications_count': 0,
            'unread_messages_count': 0,
            'recent_notifications': [],
            'gos_tab_notifications': empty_gos_tabs,
        }

    user = request.user
    unread_notifications_count = user.notifications.filter(is_read=False).count()
    recent = user.notifications.all()[:5]

    unread_messages_count = DirectMessage.objects.filter(
        is_read=False
    ).exclude(
        sender=user
    ).filter(
        Q(conversation__employer__user=user) | Q(conversation__candidate__user=user)
    ).count()

    gos_tab_notifications = empty_gos_tabs
    if getattr(request, 'path', '').startswith('/growth-os/'):
        try:
            from apps.growth_os.services.tab_notifications import get_growth_os_tab_notifications
            gos_tab_notifications = get_growth_os_tab_notifications(user)
        except Exception:
            gos_tab_notifications = empty_gos_tabs

    return {
        'unread_notifications_count': unread_notifications_count,
        'unread_messages_count': unread_messages_count,
        'recent_notifications': recent,
        'gos_tab_notifications': gos_tab_notifications,
    }
