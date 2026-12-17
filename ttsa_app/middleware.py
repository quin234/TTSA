"""Middleware enforcing profile completion for paying tournament players."""

from django.contrib import messages
from django.shortcuts import redirect


class PaidPlayerNameRequiredMiddleware:
    """Redirect users who paid for a tournament but haven't set their
    first/last name to the settings page until they complete it.

    Names are used as the player_name in tournament registrations and
    pairings, so they must not be blank for paying players.
    """

    EXEMPT_PREFIXES = (
        '/settings',
        '/login',
        '/signup',
        '/logout',
        '/api/',
        '/admin/',
        '/static/',
        '/media/',
        '/ttsa-admin',
        '/accounts/',
    )

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = getattr(request, 'user', None)
        if user is not None and user.is_authenticated and not user.is_ttsa_admin:
            has_names = bool((user.first_name or '').strip() and (user.last_name or '').strip())
            if not has_names and not request.path.startswith(self.EXEMPT_PREFIXES):
                from ttsaadmin.models import TournamentPayment
                if TournamentPayment.objects.filter(user=user, status='completed').exists():
                    messages.info(
                        request,
                        'Please add your first and last name to complete your tournament registration.'
                    )
                    return redirect('settings')
        return self.get_response(request)
