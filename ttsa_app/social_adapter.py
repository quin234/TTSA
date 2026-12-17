import logging
from allauth.socialaccount.adapter import DefaultSocialAccountAdapter
from allauth.account.utils import user_email, user_field
from allauth.utils import import_callable
from django.conf import settings
from django.contrib.auth import get_user_model
from ttsa_app.models import PlayerProfile

logger = logging.getLogger(__name__)
User = get_user_model()


class SocialAccountAdapter(DefaultSocialAccountAdapter):
    def pre_social_login(self, request, sociallogin):
        # If an account with the same email already exists, auto-link the social account
        # instead of showing the "account already exists" form
        email = sociallogin.account.extra_data.get('email')
        logger.info(f"pre_social_login: email={email}, sociallogin.user={sociallogin.user}")
        if email:
            try:
                user = User.objects.get(email__iexact=email)
                # Link the social account to the existing user
                sociallogin.user = user
                sociallogin.state['process'] = 'login'
                logger.info(f"Auto-linking Google account to existing user: {user.username}")
            except User.DoesNotExist:
                logger.info(f"No existing user found for email {email}, will create new account")

    def save_user(self, request, sociallogin, form=None):
        logger.info(f"save_user: sociallogin.user={sociallogin.user}, form={form}")
        user = super().save_user(request, sociallogin, form=form)

        # Ensure PlayerProfile exists for the user
        PlayerProfile.objects.get_or_create(user=user)
        logger.info(f"Created/retrieved PlayerProfile for user {user.username}")

        return user

    def get_connect_redirect_url(self, request, socialaccount):
        # Preserve the next parameter if present
        next_url = request.GET.get('next')
        if next_url:
            return next_url
        return super().get_connect_redirect_url(request, socialaccount)
