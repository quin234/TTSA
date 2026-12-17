from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth import login, authenticate, update_session_auth_hash
from django.contrib.auth.forms import UserCreationForm, PasswordChangeForm
from .forms import CustomUserCreationForm, PlayerPlusApplicationForm, ProfileForm
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.http import JsonResponse, HttpResponseForbidden
from django.utils import timezone
from datetime import timedelta
from functools import wraps
from django.db import models, transaction, IntegrityError
from django.db.models import Q, Max, F
from django.views.decorators.csrf import ensure_csrf_cookie, csrf_exempt
from django.views.csrf import csrf_failure as default_csrf_failure
from django.views.decorators.http import require_POST, require_GET
from django.views.decorators.cache import never_cache
from django.core.paginator import Paginator
from django.core.exceptions import ValidationError
from django.contrib.auth.password_validation import validate_password
from django.utils.crypto import salted_hmac
import logging
import hashlib
import random
import json
import secrets
import string
from django.conf import settings as django_settings
from django.core.cache import cache
from .decorators import rate_limit
from .models import (
    User, PlayerProfile, OrganizerProfile, PlayerPlusApplication, Achievement, PlayerAchievement, ChessGame,
    Lesson, PlayerLesson, Puzzle,	PlayerPuzzle,
    MultiplayerGame, GameMove, VideoLesson, GuestSession
)
from ttsaadmin.models import Tournament, TournamentPlayer, TournamentGame, TournamentRound, TournamentStanding, TournamentTeam
from ttsaadmin.forms import TournamentForm
from ttsaadmin.pairing_manager import get_pairing_manager
from ttsaadmin.pairing_converter import PairingDataConverter
from .stockfish_service import stockfish_service, DifficultyLevel
from .stockfish_config import get_difficulty_config
from .pdf_utils import (
    tournament_pairings_pdf,
    tournament_players_pdf,
    tournament_standings_pdf,
)

from elote import Glicko2Competitor

ELO_K_FACTOR = 32


def calculate_elo_change(player_rating, opponent_rating, result):
    """Return the Elo rating change for a single game (for computer games)."""
    score = {'win': 1, 'draw': 0.5, 'loss': 0}.get(result, 0.5)
    expected = 1 / (1 + 10 ** ((opponent_rating - player_rating) / 400))
    return round(ELO_K_FACTOR * (score - expected))


logger = logging.getLogger(__name__)


# Custom decorator for social features that require authentication
def login_required_with_message(view_func):
    @wraps(view_func)
    def _wrapped_view(request, *args, **kwargs):
        if not request.user.is_authenticated:
            messages.info(request, 'This feature requires an account. Sign up to connect with friends, join tournaments, and access all social features!')
            return redirect('signup')
        return view_func(request, *args, **kwargs)
    return _wrapped_view


# Decorator for views that require tournament management permissions
def tournament_manager_required(view_func):
    @wraps(view_func)
    def _wrapped_view(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return JsonResponse({'success': False, 'error': 'Authentication required'}, status=401)
        if not request.user.can_manage_tournaments:
            return JsonResponse({'success': False, 'error': 'You do not have permission to manage tournaments. Upgrade to PLAYER_PLUS to create and manage tournaments.'}, status=403)
        return view_func(request, *args, **kwargs)
    return _wrapped_view


def can_manage_tournament_object(user, tournament):
    """Check if a user can manage a specific tournament. Admins can manage all;
    Player Plus users can only manage tournaments they created."""
    if not user.is_authenticated:
        return False
    if user.is_ttsa_admin:
        return True
    return user.is_player_plus and tournament.created_by == user


def player_plus_tournament_access(view_func):
    """Decorator ensuring the user can manage the tournament in the URL."""
    @wraps(view_func)
    def _wrapped_view(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect('login')
        if not request.user.can_manage_tournaments:
            messages.error(request, 'You do not have permission to manage tournaments.')
            return redirect('tournaments')
        tournament_id = kwargs.get('tournament_id')
        if tournament_id:
            tournament = get_object_or_404(Tournament, id=tournament_id)
            if not can_manage_tournament_object(request.user, tournament):
                messages.error(request, 'You do not have permission to manage this tournament.')
                return redirect('player_tournament_list')
        return view_func(request, *args, **kwargs)
    return _wrapped_view


def home(request):
    # Permanent redirect to chess game page - ensures search engines index /game/ as the landing page
    return redirect('chess_game', permanent=True)




@ensure_csrf_cookie
def chess_game(request):
    difficulty = request.GET.get('difficulty', 'intermediate')
    
    # Handle both authenticated and guest users
    if request.user.is_authenticated:
        profile = request.user.playerprofile
        is_guest = False
    else:
        profile = None
        is_guest = True
    
    # Get current difficulty info - three learner-focused levels
    difficulty_info = {
        'beginner': {'name': 'Beginner'},
        'intermediate': {'name': 'Intermediate'},
        'master': {'name': 'Master'}
    }

    current_difficulty = difficulty_info.get(difficulty, difficulty_info['intermediate'])

    context = {
        'profile': profile,
        'is_guest': is_guest,
        'difficulty': difficulty,
        'current_difficulty_name': current_difficulty['name'],
        'difficulty_levels': difficulty_info
    }
    return render(request, 'ttsa_app/chess_game.html', context)


def video_lessons(request):
    return render(request, 'ttsa_app/app.html', _merged_app_context(request, 'videos', count_video_view=True))


@login_required
def settings_view(request):
    profile = request.user.playerprofile

    if request.method == 'POST':
        form = ProfileForm(request.POST, request.FILES, instance=profile)
        if form.is_valid():
            form.save()
            messages.success(request, 'Settings updated successfully!')
            return redirect('settings')
        for field, errors in form.errors.items():
            for error in errors:
                messages.error(request, error)
        return redirect('settings')

    context = _merged_app_context(request, 'settings')
    context['profile'] = profile
    return render(request, 'ttsa_app/app.html', context)


@login_required
@rate_limit(rate='5/m')
def change_username(request):
    if request.method == 'POST':
        new_username = request.POST.get('new_username', '').strip()
        password = request.POST.get('password', '')

        if not new_username or len(new_username) < 3 or len(new_username) > 150:
            messages.error(request, 'Username must be between 3 and 150 characters.')
            return redirect('settings')

        # Verify current password
        user = authenticate(request, username=request.user.username, password=password)
        if user is None:
            messages.error(request, 'Current password is incorrect.')
            return redirect('settings')

        # Check if username is already taken
        if User.objects.filter(username=new_username).exclude(pk=user.pk).exists():
            messages.error(request, 'Username is already taken.')
            return redirect('settings')

        # Change username
        user.username = new_username
        user.save()
        
        # Update the session to reflect the new username
        update_session_auth_hash(request, user)
        
        messages.success(request, 'Username changed successfully!')
        return redirect('settings')

    return redirect('settings')


@login_required
@rate_limit(rate='5/m')
def change_password(request):
    if request.method == 'POST':
        current_password = request.POST.get('current_password')
        new_password = request.POST.get('new_password')
        confirm_password = request.POST.get('confirm_password')

        # Verify current password
        user = authenticate(request, username=request.user.username, password=current_password)
        if user is None:
            messages.error(request, 'Current password is incorrect.')
            return redirect('settings')

        # Check if new passwords match
        if new_password != confirm_password:
            messages.error(request, 'New passwords do not match.')
            return redirect('settings')

        # Validate the new password against configured validators
        try:
            validate_password(new_password, user)
        except ValidationError as e:
            for error in e.messages:
                messages.error(request, error)
            return redirect('settings')

        # Change password
        user.set_password(new_password)
        user.save()
        update_session_auth_hash(request, user)
        messages.success(request, 'Password changed successfully!')
        return redirect('settings')

    return redirect('settings')


@login_required
def apply_player_plus(request):
    """View for a player to apply to become PLAYER_PLUS. Application is reviewed by an admin."""
    if request.method == 'POST':
        user = request.user
        
        if user.role != 'player':
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return JsonResponse({'success': False, 'error': 'Only regular players can apply for Player Plus.'}, status=403)
            messages.error(request, 'Only regular players can apply for Player Plus.')
            return redirect('settings')
        
        # Only one pending application at a time
        if PlayerPlusApplication.objects.filter(user=user, status='pending').exists():
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return JsonResponse({'success': False, 'error': 'You already have a pending application.'}, status=400)
            messages.warning(request, 'You already have a pending Player Plus application.')
            return redirect('settings')
        
        form = PlayerPlusApplicationForm(request.POST)
        if form.is_valid():
            application = form.save(commit=False)
            application.user = user
            application.status = 'pending'
            application.save()
            
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return JsonResponse({
                    'success': True,
                    'message': 'Your Player Plus application has been submitted for review.',
                })
            messages.success(request, 'Your Player Plus application has been submitted for review.')
        else:
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return JsonResponse({'success': False, 'error': 'Please provide full name and phone number.', 'errors': form.errors}, status=400)
            messages.error(request, 'Please provide full name and phone number.')
        
        return redirect('settings')
    
    return redirect('settings')


@login_required
def user_role_api(request):
    """API endpoint to get current user's role and permissions."""
    user = request.user
    return JsonResponse({
        'success': True,
        'role': user.role,
        'is_player': user.is_player,
        'is_player_plus': user.is_player_plus,
        'is_ttsa_admin': user.is_ttsa_admin,
        'can_manage_tournaments': user.can_manage_tournaments,
    })


def csrf_failure_view(request, reason=""):
    """Redirect stale browser form POSTs back to the page with a fresh CSRF
    token instead of showing the bare 403 page.

    Tokens go stale when the login page sits open in another tab while a
    login elsewhere rotates the token, or when the session expires between
    page load and submit.
    """
    if request.method == 'POST' and request.path.startswith(('/login', '/signup')):
        messages.error(request, 'Your session expired. Please try again.')
        return redirect(request.get_full_path())
    return default_csrf_failure(request, reason=reason)


@never_cache
def login_view(request):
    tournament_id = request.GET.get('tournament_id') or request.POST.get('tournament_id')
    tournament_slug = request.GET.get('tournament_slug') or request.POST.get('tournament_slug')
    
    if request.method == 'POST':
        credentials = request.POST.get('username', '').strip()
        password = request.POST.get('password')
        user = authenticate(request, username=credentials, password=password)

        # Fall back to email lookup so users can log in with either email or username
        if user is None and '@' in credentials:
            account = User.objects.filter(email__iexact=credentials).first()
            if account:
                user = authenticate(request, username=account.username, password=password)

        if user is not None:
            login(request, user)
            messages.success(request, f'Welcome back, {user.username}!')

            # Redirect TTSA admins to admin dashboard
            if user.is_ttsa_admin:
                return redirect('admin_dashboard')

            # Redirect to tournament detail page or tournaments list with preserved tournament info
            if tournament_slug:
                return redirect(f'/tournaments/{tournament_slug}/')
            elif tournament_id:
                return redirect(f'/tournaments/?tournament_id={tournament_id}')
            return redirect('tournaments')
        else:
            messages.error(request, 'Invalid username or password.')

    return render(request, 'ttsa_app/login.html', {
        'tournament_id': tournament_id,
        'tournament_slug': tournament_slug
    })


# ---------------- SMS password reset ----------------

_PWD_RESET_TTL = 600          # OTP valid for 10 minutes
_PWD_RESET_COOLDOWN = 60      # seconds between resend requests
_PWD_RESET_MAX_ATTEMPTS = 5


def _pwd_reset_cache_key(user_id):
    return f'pwdreset:{user_id}'


def _pwd_reset_otp_hash(otp, user_id):
    return hashlib.sha256(f'{otp}:{user_id}:{django_settings.SECRET_KEY}'.encode()).hexdigest()


def _find_user_for_password_reset(identifier):
    identifier = (identifier or '').strip()
    if not identifier:
        return None
    if '@' in identifier:
        return User.objects.filter(email__iexact=identifier, is_active=True).first()
    return User.objects.filter(username__iexact=identifier, is_active=True).first()


def _request_json(request):
    try:
        if request.body:
            return json.loads(request.body)
    except json.JSONDecodeError:
        pass
    return request.POST.dict() if request.POST else {}


@require_POST
@rate_limit(rate='5/m')
def password_reset_request(request):
    """Send a 6-digit reset code via SMS to the phone on the user's profile."""
    data = _request_json(request)
    identifier = (data.get('identifier') or '').strip()
    user = _find_user_for_password_reset(identifier)

    # Do not reveal whether the account exists
    if not user:
        return JsonResponse({
            'success': True,
            'message': 'If an account exists for that email or username, a reset code has been sent to the phone on file.'
        })

    profile = getattr(user, 'playerprofile', None)
    phone = getattr(profile, 'phone_number', '') if profile else ''
    if not phone:
        return JsonResponse({
            'success': False,
            'error': 'No phone number is linked to this account. Please contact support.'
        }, status=400)

    key = _pwd_reset_cache_key(user.id)
    now = timezone.now().timestamp()
    existing = cache.get(key) or {}
    if existing.get('sent_at') and now - existing['sent_at'] < _PWD_RESET_COOLDOWN:
        return JsonResponse({
            'success': False,
            'error': 'Please wait a moment before requesting another code.'
        }, status=429)

    otp = f'{secrets.randbelow(1000000):06d}'
    cache.set(key, {
        'otp_hash': _pwd_reset_otp_hash(otp, user.id),
        'sent_at': now,
        'expires_at': now + _PWD_RESET_TTL,
        'attempts': 0,
    }, _PWD_RESET_TTL)

    try:
        from ttsaadmin.eleza_sms_service import get_eleza_sms_service
        service = get_eleza_sms_service()
        if not service:
            raise RuntimeError('SMS service not configured')
        service.send_transactional_sms(
            phone_number=phone,
            message=(
                f'TTSA: Your password reset code is {otp}. '
                f'Valid for 10 minutes. Do not share it with anyone.'
            ),
        )
    except Exception as e:
        logger.error(f'Password reset SMS failed for user {user.id}: {e}')
        cache.delete(key)
        return JsonResponse({
            'success': False,
            'error': 'Could not send the SMS right now. Please try again.'
        }, status=500)

    return JsonResponse({
        'success': True,
        'message': f'Code sent to the phone ending in {phone[-4:]}',
    })


@require_POST
@rate_limit(rate='10/m')
def password_reset_confirm(request):
    """Verify the SMS code and set a new password."""
    data = _request_json(request)
    identifier = (data.get('identifier') or '').strip()
    otp = (data.get('otp') or '').strip()
    password = data.get('password') or ''
    password_confirm = data.get('password_confirm') or ''

    if not otp or not password:
        return JsonResponse({'success': False, 'error': 'Code and new password are required.'}, status=400)
    if password != password_confirm:
        return JsonResponse({'success': False, 'error': 'Passwords do not match.'}, status=400)

    user = _find_user_for_password_reset(identifier)
    if not user:
        return JsonResponse({'success': False, 'error': 'Invalid or expired reset code.'}, status=400)

    key = _pwd_reset_cache_key(user.id)
    entry = cache.get(key)
    if not entry:
        return JsonResponse({'success': False, 'error': 'Invalid or expired reset code. Request a new one.'}, status=400)

    attempts = entry.get('attempts', 0)
    if attempts >= _PWD_RESET_MAX_ATTEMPTS:
        cache.delete(key)
        return JsonResponse({'success': False, 'error': 'Too many attempts. Request a new code.'}, status=429)

    entry['attempts'] = attempts + 1
    remaining = max(int(entry.get('expires_at', 0) - timezone.now().timestamp()), 1)
    cache.set(key, entry, remaining)

    if not secrets.compare_digest(entry.get('otp_hash', ''), _pwd_reset_otp_hash(otp, user.id)):
        return JsonResponse({'success': False, 'error': 'Incorrect code. Please try again.'}, status=400)

    try:
        validate_password(password, user)
    except ValidationError as e:
        return JsonResponse({'success': False, 'error': ' '.join(e.messages)}, status=400)

    user.set_password(password)
    user.save(update_fields=['password'])
    cache.delete(key)
    logger.info(f'Password reset completed for user {user.id}')
    return JsonResponse({'success': True, 'message': 'Password updated. You can now log in.'})


@never_cache
@rate_limit(rate='10/m')
def signup(request):
    tournament_id = request.GET.get('tournament_id') or request.POST.get('tournament_id')
    tournament_slug = request.GET.get('tournament_slug') or request.POST.get('tournament_slug')
    
    if request.method == 'POST':
        form = CustomUserCreationForm(request.POST)
        if form.is_valid():
            user = form.save()
            
            # Create player profile (use get_or_create to handle existing profiles)
            profile, created = PlayerProfile.objects.get_or_create(user=user)
            
            # Handle guest progress transfer
            guest_data = request.POST.get('guest_transfer_data')
            if guest_data:
                try:
                    guest_progress = json.loads(guest_data)
                    
                    # Transfer guest progress to new account
                    if 'guest_data' in guest_progress:
                        data = guest_progress['guest_data']
                        profile.rating = data.get('current_rating', 800)
                        profile.coins = data.get('coins', 100)
                        profile.experience_points = data.get('experience_points', 0)
                        profile.level = data.get('level', 1)
                        profile.learning_streak = data.get('learning_streak', 0)
                        profile.save()
                        
                        # Transfer completed lessons
                        for lesson_id in data.get('completed_lessons', []):
                            try:
                                lesson = Lesson.objects.get(id=lesson_id)
                                PlayerLesson.objects.create(
                                    player=profile,
                                    lesson=lesson,
                                    completed=True,
                                    score=100,
                                    completed_at=timezone.now()
                                )
                            except Lesson.DoesNotExist:
                                pass
                        
                        # Transfer solved puzzles
                        for puzzle_id in data.get('solved_puzzles', []):
                            try:
                                puzzle = Puzzle.objects.get(id=puzzle_id)
                                PlayerPuzzle.objects.create(
                                    player=profile,
                                    puzzle=puzzle,
                                    solved=True,
                                    solved_at=timezone.now()
                                )
                            except Puzzle.DoesNotExist:
                                pass
                        
                        messages.success(request, f'Account created for {user.username}! Your guest progress has been transferred.')
                except (json.JSONDecodeError, KeyError) as e:
                    messages.warning(request, f'Account created for {user.username}, but we could not transfer your guest progress.')
            else:
                messages.success(request, f'Account created for {user.username}!')
            
            login(request, user)
            
            # Redirect to tournament detail page or tournaments list with preserved tournament info
            if tournament_slug:
                return redirect(f'/tournaments/{tournament_slug}/')
            elif tournament_id:
                return redirect(f'/tournaments/?tournament_id={tournament_id}')
            return redirect('tournaments')
    else:
        form = CustomUserCreationForm()
    
    return render(request, 'ttsa_app/signup.html', {
        'form': form, 
        'tournament_id': tournament_id,
        'tournament_slug': tournament_slug
    })


# API Views
@require_POST
def save_game(request):
    # Handle both authenticated and guest users
    if request.user.is_authenticated:
        profile = request.user.playerprofile
        is_guest = False
    else:
        profile = None
        is_guest = True

    data = request.POST

    if is_guest:
        # For guests, just return success without saving to database
        # Progress will be saved in localStorage
        return JsonResponse({'success': True, 'guest': True, 'message': 'Game saved locally'})

    result = data.get('result', 'ongoing')
    is_rated = data.get('is_rated', 'false').lower() == 'true'

    with transaction.atomic():
        game = ChessGame.objects.create(
            player=profile,
            player_color=data.get('player_color', 'white'),
            difficulty_level=data.get('difficulty', 'beginner'),
            pgn=data.get('pgn', ''),
            result=result,
            is_rated=is_rated,
            moves_count=int(data.get('moves_count', 0)),
            time_elapsed=timedelta(seconds=int(data.get('time_elapsed', 0)))
        )

        rating_change = 0
        if is_rated and result in ('win', 'draw', 'loss'):
            opponent_rating = get_difficulty_config(game.difficulty_level).get('elo_target', 1500)
            rating_change = calculate_elo_change(profile.ai_rating, opponent_rating, result)
            profile.ai_rating = max(0, profile.ai_rating + rating_change)
            # Keep the canonical rating in sync so it updates in the admin
            # players list, tournament seeding and player search as well.
            profile.rating = max(0, profile.rating + rating_change)

        # Update coins / experience regardless of rated status
        if result == 'win':
            profile.coins += 10
            profile.experience_points += 50
        elif result == 'draw':
            profile.coins += 5
            profile.experience_points += 25
        elif result == 'loss':
            profile.experience_points += 10

        profile.last_played = timezone.now().date()
        profile.save()

        return JsonResponse({
            'success': True,
            'game_id': game.id,
            'guest': False,
            'new_rating': profile.ai_rating,
            'rating_change': rating_change,
        })

    return JsonResponse({'success': False}, status=400)


@require_POST
def complete_lesson(request, lesson_id):
    # Handle both authenticated and guest users
    if request.user.is_authenticated:
        profile = request.user.playerprofile
        is_guest = False
    else:
        profile = None
        is_guest = True

    lesson = get_object_or_404(Lesson, id=lesson_id)

    if is_guest:
        # For guests, just return success without saving to database
        # Progress will be saved in localStorage
        return JsonResponse({'success': True, 'guest': True, 'coins': lesson.points_reward, 'message': 'Lesson completed locally'})

    with transaction.atomic():
        player_lesson, created = PlayerLesson.objects.select_for_update().get_or_create(
            player=profile, lesson=lesson
        )

        if not player_lesson.completed:
            player_lesson.completed = True
            player_lesson.score = int(request.POST.get('score', 100))
            player_lesson.completed_at = timezone.now()
            player_lesson.save()

            # Award coins and experience
            profile.coins += lesson.points_reward
            profile.experience_points += lesson.points_reward * 2
            profile.last_played = timezone.now().date()
            profile.save()

    # Check for lesson-related achievements outside the transaction
    if player_lesson.completed:
        check_lesson_achievements(profile)
        return JsonResponse({'success': True, 'guest': False, 'coins': lesson.points_reward})

    return JsonResponse({'success': False, 'message': 'Lesson already completed'})


def check_lesson_achievements(profile):
    """Check and award lesson-related achievements"""
    completed_lessons_count = PlayerLesson.objects.filter(player=profile, completed=True).count()
    
    # Check for lesson completion achievements
    achievement_milestones = {
        5: 'Chess Student',
        10: 'Dedicated Learner',
        25: 'Chess Scholar',
        50: 'Chess Master'
    }
    
    for milestone, achievement_name in achievement_milestones.items():
        if completed_lessons_count >= milestone:
            try:
                achievement = Achievement.objects.get(name=achievement_name, category='lessons')
                PlayerAchievement.objects.get_or_create(
                    player=profile,
                    achievement=achievement,
                    defaults={'progress': 100}
                )
            except Achievement.DoesNotExist:
                # Create achievement if it doesn't exist
                Achievement.objects.create(
                    name=achievement_name,
                    description=f'Complete {milestone} lessons',
                    icon='📚',
                    points=milestone * 2,
                    category='lessons'
                )


@require_GET
def lesson_progress(request):
    """API endpoint to get lesson progress for a user"""
    if not request.user.is_authenticated:
        return JsonResponse({'success': False, 'error': 'Authentication required'}, status=401)

    profile = request.user.playerprofile
    completed_lessons = PlayerLesson.objects.filter(
        player=profile,
        completed=True
    ).select_related('lesson')

    total_lessons = Lesson.objects.count()

    lessons_data = []
    for player_lesson in completed_lessons:
        lessons_data.append({
            'id': player_lesson.lesson.id,
            'title': player_lesson.lesson.title,
            'category': player_lesson.lesson.category,
            'difficulty': player_lesson.lesson.difficulty,
            'score': player_lesson.score,
            'completed_at': player_lesson.completed_at.isoformat() if player_lesson.completed_at else None,
            'points_reward': player_lesson.lesson.points_reward
        })

    return JsonResponse({
        'success': True,
        'completed_lessons': lessons_data,
        'total_completed': len(lessons_data),
        'total_lessons': total_lessons,
        'progress_percentage': round((len(lessons_data) / total_lessons * 100) if total_lessons > 0 else 0, 2)
    })


@require_GET
def lesson_recommendations(request):
    """API endpoint to get recommended lessons based on user progress"""
    if not request.user.is_authenticated:
        return JsonResponse({'success': False, 'error': 'Authentication required'}, status=401)

    profile = request.user.playerprofile

    # Get completed lesson IDs
    completed_lesson_ids = PlayerLesson.objects.filter(
        player=profile,
        completed=True
    ).values_list('lesson_id', flat=True)

    # Get incomplete lessons, ordered by difficulty and category
    recommended_lessons = Lesson.objects.exclude(
        id__in=completed_lesson_ids
    ).order_by('difficulty', 'order', 'category')[:5]

    lessons_data = []
    for lesson in recommended_lessons:
        lessons_data.append({
            'id': lesson.id,
            'title': lesson.title,
            'description': lesson.description,
            'category': lesson.category,
            'difficulty': lesson.difficulty,
            'points_reward': lesson.points_reward
        })

    return JsonResponse({
        'success': True,
        'recommended_lessons': lessons_data
    })


@require_POST
def solve_puzzle(request, puzzle_id):
    # Handle both authenticated and guest users
    if request.user.is_authenticated:
        profile = request.user.playerprofile
        is_guest = False
    else:
        profile = None
        is_guest = True

    puzzle = get_object_or_404(Puzzle, id=puzzle_id)

    if is_guest:
        # For guests, just return success without saving to database
        # Progress will be saved in localStorage
        coins = 5 if puzzle.difficulty == 'beginner' else 10
        return JsonResponse({'success': True, 'guest': True, 'coins': coins, 'message': 'Puzzle solved locally'})

    with transaction.atomic():
        player_puzzle, created = PlayerPuzzle.objects.select_for_update().get_or_create(
            player=profile, puzzle=puzzle
        )

        solution = request.POST.get('solution', '')
        if solution == puzzle.solution and not player_puzzle.solved:
            player_puzzle.solved = True
            player_puzzle.solved_at = timezone.now()
            player_puzzle.save()

            # Award coins and experience
            coins = 5 if puzzle.difficulty == 'beginner' else 10
            profile.coins += coins
            profile.experience_points += coins * 2
            profile.save()

            return JsonResponse({'success': True, 'guest': False, 'coins': coins})

        player_puzzle.attempts += 1
        player_puzzle.save()

    return JsonResponse({'success': False, 'attempts': player_puzzle.attempts})


@require_POST
def stockfish_move(request):
    """API endpoint to get best move from Stockfish engine"""
    try:
        # Get parameters from request
        fen = request.POST.get('fen', '')
        difficulty_str = request.POST.get('difficulty', 'intermediate')

        if not fen:
            return JsonResponse({'success': False, 'error': 'No FEN provided'}, status=400)

        # Map difficulty string to enum (only the three Play vs Computer levels)
        difficulty_map = {
            'beginner': DifficultyLevel.BEGINNER,
            'intermediate': DifficultyLevel.INTERMEDIATE,
            'master': DifficultyLevel.MASTER
        }

        difficulty = difficulty_map.get(difficulty_str.lower(), DifficultyLevel.INTERMEDIATE)

        # Check if Stockfish is available
        if not stockfish_service.is_engine_available():
            return JsonResponse({
                'success': False,
                'error': 'Stockfish engine not available',
                'fallback': True
            }, status=503)

        # Start engine if not running
        if not stockfish_service.is_engine_ready():
            if not stockfish_service.start_engine():
                return JsonResponse({
                    'success': False,
                    'error': 'Failed to start Stockfish engine',
                    'fallback': True
                }, status=503)

        # Get best move from Stockfish
        best_move = stockfish_service.get_best_move(fen, difficulty)

        if best_move:
            return JsonResponse({
                'success': True,
                'move': best_move,
                'engine': 'stockfish',
                'difficulty': difficulty.value
            })
        else:
            return JsonResponse({
                'success': False,
                'error': 'No best move found',
                'fallback': True
            }, status=500)

    except Exception as e:
        return JsonResponse({
            'success': False,
            'error': str(e),
            'fallback': True
        }, status=500)


# Multiplayer Game Views
MULTIPLAYER_TIME_CONTROLS = {
    '1+0': ('bullet', 60, 0),
    '2+1': ('bullet', 120, 1),
    '3+2': ('blitz', 180, 2),
    '5+0': ('blitz', 300, 0),
    '5+3': ('blitz', 300, 3),
    '10+0': ('rapid', 600, 0),
    '15+10': ('rapid', 900, 10),
    '30+0': ('rapid', 1800, 0),
}

MULTIPLAYER_COLOR_PREFERENCES = {'white', 'black', 'random'}
MULTIPLAYER_CREATION_MODES = {'share', 'lobby'}
LOBBY_FALLBACK_MIN_SECONDS = 10
LOBBY_FALLBACK_MAX_SECONDS = 20
STOCKFISH_BOT_USERNAME = 'ttsa-stockfish-bot'
GUEST_TOKEN_SESSION_KEY = 'multiplayer_guest_token'
GUEST_SESSION_LIFETIME = timedelta(days=7)


def guest_token_digest(token):
    return salted_hmac('multiplayer-guest-session', token).hexdigest()


def normalize_guest_name(value):
    if not isinstance(value, str):
        return None
    name = ' '.join(value.split())
    if not 3 <= len(name) <= 24 or not all(character.isalnum() or character in ' _-' for character in name):
        return None
    return name


def get_multiplayer_player(request, guest_name=None):
    if request.user.is_authenticated:
        return request.user

    token = request.session.get(GUEST_TOKEN_SESSION_KEY)
    if token:
        guest_session = GuestSession.objects.select_related('user').filter(
            token_digest=guest_token_digest(token),
            expires_at__gt=timezone.now(),
        ).first()
        if guest_session:
            if guest_name and guest_name != guest_session.display_name:
                guest_session.display_name = guest_name
                guest_session.save(update_fields=['display_name'])
            return guest_session.user

    request.session.cycle_key()
    for _ in range(5):
        token = secrets.token_urlsafe(32)
        generated_name = f'Guest-{token[:6].upper()}'
        try:
            with transaction.atomic():
                guest_user = User(username=f'guest-{token[:16]}', is_active=False)
                guest_user.set_unusable_password()
                guest_user.save()
                GuestSession.objects.create(
                    user=guest_user,
                    token_digest=guest_token_digest(token),
                    display_name=guest_name or generated_name,
                    expires_at=timezone.now() + GUEST_SESSION_LIFETIME,
                )
            request.session[GUEST_TOKEN_SESSION_KEY] = token
            request.session.set_expiry(GUEST_SESSION_LIFETIME)
            return guest_user
        except IntegrityError:
            continue
    raise RuntimeError('Unable to start a guest session')


def multiplayer_player_name(player):
    try:
        player.guest_session
        return 'Anonymus'
    except GuestSession.DoesNotExist:
        return player.username


def multiplayer_player_profile(player):
    try:
        if player.guest_session:
            return type('obj', (object,), {'rating': 'Guest', 'avatar': type('obj', (object,), {'url': ''})()})
    except GuestSession.DoesNotExist:
        pass
    try:
        return player.playerprofile
    except PlayerProfile.DoesNotExist:
        return PlayerProfile.objects.create(user=player)


def multiplayer_game_type(initial_time):
    if initial_time <= 120:
        return 'bullet'
    if initial_time <= 600:
        return 'blitz'
    return 'rapid'


def assign_multiplayer_opponent(game, opponent):
    creator = game.white_player
    if game.color_preference == 'black':
        game.white_player = opponent
        game.black_player = creator
    elif game.color_preference != 'white' and not random.choice([True, False]):
        game.white_player = opponent
        game.black_player = creator
    else:
        game.white_player = creator
        game.black_player = opponent
    game.status = 'playing'
    game.started_at = timezone.now()
    game.white_time = game.initial_time
    game.black_time = game.initial_time
    game.active_clock = 'white'
    game.last_move_timestamp = None
    game.save()


def get_stockfish_player():
    stockfish_player, created = User.objects.get_or_create(
        username=STOCKFISH_BOT_USERNAME,
        defaults={'is_active': False, 'role': 'player'},
    )
    if created:
        stockfish_player.set_unusable_password()
        stockfish_player.save(update_fields=['password'])
    return stockfish_player


def start_stockfish_lobby_game(game):
    stockfish_player = get_stockfish_player()
    game.black_player = stockfish_player
    game.has_stockfish_opponent = True
    game.status = 'playing'
    game.started_at = timezone.now()
    game.white_time = game.initial_time
    game.black_time = game.initial_time
    game.active_clock = 'white'
    game.last_move_timestamp = None
    game.save()


@ensure_csrf_cookie
def multiplayer_create(request):
    """Render the game creation page"""
    return render(request, 'ttsa_app/app.html', _merged_app_context(request, 'multiplayer'))


@require_POST
@rate_limit(rate='10/m')
def multiplayer_create_api(request):
    """Create a private multiplayer game for an allowed time control."""
    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({'success': False, 'error': 'Invalid request data'}, status=400)

    guest_name = None
    if not request.user.is_authenticated and 'guest_name' in data:
        guest_name = normalize_guest_name(data.get('guest_name'))
        if guest_name is None:
            return JsonResponse({'success': False, 'error': 'Use 3–24 letters, numbers, spaces, hyphens, or underscores for your guest name'}, status=400)
    try:
        player = get_multiplayer_player(request, guest_name)
    except RuntimeError:
        return JsonResponse({'success': False, 'error': 'Unable to start a guest session'}, status=503)

    time_control = data.get('time_control')
    color_preference = data.get('color_preference', 'random')
    creation_mode = data.get('creation_mode', 'share')
    if color_preference not in MULTIPLAYER_COLOR_PREFERENCES:
        return JsonResponse({'success': False, 'error': 'Invalid color preference'}, status=400)
    if creation_mode not in MULTIPLAYER_CREATION_MODES:
        return JsonResponse({'success': False, 'error': 'Invalid creation mode'}, status=400)

    settings = MULTIPLAYER_TIME_CONTROLS.get(time_control)
    if settings:
        game_type, initial_time, increment_seconds = settings
    elif data.get('is_custom') is True:
        initial_minutes = data.get('initial_minutes')
        increment_seconds = data.get('increment_seconds')
        if (
            isinstance(initial_minutes, bool) or isinstance(increment_seconds, bool)
            or not isinstance(initial_minutes, int) or not isinstance(increment_seconds, int)
            or not 1 <= initial_minutes <= 180 or not 0 <= increment_seconds <= 60
        ):
            return JsonResponse({'success': False, 'error': 'Choose 1–180 minutes and a 0–60 second increment'}, status=400)
        initial_time = initial_minutes * 60
        time_control = f'{initial_minutes}+{increment_seconds}'
        game_type = multiplayer_game_type(initial_time)
    else:
        return JsonResponse({'success': False, 'error': 'Invalid time control'}, status=400)
    if creation_mode == 'lobby':
        with transaction.atomic():
            waiting_game = MultiplayerGame.objects.select_for_update().filter(
                is_lobby_game=True,
                visibility='public',
                status='waiting',
                time_control=time_control,
                black_player__isnull=True,
            ).exclude(white_player=player).order_by('created_at').first()
            if waiting_game:
                assign_multiplayer_opponent(waiting_game, player)
                return JsonResponse({
                    'success': True,
                    'game_id': waiting_game.id,
                    'game_code': waiting_game.game_code,
                    'matched': True,
                })

    for _ in range(10):
        game_code = ''.join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(8))
        try:
            game = MultiplayerGame.objects.create(
                game_code=game_code,
                white_player=player,
                game_type=game_type,
                time_control=time_control,
                initial_time=initial_time,
                increment_seconds=increment_seconds,
                white_time=initial_time,
                black_time=initial_time,
                visibility='public' if creation_mode == 'lobby' else 'private',
                rated=False,
                color_preference=color_preference,
                is_lobby_game=creation_mode == 'lobby',
                lobby_fallback_at=(
                    timezone.now() + timedelta(seconds=random.randint(LOBBY_FALLBACK_MIN_SECONDS, LOBBY_FALLBACK_MAX_SECONDS))
                    if creation_mode == 'lobby' else None
                ),
            )
            return JsonResponse({
                'success': True,
                'game_id': game.id,
                'game_code': game_code,
                'matched': False,
            })
        except IntegrityError:
            continue

    return JsonResponse({'success': False, 'error': 'Could not create a unique game link'}, status=503)


def multiplayer_game(request, game_code):
    """Render the multiplayer game page"""
    try:
        player = get_multiplayer_player(request)
    except RuntimeError:
        return render(request, 'ttsa_app/error.html', {'error': 'Unable to start a guest session'})
    game = get_object_or_404(MultiplayerGame, game_code=game_code)
    
    # Determine if user is a player or spectator
    is_player = game.white_player == player or game.black_player == player
    is_spectator = not is_player
    
    # Join waiting games atomically and randomly assign the two players' colors.
    if is_spectator:
        if game.status == 'waiting' and game.black_player is None:
            with transaction.atomic():
                game = MultiplayerGame.objects.select_for_update().get(pk=game.pk)
                if game.status != 'waiting' or game.black_player is not None:
                    # Game is no longer available, but allow spectator view
                    is_spectator = True
                else:
                    # Join the game
                    assign_multiplayer_opponent(game, player)
                    is_player = True
                    is_spectator = False
        # For public games or games in progress/completed, allow spectator access
        elif game.visibility == 'public' or game.status in ['playing', 'completed']:
            is_spectator = True
        else:
            return render(request, 'ttsa_app/error.html', {
                'error': 'This is a private game. You can only join if you have the game link and the game is waiting for an opponent.'
            })
    
    # Determine user's color
    my_color = None
    if game.white_player == player:
        my_color = 'white'
    elif game.black_player == player:
        my_color = 'black'
    
    white_profile = multiplayer_player_profile(game.white_player)
    if game.has_stockfish_opponent:
        black_profile = type('obj', (object,), {'rating': 'Anonymus', 'avatar': type('obj', (object,), {'url': ''})()})
    elif game.black_player:
        black_profile = multiplayer_player_profile(game.black_player)
    else:
        black_profile = type('obj', (object,), {'rating': 0, 'avatar': type('obj', (object,), {'url': ''})()})
    
    return render(request, 'ttsa_app/multiplayer_game.html', {
        'game': game,
        'my_color': my_color,
        'is_spectator': is_spectator,
        'white_profile': white_profile,
        'black_profile': black_profile,
        'white_player_name': multiplayer_player_name(game.white_player),
        'black_player_name': 'Anonymus' if game.has_stockfish_opponent else (multiplayer_player_name(game.black_player) if game.black_player else 'Waiting for opponent'),
    })


def multiplayer_status_api(request, game_code):
    """API endpoint to check game status"""
    try:
        player = get_multiplayer_player(request)
    except RuntimeError:
        return JsonResponse({'success': False, 'error': 'Unable to start a guest session'}, status=503)
    game = get_object_or_404(MultiplayerGame, game_code=game_code)
    
    # Allow spectators to check status for public games or games in progress
    is_player = game.white_player == player or game.black_player == player
    is_spectator = not is_player
    
    if is_spectator and game.visibility != 'public' and game.status not in ['playing', 'completed']:
        return JsonResponse({'success': False, 'error': 'Unauthorized'}, status=403)

    if game.is_lobby_game and game.status == 'waiting' and game.lobby_fallback_at and timezone.now() >= game.lobby_fallback_at:
        with transaction.atomic():
            game = MultiplayerGame.objects.select_for_update().get(pk=game.pk)
            if game.status == 'waiting' and game.black_player is None:
                start_stockfish_lobby_game(game)

    return JsonResponse({
        'opponent_joined': game.black_player is not None,
        'status': game.status,
        'stockfish_opponent': game.has_stockfish_opponent,
    })


@require_POST
def multiplayer_cancel_api(request, game_code):
    """API endpoint to cancel a waiting game"""
    try:
        player = get_multiplayer_player(request)
    except RuntimeError:
        return JsonResponse({'success': False, 'error': 'Unable to start a guest session'}, status=503)
    game = get_object_or_404(MultiplayerGame, game_code=game_code)

    # Only allow the creator to cancel
    if game.white_player != player and game.black_player != player:
        return JsonResponse({'success': False, 'error': 'Unauthorized'}, status=403)

    # Only allow cancellation if game is still waiting
    if game.status != 'waiting':
        return JsonResponse({'success': False, 'error': 'Game already started'}, status=400)

    game.status = 'abandoned'
    game.save()

    return JsonResponse({'success': True})


# Tournament Views for TTSA App

def _merged_app_context(request, active_section, count_video_view=False):
    """Shared context for the merged single-page app template (app.html).

    Supplies the union of context needed by every sidebar section:
    profile, video lessons, and the Player Plus tournament list.
    """
    ctx = {
        'active_section': active_section,
        'profile': request.user.playerprofile if request.user.is_authenticated else None,
    }

    # Video lessons section
    videos = VideoLesson.objects.all()
    category_filter = request.GET.get('category', '')
    difficulty_filter = request.GET.get('difficulty', '')
    search_query = request.GET.get('search', '')
    if category_filter:
        videos = videos.filter(category=category_filter)
    if difficulty_filter:
        videos = videos.filter(difficulty=difficulty_filter)
    if search_query:
        videos = videos.filter(title__icontains=search_query)

    first_video = videos.first()
    selected_video_id = request.GET.get('video_id')
    if selected_video_id:
        try:
            selected_video = videos.get(id=selected_video_id)
        except VideoLesson.DoesNotExist:
            selected_video = first_video
    else:
        selected_video = first_video

    if selected_video and count_video_view and request.user.is_authenticated:
        VideoLesson.objects.filter(pk=selected_video.pk).update(views=F('views') + 1)

    ctx.update({
        'videos': videos,
        'selected_video': selected_video,
        'recommended_videos': videos.exclude(pk=selected_video.pk).order_by('?')[:4] if selected_video else videos.order_by('?')[:4],
        'category_filter': category_filter,
        'difficulty_filter': difficulty_filter,
        'search_query': search_query,
    })

    # My Tournaments (management) section
    page_obj = None
    if request.user.is_authenticated and request.user.can_manage_tournaments:
        if request.user.is_ttsa_admin:
            mgmt_tournaments = Tournament.objects.all()
        else:
            mgmt_tournaments = Tournament.objects.filter(created_by=request.user)
        mgmt_tournaments = mgmt_tournaments.prefetch_related('tournament_rounds', 'players').order_by('-created_at')
        page_obj = Paginator(mgmt_tournaments, 12).get_page(request.GET.get('page', 1))

        for tournament in page_obj:
            rounds = list(tournament.tournament_rounds.order_by('round_number'))
            registered = tournament.players.filter(status='registered').count()
            if rounds:
                latest = rounds[-1]
                tournament.round_label = f"Round {latest.round_number} of {tournament.rounds}"
                tournament.round_status = latest.get_status_display() or latest.status
                tournament.can_generate_round = (
                    tournament.status not in ['completed', 'cancelled'] and
                    latest.status == 'completed' and
                    latest.round_number < tournament.rounds and
                    registered >= 2
                )
            else:
                tournament.round_label = "No rounds"
                tournament.round_status = "Not started"
                tournament.can_generate_round = (
                    tournament.status not in ['completed', 'cancelled'] and
                    registered >= 2
                )
    ctx['page_obj'] = page_obj

    return ctx


def tournaments_view(request):
    """View for tournaments page"""
    return render(request, 'ttsa_app/app.html', _merged_app_context(request, 'tournaments'))


def user_tournament_identity_q(user):
    """Return a Q object matching TournamentPlayer rows that belong to this user.

    TournamentPlayer stores a free-text player_name (usually 'First Last',
    sometimes the username), so match on all known identities: username,
    full name, email, and phone number (last 9 digits as substring to cover
    +254/0 formatting differences).
    """
    q = Q()
    names = {
        (user.username or '').strip(),
        f"{user.first_name} {user.last_name}".strip(),
    }
    names.discard('')
    for name in names:
        q |= Q(player_name__iexact=name)
    if user.email:
        q |= Q(email__iexact=user.email)
    profile = getattr(user, 'playerprofile', None)
    phone = getattr(profile, 'phone_number', '') or ''
    digits = ''.join(ch for ch in phone if ch.isdigit())
    if len(digits) >= 9:
        q |= Q(phone__icontains=digits[-9:])
    return q


@require_GET
def tournaments_api(request):
    """API endpoint for tournaments data - public access for viewing tournaments"""
    from ttsaadmin.models import Tournament
    from django.db.models import Q
    from django.utils import timezone

    # Get all active tournaments, excluding closed ones
    tournaments = Tournament.objects.filter(
        is_active=True
    ).exclude(
        status='closed'
    ).select_related('created_by').prefetch_related('players')

    # Apply filters from GET params
    search = request.GET.get('search')
    if search:
        tournaments = tournaments.filter(
            Q(name__icontains=search) |
            Q(venue__icontains=search) |
            Q(description__icontains=search)
        )

    category = request.GET.get('category')
    if category:
        tournaments = tournaments.filter(category=category)

    # Order by start date
    tournaments = tournaments.order_by('start_date')

    # Pre-compute current user's registered tournament IDs (avoids N+1)
    registered_tournament_ids = set()
    if request.user.is_authenticated:
        registered_tournament_ids = set(
            TournamentPlayer.objects.filter(
                user_tournament_identity_q(request.user),
                tournament__in=tournaments,
                status='registered'
            ).values_list('tournament_id', flat=True)
        )

    # Categorize tournaments
    upcoming = []
    ongoing = []
    completed = []

    now = timezone.now()
    for tournament in tournaments:
        is_registered = tournament.id in registered_tournament_ids

        tournament_data = {
            'id': tournament.id,
            'slug': tournament.slug,
            'name': tournament.name,
            'venue': tournament.venue,
            'category': tournament.category,
            'format': tournament.format,
            'rounds': tournament.rounds,
            'time_control': tournament.time_control,
            'start_date': tournament.start_date.isoformat(),
            'end_date': tournament.end_date.isoformat(),
            'registration_deadline': tournament.registration_deadline.isoformat(),
            'start_date_local': timezone.localtime(tournament.start_date).strftime('%Y-%m-%d %H:%M'),
            'registration_deadline_local': timezone.localtime(tournament.registration_deadline).strftime('%Y-%m-%d %H:%M'),
            'entry_fee': float(tournament.entry_fee),
            'mpesa_enabled': _tournament_payment_required(tournament),
            'max_players': tournament.max_players,
            'current_players': tournament.current_players,
            'available_slots': tournament.available_slots,
            'status': tournament.status,
            'is_active': tournament.is_active,
            'is_featured': tournament.is_featured,
            'created_by': tournament.created_by.username,
            'created_at': tournament.created_at.isoformat(),
            'updated_at': tournament.updated_at.isoformat(),
            'is_registration_open': tournament.is_registration_open,
            'is_full': tournament.is_full,
            'is_registered': is_registered,
            'first_place_prize': tournament.first_place_prize,
            'second_place_prize': tournament.second_place_prize,
            'third_place_prize': tournament.third_place_prize,
            'certificate_available': tournament.certificate_available,
            'has_prizes': bool(tournament.first_place_prize or tournament.second_place_prize or tournament.third_place_prize),
        }

        # Categorize based on status and dates
        if tournament.status in ['published', 'registration', 'upcoming'] and tournament.start_date > now:
            upcoming.append(tournament_data)
        elif tournament.status in ['in_progress', 'ongoing'] or (tournament.start_date <= now <= tournament.end_date):
            ongoing.append(tournament_data)
        elif tournament.status in ['completed', 'finished'] or tournament.end_date < now:
            completed.append(tournament_data)
        elif tournament.status == 'upcoming' and tournament.start_date <= now:
            ongoing.append(tournament_data)

    return JsonResponse({
        'success': True,
        'upcoming': upcoming,
        'ongoing': ongoing,
        'completed': completed,
    })


def _tournament_payment_required(tournament):
    """True when the tournament has a fee and M-Pesa is configured."""
    if not tournament.entry_fee or float(tournament.entry_fee) <= 0:
        return False
    try:
        from ttsaadmin.daraja import DarajaService
        return DarajaService.is_configured()
    except Exception:
        return False


def _pending_payment_payload(payment, tournament):
    return {
        'success': True,
        'payment_required': True,
        'checkout_request_id': payment.checkout_request_id,
        'amount': float(payment.amount),
        'phone_number': payment.phone_number,
        'tournament_name': tournament.name,
        'message': 'Check your phone and enter your M-Pesa PIN to complete payment.',
    }


@login_required
@require_POST
def tournament_register_api(request, tournament_id):
    """API endpoint for tournament registration (M-Pesa STK push when a fee applies)."""
    try:
        from ttsaadmin.models import TournamentPlayer, TournamentPayment
        from ttsaadmin.daraja import DarajaService
        from django.conf import settings as dj_settings
        from django.utils import timezone

        # Optional JSON body may carry the M-Pesa phone number and player names
        phone_number = ''
        first_name = ''
        last_name = ''
        try:
            if request.body:
                body = json.loads(request.body)
                phone_number = (body.get('phone_number') or '').strip()
                first_name = (body.get('first_name') or '').strip()
                last_name = (body.get('last_name') or '').strip()
        except Exception:
            phone_number = ''
            first_name = ''
            last_name = ''

        with transaction.atomic():
            # Lock the tournament row to prevent capacity races
            tournament = get_object_or_404(
                Tournament.objects.select_for_update(), id=tournament_id
            )

            # Validate tournament status and eligibility
            if tournament.status not in ['upcoming', 'published', 'registration']:
                return JsonResponse({
                    'success': False,
                    'error': 'Registration is not available for this tournament'
                }, status=400)

            # Re-check capacity and deadline under lock
            if not tournament.is_registration_open:
                return JsonResponse({
                    'success': False,
                    'error': 'Registration deadline has passed'
                }, status=400)

            if tournament.is_full:
                return JsonResponse({
                    'success': False,
                    'error': 'Tournament is full'
                }, status=400)

            # Get player profile
            try:
                profile = request.user.playerprofile
            except PlayerProfile.DoesNotExist:
                return JsonResponse({
                    'success': False,
                    'error': 'Player profile not found. Please complete your profile first.'
                }, status=400)

            # Save any names supplied during registration (used in tournaments)
            if first_name or last_name:
                name_user = request.user
                changed = []
                if first_name and name_user.first_name != first_name:
                    name_user.first_name = first_name
                    changed.append('first_name')
                if last_name and name_user.last_name != last_name:
                    name_user.last_name = last_name
                    changed.append('last_name')
                if changed:
                    name_user.save(update_fields=changed)

            # Use combined first and last name for player name
            player_name = f"{request.user.first_name} {request.user.last_name}".strip()
            if not player_name:
                player_name = request.user.username

            payment_required = _tournament_payment_required(tournament)

            if payment_required and not (request.user.first_name.strip() and request.user.last_name.strip()):
                return JsonResponse({
                    'success': False,
                    'error': 'name_required',
                    'message': 'Please add your first and last name before paying. You can update them in Settings.'
                }, status=400)

            if payment_required and not phone_number:
                profile_phone = getattr(profile, 'phone_number', '') or ''
                if profile_phone:
                    phone_number = profile_phone
                else:
                    return JsonResponse({
                        'success': False,
                        'error': 'phone_required',
                        'message': 'Please enter your M-Pesa phone number to pay the entry fee.'
                    }, status=400)

            # Check if already registered (match any of the user's known identities)
            existing_registration = TournamentPlayer.objects.filter(
                user_tournament_identity_q(request.user),
                tournament=tournament
            ).first()

            if existing_registration and existing_registration.status in ('registered', 'confirmed'):
                return JsonResponse({
                    'success': False,
                    'error': 'You are already registered for this tournament'
                }, status=400)

            registration = existing_registration

            if payment_required:
                daraja = DarajaService()
                normalized_phone = DarajaService.normalize_phone(phone_number)

                slot_held = False
                if registration and registration.status == 'pending_payment':
                    # Resume an in-flight payment if one exists
                    open_payment = TournamentPayment.objects.filter(
                        registration=registration,
                        status__in=['pending', 'processing']
                    ).order_by('-created_at').first()
                    if open_payment and open_payment.checkout_request_id:
                        return JsonResponse(_pending_payment_payload(open_payment, tournament))
                    slot_held = True  # slot was held when the pending row was created
                elif registration is not None:
                    # Revive a withdrawn/disqualified row; its slot was released on withdrawal
                    registration.status = 'pending_payment'
                    registration.payment_status = 'pending'
                    registration.phone = normalized_phone or registration.phone
                    registration.save(update_fields=['status', 'payment_status', 'phone', 'updated_at'])
                else:
                    registration = TournamentPlayer.objects.create(
                        player_name=player_name,
                        rating=profile.rating or 1200,
                        email=profile.user.email,
                        phone=normalized_phone or getattr(profile, 'phone_number', '') or '',
                        category='open',
                        tournament=tournament,
                        status='pending_payment',
                        payment_status='pending',
                    )

                if not slot_held:
                    # Hold a slot while the player completes payment
                    tournament.current_players += 1
                    tournament.save(update_fields=['current_players'])

                # Retire stale open payments for this registration
                TournamentPayment.objects.filter(
                    registration=registration,
                    status__in=['pending', 'processing']
                ).update(status='cancelled')

                callback_url = f"{dj_settings.SITE_URL}/api/mpesa/callback/"
                result = daraja.initiate_stk_push(
                    amount=tournament.entry_fee,
                    phone_number=normalized_phone,
                    account_reference=f"T{tournament.id}",
                    transaction_desc='Tournament Fee',
                    callback_url=callback_url,
                )

                if not result.get('success'):
                    # Roll back the pending registration and free the slot
                    if registration.status == 'pending_payment':
                        registration.status = 'withdrawn'
                        registration.payment_status = 'unpaid'
                        registration.save(update_fields=['status', 'payment_status', 'updated_at'])
                        tournament.current_players = max(0, tournament.current_players - 1)
                        tournament.save(update_fields=['current_players'])
                    return JsonResponse({
                        'success': False,
                        'error': result.get('error', 'Could not initiate M-Pesa payment. Please try again.')
                    }, status=502)

                payment = TournamentPayment.objects.create(
                    tournament=tournament,
                    registration=registration,
                    user=request.user,
                    amount=tournament.entry_fee,
                    currency='KES',
                    phone_number=normalized_phone,
                    checkout_request_id=result['checkout_request_id'],
                    merchant_request_id=result.get('merchant_request_id', ''),
                    account_reference=f"T{tournament.id}",
                    transaction_desc='Tournament Fee',
                    status='processing',
                )

                return JsonResponse(_pending_payment_payload(payment, tournament))

            # No fee or M-Pesa not configured: register directly
            if existing_registration:
                # Re-activate cancelled/withdrawn registration
                existing_registration.status = 'registered'
                existing_registration.payment_status = 'free' if float(tournament.entry_fee or 0) == 0 else 'unpaid'
                existing_registration.registered_at = timezone.now()
                existing_registration.save(update_fields=['status', 'payment_status', 'registered_at'])
                registration = existing_registration

                tournament.current_players += 1
                tournament.save(update_fields=['current_players'])

                return JsonResponse({
                    'success': True,
                    'message': 'Registration reactivated successfully!',
                    'registration_id': registration.id
                })

            registration = TournamentPlayer.objects.create(
                player_name=player_name,
                rating=profile.rating or 1200,
                email=profile.user.email,
                phone=getattr(profile, 'phone_number', '') or '',
                category='open',
                tournament=tournament,
                status='registered',
                payment_status='free' if float(tournament.entry_fee or 0) == 0 else 'unpaid',
                registered_at=timezone.now()
            )

            tournament.current_players += 1
            tournament.save(update_fields=['current_players'])

        return JsonResponse({
            'success': True,
            'message': f'Successfully registered for {tournament.name}!',
            'registration_id': registration.id
        })

    except Exception as e:
        logger.error(f"Error registering for tournament: {e}")
        return JsonResponse({
            'success': False,
            'error': 'An error occurred while processing your registration.'
        }, status=500)


@login_required
@require_GET
def tournament_payment_status_api(request, checkout_request_id):
    """Poll the status of an M-Pesa tournament payment."""
    try:
        from ttsaadmin.models import TournamentPayment

        payment = get_object_or_404(
            TournamentPayment.objects.select_related('registration', 'tournament'),
            checkout_request_id=checkout_request_id,
        )

        # Only the payer (or the matching registrant identity) may poll
        is_owner = payment.user_id == request.user.id
        if not is_owner and payment.registration_id:
            is_owner = TournamentPlayer.objects.filter(
                pk=payment.registration_id,
            ).filter(
                user_tournament_identity_q(request.user)
            ).exists()
        if not is_owner:
            return JsonResponse({'success': False, 'error': 'Not authorized'}, status=403)

        registration = payment.registration
        return JsonResponse({
            'success': True,
            'status': payment.status,
            'receipt_number': payment.mpesa_receipt_number or '',
            'registration_status': registration.status if registration else '',
            'tournament_slug': payment.tournament.slug,
            'tournament_name': payment.tournament.name,
        })

    except Exception as e:
        logger.error(f"Error checking payment status: {e}")
        return JsonResponse({'success': False, 'error': 'Could not check payment status.'}, status=500)


@csrf_exempt
@require_POST
def mpesa_callback(request):
    """Daraja STK push callback endpoint (no auth, no CSRF - Safaricom posts here)."""
    try:
        body = json.loads(request.body or b'{}')
    except Exception:
        body = {}

    try:
        from ttsaadmin.daraja import DarajaService
        service = DarajaService(require_active=False)
        result = service.process_callback(body)
    except Exception as e:
        logger.error(f"M-Pesa callback error: {e}")
        result = {'success': False, 'error': 'Callback processing failed'}

    return JsonResponse(result)


@login_required
@require_GET
def search_players_api(request):
    """API endpoint to search players by email, phone, or name"""
    search_query = request.GET.get('q', '').strip()

    if not search_query:
        return JsonResponse({
            'success': False,
            'error': 'Search query is required'
        }, status=400)

    try:
        from ttsa_app.models import PlayerProfile
        from django.contrib.auth.models import User
        from django.core.cache import cache

        # Create cache key for this search
        cache_key = f'player_search_{search_query.lower()}'
        cached_results = cache.get(cache_key)
        
        if cached_results:
            return JsonResponse({
                'success': True,
                'results': cached_results,
                'count': len(cached_results),
                'cached': True
            })

        # Optimized search with only necessary fields
        # Start with exact matches first for faster results
        exact_matches = PlayerProfile.objects.filter(
            Q(user__email__iexact=search_query) |
            Q(phone_number__iexact=search_query) |
            Q(id_number__iexact=search_query) |
            Q(user__username__iexact=search_query)
        ).select_related('user').only('user__email', 'user__username', 'user__first_name', 'user__last_name', 'phone_number', 'id_number', 'rating')[:10]

        # If no exact matches, do partial search
        if not exact_matches:
            profiles = PlayerProfile.objects.filter(
                Q(user__email__icontains=search_query) |
                Q(phone_number__icontains=search_query) |
                Q(id_number__icontains=search_query) |
                Q(user__username__icontains=search_query) |
                Q(user__first_name__icontains=search_query) |
                Q(user__last_name__icontains=search_query)
            ).select_related('user').only('user__email', 'user__username', 'user__first_name', 'user__last_name', 'phone_number', 'id_number', 'rating')[:10]
        else:
            profiles = exact_matches

        results = []
        for profile in profiles:
            user = profile.user
            results.append({
                'id': profile.id,
                'username': user.username,
                'email': user.email,
                'first_name': user.first_name or '',
                'last_name': user.last_name or '',
                'full_name': f"{user.first_name} {user.last_name}".strip() or user.username,
                'phone': profile.phone_number or '',
                'id_number': profile.id_number or '',
                'rating': profile.rating
            })

        # Cache results for 5 minutes
        cache.set(cache_key, results, 300)

        return JsonResponse({
            'success': True,
            'results': results,
            'count': len(results),
            'cached': False
        })

    except Exception as e:
        logger.error(f"Error searching players: {e}")
        return JsonResponse({
            'success': False,
            'error': 'An error occurred during search'
        }, status=500)


@login_required
@require_POST
def tournament_unregister_api(request, tournament_id):
    """API endpoint for tournament withdrawal"""
    try:
        from ttsaadmin.models import TournamentPlayer

        with transaction.atomic():
            # Lock the tournament row to keep the player count consistent
            tournament = get_object_or_404(
                Tournament.objects.select_for_update(), id=tournament_id
            )

            # Get player profile
            profile = get_object_or_404(PlayerProfile, user=request.user)

            # Find registration
            registration = TournamentPlayer.objects.filter(
                user_tournament_identity_q(request.user),
                tournament=tournament
            ).first()

            if not registration:
                return JsonResponse({
                    'success': False,
                    'error': 'You are not registered for this tournament'
                }, status=400)

            # Check if tournament has already started
            if tournament.start_date <= timezone.now():
                return JsonResponse({
                    'success': False,
                    'error': 'Cannot withdraw after tournament has started'
                }, status=400)

            # Update registration status
            registration.status = 'withdrawn'
            registration.payment_status = 'unpaid' if registration.payment_status == 'pending' else registration.payment_status
            registration.withdrawn_at = timezone.now()
            registration.save()

            # Cancel any in-flight M-Pesa payment for this registration
            from ttsaadmin.models import TournamentPayment
            TournamentPayment.objects.filter(
                registration=registration,
                status__in=['pending', 'processing']
            ).update(status='cancelled')

            # Update tournament current players count
            tournament.current_players = max(0, tournament.current_players - 1)
            tournament.save(update_fields=['current_players'])

        return JsonResponse({
            'success': True,
            'message': f'Successfully withdrawn from {tournament.name}'
        })

    except Exception as e:
        logger.error(f"Error withdrawing from tournament: {e}")
        return JsonResponse({
            'success': False,
            'error': 'An error occurred while processing your withdrawal.'
        }, status=500)


@login_required
@require_GET
def my_tournaments_api(request):
    """API endpoint for user's tournament registrations"""
    try:
        profile = get_object_or_404(PlayerProfile, user=request.user)

        registrations = TournamentPlayer.objects.filter(
            user_tournament_identity_q(request.user)
        ).select_related('tournament').order_by('-registered_at')
        
        registrations_list = []
        for registration in registrations:
            tournament = registration.tournament
            registrations_list.append({
                'id': registration.id,
                'tournament_id': tournament.id,
                'tournament_slug': tournament.slug,
                'tournament_name': tournament.name,
                'venue': tournament.venue,
                'category': tournament.category,
                'format': tournament.format,
                'start_date': tournament.start_date.isoformat(),
                'end_date': tournament.end_date.isoformat(),
                'registration_deadline': tournament.registration_deadline.isoformat(),
                'entry_fee': float(tournament.entry_fee),
                'status': registration.status,
                'payment_status': registration.payment_status,
                'registered_at': registration.registered_at.isoformat(),
                'points': float(registration.points),
                'wins': registration.wins,
                'losses': registration.losses,
                'draws': registration.draws,
                'rank': registration.rank,
                'tournament_status': tournament.status,
                'is_registration_open': tournament.is_registration_open,
                'is_full': tournament.is_full,
            })
        
        return JsonResponse({
            'success': True,
            'registrations': registrations_list,
        })
        
    except Exception as e:
        return JsonResponse({
            'success': False, 
            'error': str(e)
        }, status=500)


def tournament_detail_by_id(request, tournament_id):
    """Display tournament details page by ID"""
    return tournament_detail(request, tournament_slug=None, tournament_id=tournament_id)


def tournament_detail(request, tournament_slug=None, tournament_id=None):
    """Display tournament details page"""

    try:
        from ttsaadmin.models import Tournament, TournamentPlayer

        # Get tournament by slug or ID
        if tournament_id:
            tournament = get_object_or_404(Tournament, id=tournament_id)
        else:
            tournament = get_object_or_404(Tournament, slug=tournament_slug)
        
        # Get registered players count
        player_count = TournamentPlayer.objects.filter(
            tournament=tournament,
            status='registered'
        ).count()
        
        # Check if current user is registered by matching all known identities
        is_registered = False
        pending_checkout_id = ''
        if request.user.is_authenticated:
            is_registered = TournamentPlayer.objects.filter(
                user_tournament_identity_q(request.user),
                tournament=tournament,
                status='registered'
            ).exists()

            if not is_registered:
                pending_reg = TournamentPlayer.objects.filter(
                    user_tournament_identity_q(request.user),
                    tournament=tournament,
                    status='pending_payment'
                ).first()
                if pending_reg:
                    open_payment = pending_reg.payments.filter(
                        status__in=['pending', 'processing']
                    ).order_by('-created_at').first()
                    if open_payment:
                        pending_checkout_id = open_payment.checkout_request_id

        player_phone = ''
        if request.user.is_authenticated:
            player_phone = getattr(getattr(request.user, 'playerprofile', None), 'phone_number', '') or ''

        context = {
            'tournament': tournament,
            'player_count': player_count,
            'is_registered': is_registered,
            'mpesa_enabled': _tournament_payment_required(tournament),
            'player_phone': player_phone,
            'pending_checkout_id': pending_checkout_id,
            'user': request.user,
        }
        
        context['spa_view'] = 'tournament_detail'
        context['page_title'] = f'{tournament.name} - Tournament Details'
        return render(request, 'ttsa_app/app.html', context)
        
    except Exception as e:
        logger.error(f"Error loading tournament detail: {e}")
        return render(request, 'ttsa_app/app.html', {
            'error': 'Failed to load tournament details',
            'tournament': None,
            'spa_view': 'tournament_detail',
            'page_title': 'Tournament Details',
        })

# Player Plus Tournament Management Views

@login_required
def player_tournament_list(request):
    """List tournaments owned by the current Player Plus user (admins see all)."""
    if not request.user.can_manage_tournaments:
        messages.error(request, 'You do not have permission to manage tournaments.')
        return redirect('tournaments')

    return render(request, 'ttsa_app/app.html', _merged_app_context(request, 'management'))


@login_required
def tournament_player_results_api(request, tournament_id):
    """API endpoint to get tournament results for the logged-in player"""
    try:
        from ttsaadmin.models import Tournament, TournamentPlayer, TournamentGame, TournamentStanding
        
        if not request.user.is_authenticated:
            return JsonResponse({
                'success': False,
                'error': 'Authentication required'
            }, status=401)
        
        # Get tournament
        tournament = get_object_or_404(Tournament, id=tournament_id)
        
        # Check if user participated in this tournament
        # TournamentPlayer uses a free-text player_name, so match all known identities
        tournament_player = TournamentPlayer.objects.filter(
            user_tournament_identity_q(request.user),
            tournament=tournament
        ).order_by('-registered_at').first()
        
        if not tournament_player:
            return JsonResponse({
                'success': False,
                'error': 'You did not participate in this tournament'
            }, status=403)
        
        # Get all games for this player in the tournament
        player_games = TournamentGame.objects.filter(
            tournament=tournament
        ).filter(
            models.Q(white_player=tournament_player) | models.Q(black_player=tournament_player)
        ).order_by('round_number', 'board_number')
        
        # Build player games data
        player_games_data = []
        for game in player_games:
            player_games_data.append({
                'round_number': game.round_number,
                'white_player': game.white_player.player_name,
                'black_player': game.black_player.player_name,
                'result': game.result if game.result != '*' else 'In Progress'
            })
        
        # Get player's final statistics
        player_stats = {
            'final_position': tournament_player.rank if tournament_player.rank else '-',
            'total_rounds': tournament.rounds,
            'total_players': tournament.players.filter(status='registered').count()
        }
        
        # Get top 5 players in the tournament
        top_players = TournamentPlayer.objects.filter(
            tournament=tournament,
            status='registered'
        ).order_by('-points', '-buchholz', '-sonneborn_berger', 'player_name')[:5]
        
        top_players_data = []
        for player in top_players:
            top_players_data.append({
                'rank': player.rank if player.rank else '-',
                'player_name': player.player_name,
                'points': float(player.points),
                'wins': player.wins,
                'draws': player.draws,
                'losses': player.losses
            })
        
        return JsonResponse({
            'success': True,
            'player_games': player_games_data,
            'player_stats': player_stats,
            'top_players': top_players_data
        })
        
    except Exception as e:
        logger.error(f"Error in tournament_player_results_api: {str(e)}")
        return JsonResponse({
            'success': False,
            'error': 'Failed to load tournament results'
        }, status=500)


@login_required
def player_tournament_create(request):
    """Create a new tournament from the TTSA app (Player Plus / Admin)."""
    if not request.user.can_manage_tournaments:
        messages.error(request, 'You do not have permission to create tournaments.')
        return redirect('tournaments')

    if request.method == 'POST':
        form = TournamentForm(request.POST)
        if form.is_valid():
            try:
                with transaction.atomic():
                    tournament = form.save(commit=False)
                    tournament.created_by = request.user
                    tournament.current_players = 0
                    tournament.save()
                messages.success(request, f'Tournament "{tournament.name}" created successfully.')
                return redirect('player_tournament_manage', tournament_id=tournament.id)
            except Exception as e:
                messages.error(request, f'Error creating tournament: {str(e)}')
    else:
        form = TournamentForm(initial={'status': 'upcoming'})

    return render(request, 'ttsa_app/app.html', {
        'profile': request.user.playerprofile,
        'form': form,
        'title': 'Create Tournament',
        'spa_view': 'tournament_form',
        'page_title': 'Create Tournament - TTSA Academy',
    })


@login_required
@player_plus_tournament_access
def player_tournament_edit(request, tournament_id):
    """Edit an existing tournament (owner or admin)."""
    tournament = get_object_or_404(Tournament, id=tournament_id)

    if request.method == 'POST':
        form = TournamentForm(request.POST, instance=tournament)
        if form.is_valid():
            try:
                tournament = form.save()
                messages.success(request, f'Tournament "{tournament.name}" updated successfully.')
                return redirect('player_tournament_manage', tournament_id=tournament.id)
            except Exception as e:
                messages.error(request, f'Error updating tournament: {str(e)}')
    else:
        form = TournamentForm(instance=tournament)

    return render(request, 'ttsa_app/app.html', {
        'profile': request.user.playerprofile,
        'form': form,
        'title': 'Edit Tournament',
        'tournament': tournament,
        'spa_view': 'tournament_form',
        'page_title': 'Edit Tournament - TTSA Academy',
    })


@login_required
@player_plus_tournament_access
@require_POST
def player_tournament_delete(request, tournament_id):
    """Delete a tournament (owner or admin)."""
    tournament = get_object_or_404(Tournament, id=tournament_id)
    tournament_name = tournament.name
    tournament.delete()
    messages.success(request, f'Tournament "{tournament_name}" deleted successfully.')
    return redirect('player_tournament_list')


@login_required
@player_plus_tournament_access
def player_tournament_manage(request, tournament_id):
    """Central management page for a tournament: players, rounds, results, standings."""
    tournament = get_object_or_404(
        Tournament.objects.prefetch_related('players', 'tournament_rounds'),
        id=tournament_id
    )
    tab = request.POST.get('tab') or request.GET.get('tab', 'overview')

    # Pre-load rounds and games so POST actions can enforce round locking.
    games = tournament.games.select_related('white_player', 'black_player').order_by('round_number', 'board_number')
    rounds = {r.round_number: r for r in tournament.tournament_rounds.all()}

    if request.method == 'POST':
        action = request.POST.get('action')
        extra_round = None  # used to keep the rounds tab on the active round after POST

        if action == 'add_player':
            first_name = request.POST.get('first_name', '').strip()
            last_name = request.POST.get('last_name', '').strip()
            email = request.POST.get('email', '').strip()
            phone = request.POST.get('phone', '').strip()
            category = request.POST.get('category', 'junior')
            rating = request.POST.get('rating', '')
            
            # Check if this is an AJAX request
            is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'
            
            if not first_name or not last_name:
                if is_ajax:
                    return JsonResponse({'success': False, 'error': 'First name and last name are required.'}, status=400)
                messages.error(request, 'First name and last name are required.')
            else:
                player_name = f"{first_name} {last_name}".strip()
                
                # Use exists() for faster duplicate check
                if tournament.players.filter(player_name__iexact=player_name).exists():
                    if is_ajax:
                        return JsonResponse({'success': False, 'error': f'A player named "{player_name}" already exists in this tournament.'}, status=400)
                    messages.error(request, f'A player named "{player_name}" already exists in this tournament.')
                else:
                    try:
                        # Create player without transaction for speed (single operation)
                        player = TournamentPlayer.objects.create(
                            tournament=tournament,
                            player_name=player_name,
                            email=email,
                            phone=phone,
                            category=category,
                            rating=int(rating) if rating else 1500
                        )
                        # Simple increment - assume race conditions are acceptable for this use case
                        tournament.current_players = tournament.current_players + 1
                        tournament.save(update_fields=['current_players'])
                        
                        if is_ajax:
                            return JsonResponse({
                                'success': True,
                                'message': f'Player "{player.player_name}" added successfully.',
                                'player': {
                                    'id': player.id,
                                    'name': player.player_name,
                                    'points': float(player.points),
                                    'wins': player.wins,
                                    'draws': player.draws,
                                    'losses': player.losses
                                },
                                'total_players': tournament.current_players
                            })
                        messages.success(request, f'Player "{player.player_name}" added successfully.')
                    except IntegrityError:
                        if is_ajax:
                            return JsonResponse({'success': False, 'error': f'A player named "{player_name}" already exists in this tournament.'}, status=400)
                        messages.error(request, f'A player named "{player_name}" already exists in this tournament.')
                    except Exception as e:
                        logger.error(f"Error adding player: {e}")
                        if is_ajax:
                            return JsonResponse({'success': False, 'error': 'An error occurred while adding the player. Please try again.'}, status=500)
                        messages.error(request, 'An error occurred while adding the player. Please try again.')

        elif action == 'remove_player':
            player_id = request.POST.get('player_id')
            player = get_object_or_404(TournamentPlayer, id=player_id, tournament=tournament)
            player_name = player.player_name
            
            # Check if this is an AJAX request
            is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'
            
            # Delete player without transaction for speed (single operation)
            player.delete()
            # Simple decrement - assume race conditions are acceptable for this use case
            tournament.current_players = max(0, tournament.current_players - 1)
            tournament.save(update_fields=['current_players'])
            
            if is_ajax:
                return JsonResponse({
                    'success': True,
                    'message': f'Player "{player_name}" removed successfully.',
                    'total_players': tournament.current_players
                })
            messages.success(request, f'Player "{player_name}" removed successfully.')

        elif action == 'create_team':
            team_name = request.POST.get('team_name', '').strip()
            category = request.POST.get('category', 'junior')
            
            if not team_name:
                messages.error(request, 'Team name is required.')
            else:
                # Check if team already exists in this tournament
                if tournament.teams.filter(team_name__iexact=team_name).exists():
                    messages.error(request, f'A team named "{team_name}" already exists in this tournament.')
                else:
                    try:
                        with transaction.atomic():
                            team = TournamentTeam.objects.create(
                                tournament=tournament,
                                team_name=team_name,
                                category=category
                            )
                        messages.success(request, f'Team "{team_name}" created successfully.')
                    except IntegrityError:
                        messages.error(request, f'A team named "{team_name}" already exists in this tournament.')
                    except Exception as e:
                        logger.error(f"Error creating team: {e}")
                        messages.error(request, 'An error occurred while creating the team. Please try again.')

        elif action == 'assign_player_to_team':
            player_id = request.POST.get('player_id')
            team_id = request.POST.get('team_id')
            
            player = get_object_or_404(TournamentPlayer, id=player_id, tournament=tournament)
            
            if team_id:
                team = get_object_or_404(TournamentTeam, id=team_id, tournament=tournament)
                player.team = team
                player.save()
                messages.success(request, f'Player "{player.player_name}" assigned to team "{team.team_name}".')
            else:
                # Remove from team
                player.team = None
                player.save()
                messages.success(request, f'Player "{player.player_name}" removed from team.')

        elif action == 'delete_team':
            team_id = request.POST.get('team_id')
            team = get_object_or_404(TournamentTeam, id=team_id, tournament=tournament)
            team_name = team.team_name
            
            # Remove team assignment from all players
            team.members.update(team=None)
            
            # Delete the team
            team.delete()
            messages.success(request, f'Team "{team_name}" deleted successfully.')

        elif action == 'generate_next_round':
            try:
                pairing_manager = get_pairing_manager()
                result = pairing_manager.generate_next_round(tournament)
                if result['success']:
                    if tournament.status != 'ongoing':
                        tournament.status = 'ongoing'
                        tournament.save(update_fields=['status'])
                    messages.success(request, result['message'])
                else:
                    messages.error(request, result.get('error', 'Failed to generate pairings.'))
            except Exception as e:
                logger.error(f"Error generating next round: {e}")
                messages.error(request, 'An error occurred while generating pairings.')

        elif action == 'update_game_result':
            game_id = request.POST.get('game_id')
            result = request.POST.get('result')
            
            # Check if this is an AJAX request
            is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'
            
            try:
                game = TournamentGame.objects.select_related('white_player', 'black_player').get(id=int(game_id), tournament=tournament)
            except (ValueError, TournamentGame.DoesNotExist):
                if is_ajax:
                    return JsonResponse({'success': False, 'error': 'Game not found.'}, status=404)
                messages.error(request, 'Game not found.')
            else:
                extra_round = game.round_number
                round_obj = rounds.get(game.round_number)
                # A round is locked once it has been submitted (completed) or any of its games are completed.
                round_locked = round_obj and round_obj.status == 'completed'
                if round_locked:
                    if is_ajax:
                        return JsonResponse({'success': False, 'error': f'Round {game.round_number} has already been submitted and cannot be edited.'}, status=400)
                    messages.error(request, f'Round {game.round_number} has already been submitted and cannot be edited.')
                elif result in dict(TournamentGame.RESULT_CHOICES):
                    success = PairingDataConverter.update_game_result(int(game_id), result)
                    if success:
                        if is_ajax:
                            return JsonResponse({'success': True, 'message': 'Game result updated.'})
                        messages.success(request, 'Game result updated.')
                    else:
                        if is_ajax:
                            return JsonResponse({'success': False, 'error': 'Failed to update game result.'}, status=500)
                        messages.error(request, 'Failed to update game result.')
                else:
                    if is_ajax:
                        return JsonResponse({'success': False, 'error': 'Invalid game result.'}, status=400)
                    messages.error(request, 'Invalid game result.')

        elif action == 'submit_round':
            round_number = request.POST.get('round_number')
            try:
                rn = int(round_number)
                extra_round = rn
                pairing_manager = get_pairing_manager()
                result = pairing_manager.submit_round_results(tournament, rn)
                if result['success']:
                    # Update player ratings using Glicko-2 algorithm
                    from ttsa_utils.rating_utils import update_tournament_ratings
                    update_tournament_ratings(tournament)

                    if rn >= tournament.rounds:
                        tournament.status = 'completed'
                        tournament.save(update_fields=['status'])
                    messages.success(request, result['message'])
                else:
                    messages.error(request, result.get('error', 'Failed to submit round.'))
            except Exception as e:
                logger.error(f"Error submitting round: {e}")
                messages.error(request, 'An error occurred while submitting round results.')

        elif action == 'reset_round':
            round_number = request.POST.get('round_number')
            try:
                rn = int(round_number)
            except (ValueError, TypeError):
                messages.error(request, 'Invalid round number.')
            else:
                extra_round = rn
                if not request.user.is_ttsa_admin:
                    messages.error(request, 'Only TTSA administrators can reset a submitted round.')
                else:
                    round_obj = rounds.get(rn)
                    if not round_obj:
                        messages.error(request, f'Round {rn} does not exist.')
                    elif round_obj.status != 'completed':
                        messages.error(request, f'Round {rn} is not submitted, so it does not need to be reset.')
                    elif rn != max(rounds.keys(), default=0):
                        messages.error(request, 'Only the latest submitted round can be reset.')
                    else:
                        with transaction.atomic():
                            # Reset all games in this round to unplayed
                            TournamentGame.objects.filter(
                                tournament=tournament, round_number=rn
                            ).update(result='*', status='scheduled', completed_at=None)
        
        elif action == 'delete_round_pairings':
            round_number = request.POST.get('round_number')
            try:
                rn = int(round_number)
            except (ValueError, TypeError):
                messages.error(request, 'Invalid round number.')
            else:
                extra_round = rn
                if not request.user.is_ttsa_admin:
                    messages.error(request, 'Only TTSA administrators can delete round pairings.')
                else:
                    try:
                        pairing_manager = get_pairing_manager()
                        result = pairing_manager.delete_round_pairings(tournament, rn)
                        if result['success']:
                            messages.success(request, result['message'])
                        else:
                            messages.error(request, result.get('error', 'Failed to delete round pairings.'))
                    except Exception as e:
                        logger.error(f"Error deleting round pairings: {e}")
                        messages.error(request, 'An error occurred while deleting round pairings.')
        
        elif action == 'generate_specific_round':
            round_number = request.POST.get('round_number')
            try:
                rn = int(round_number)
            except (ValueError, TypeError):
                messages.error(request, 'Invalid round number.')
            else:
                extra_round = rn
                if not request.user.is_ttsa_admin:
                    messages.error(request, 'Only TTSA administrators can generate specific rounds.')
                else:
                    try:
                        pairing_manager = get_pairing_manager()
                        result = pairing_manager.generate_specific_round(tournament, rn)
                        if result['success']:
                            if tournament.status != 'ongoing':
                                tournament.status = 'ongoing'
                                tournament.save(update_fields=['status'])
                            messages.success(request, result['message'])
                        else:
                            messages.error(request, result.get('error', 'Failed to generate pairings.'))
                    except Exception as e:
                        logger.error(f"Error generating specific round: {e}")
                        messages.error(request, 'An error occurred while generating pairings.')
        
        elif action == 'reset_round':
            round_number = request.POST.get('round_number')
            try:
                rn = int(round_number)
            except (ValueError, TypeError):
                messages.error(request, 'Invalid round number.')
            else:
                extra_round = rn
                if not request.user.is_ttsa_admin:
                    messages.error(request, 'Only TTSA administrators can reset a submitted round.')
                else:
                    round_obj = rounds.get(rn)
                    if not round_obj:
                        messages.error(request, f'Round {rn} does not exist.')
                    elif round_obj.status != 'completed':
                        messages.error(request, f'Round {rn} is not submitted, so it does not need to be reset.')
                    elif rn != max(rounds.keys(), default=0):
                        messages.error(request, 'Only the latest submitted round can be reset.')
                    else:
                        with transaction.atomic():
                            # Unlock the round
                            round_obj.status = 'active'
                            round_obj.end_time = None
                            round_obj.save()
                            # Remove standings for this and later rounds
                            TournamentStanding.objects.filter(
                                tournament=tournament, round_number__gte=rn
                            ).delete()
                            # Re-open tournament if it was completed
                            if tournament.status == 'completed':
                                tournament.status = 'ongoing'
                                tournament.save(update_fields=['status'])
                        messages.success(request, f'Round {rn} has been reset and can now be edited.')

        elif action == 'delete_tournament':
            tournament_name = tournament.name
            tournament.delete()
            messages.success(request, f'Tournament "{tournament_name}" deleted successfully.')
            return redirect('player_tournament_list')

        # Check if this is an AJAX request
        is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'
        
        if not is_ajax:
            # For regular requests, redirect
            redirect_url = f'/my-tournaments/{tournament_id}/?tab={tab}'
            if extra_round:
                redirect_url += f'&round={extra_round}'
            return redirect(redirect_url)

    # Build context per tab
    players = tournament.players.order_by('-points', '-buchholz', '-sonneborn_berger', 'player_name')

    grouped_games = {}
    for game in games:
        grouped_games.setdefault(game.round_number, []).append(game)

    round_numbers = sorted(grouped_games.keys())
    current_round = max(round_numbers) if round_numbers else 0

    # Selected round for the rounds tab (default to the latest round)
    try:
        selected_round = int(request.GET.get('round'))
        if selected_round not in round_numbers:
            selected_round = current_round
    except (ValueError, TypeError):
        selected_round = current_round

    # Build round data with locking info. A round is locked once it has been
    # submitted (status=completed). Rounds with no submitted results remain editable.
    round_data = []
    for rn in round_numbers:
        round_obj = rounds.get(rn, TournamentRound(round_number=rn, tournament=tournament))
        round_games = grouped_games[rn]
        is_locked = round_obj.status == 'completed' or any(g.status == 'completed' for g in round_games)
        has_results = any(g.result != '*' for g in round_games)
        all_results_set = all(g.result != '*' for g in round_games) and round_games
        round_data.append({
            'round_number': rn,
            'round': round_obj,
            'games': round_games,
            'is_locked': is_locked,
            'is_editable': not is_locked,
            'has_results': has_results,
            'all_results_set': all_results_set,
        })

    completed_games = games.filter(status='completed').count()

    # Determine if next round can be generated
    registered_players = tournament.players.filter(status='registered').count()
    can_generate = (
        tournament.status not in ['completed', 'cancelled'] and
        current_round < tournament.rounds and
        registered_players >= 2 and
        (current_round == 0 or rounds.get(current_round, TournamentRound()).status == 'completed')
    )
    can_submit = any(r.status == 'active' for r in rounds.values())
    
    # Can delete pairings for the selected round if it exists and user is admin
    can_delete_pairings = (
        request.user.is_ttsa_admin and
        selected_round and
        selected_round in rounds
    )
    
    # Can re-pair a specific round if it doesn't exist but should (gap in sequence)
    can_repair_round = (
        request.user.is_ttsa_admin and
        selected_round and
        selected_round not in rounds and
        selected_round <= tournament.rounds and
        selected_round > 0
    )

    # Get teams for this tournament
    teams = tournament.teams.all().prefetch_related('members')

    # Recalculate latest standings if any completed rounds exist
    standings = []
    latest_completed = tournament.tournament_rounds.filter(status='completed').order_by('-round_number').first()
    if latest_completed:
        standings_list = PairingDataConverter.recalculate_standings(tournament, latest_completed.round_number)
        for rank, standing in enumerate(standings_list, 1):
            standings.append({
                'rank': rank,
                'player': standing['player'],
                'points': float(standing['points']),
                'wins': standing['wins'],
                'draws': standing['draws'],
                'losses': standing['losses'],
                'games_played': standing['games_played'],
                'buchholz': float(standing['buchholz']),
                'sonneborn_berger': float(standing['sonneborn_berger']),
            })

    # Selected round for the rounds tab (default to the latest round)
    try:
        selected_round = int(request.GET.get('round'))
        if selected_round not in round_numbers:
            selected_round = current_round
    except (ValueError, TypeError):
        selected_round = current_round

    context = {
        'profile': request.user.playerprofile,
        'tournament': tournament,
        'tab': tab,
        'players': players,
        'games': games,
        'round_data': round_data,
        'round_numbers': round_numbers,
        'current_round': current_round,
        'selected_round': selected_round,
        'completed_games': completed_games,
        'standings': standings,
        'result_choices': TournamentGame.RESULT_CHOICES,
        'can_generate': can_generate,
        'can_submit': can_submit,
        'can_delete_pairings': can_delete_pairings,
        'can_repair_round': can_repair_round,
        'is_admin': request.user.is_ttsa_admin,
        'teams': teams,
    }

    context['spa_view'] = 'tournament_manage'
    context['page_title'] = f'{tournament.name} - Manage Tournament'
    return render(request, 'ttsa_app/app.html', context)


@login_required
@player_plus_tournament_access
@require_GET
def player_tournament_api_data(request, tournament_id):
    """API endpoint for tournament data (owner or admin)."""
    tournament = get_object_or_404(Tournament, id=tournament_id)

    players_data = []
    for player in tournament.players.all():
        players_data.append({
            'id': player.id,
            'player_name': player.player_name,
            'rating': player.rating,
            'points': float(player.points),
            'wins': player.wins,
            'losses': player.losses,
            'draws': player.draws,
            'status': player.status,
        })

    games_data = []
    for game in tournament.games.all():
        games_data.append({
            'id': game.id,
            'round_number': game.round_number,
            'board_number': game.board_number,
            'white_player': game.white_player.player_name,
            'black_player': game.black_player.player_name,
            'result': game.result,
            'status': game.status,
        })

    return JsonResponse({
        'success': True,
        'tournament': {
            'id': tournament.id,
            'name': tournament.name,
            'status': tournament.status,
            'current_players': tournament.current_players,
            'max_players': tournament.max_players,
            'rounds': tournament.rounds,
        },
        'players': players_data,
        'games': games_data,
    })


@login_required
@player_plus_tournament_access
def player_tournament_print_pairings(request, tournament_id):
    """Printable pairings for a tournament or a single round."""
    tournament = get_object_or_404(Tournament, id=tournament_id)
    games = tournament.games.select_related('white_player', 'black_player').order_by('round_number', 'board_number')

    round_param = request.GET.get('round')
    round_data = []
    if round_param:
        try:
            rn = int(round_param)
            filtered_games = [g for g in games if g.round_number == rn]
            if filtered_games:
                round_data = [{'round_number': rn, 'games': filtered_games}]
        except (ValueError, TypeError):
            pass

    if not round_data:
        grouped = {}
        for g in games:
            grouped.setdefault(g.round_number, []).append(g)
        round_data = [{'round_number': rn, 'games': grouped[rn]} for rn in sorted(grouped.keys())]

    # Get academy settings for branding
    from ttsaadmin.models import AcademySettings
    academy_settings = AcademySettings.objects.first()

    academy_settings = AcademySettings.objects.first()
    return tournament_pairings_pdf(tournament, round_data, academy_settings)


@login_required
@player_plus_tournament_access
def player_tournament_print_standings(request, tournament_id):
    """Printable tournament standings."""
    tournament = get_object_or_404(Tournament, id=tournament_id)

    standings = []
    latest_completed = tournament.tournament_rounds.filter(status='completed').order_by('-round_number').first()
    if latest_completed:
        standings_list = PairingDataConverter.recalculate_standings(tournament, latest_completed.round_number)
        for rank, standing in enumerate(standings_list, 1):
            team_first_word = standing['player'].team.team_name.split()[0] if standing['player'].team else '—'
            standings.append({
                'rank': rank,
                'player': standing['player'],
                'team_first_word': team_first_word.upper(),
                'points': float(standing['points']),
                'wins': standing['wins'],
                'draws': standing['draws'],
                'losses': standing['losses'],
                'games_played': standing['games_played'],
                'buchholz': float(standing['buchholz']),
                'sonneborn_berger': float(standing['sonneborn_berger']),
            })

    # Get academy settings for branding
    from ttsaadmin.models import AcademySettings
    academy_settings = AcademySettings.objects.first()

    academy_settings = AcademySettings.objects.first()
    return tournament_standings_pdf(
        tournament, standings,
        latest_completed.round_number if latest_completed else None,
        academy_settings)


@login_required
def player_tournament_print_players(request, tournament_id):
    """Printable tournament players list."""
    tournament = get_object_or_404(Tournament, id=tournament_id)
    players = tournament.players.filter(status='registered').select_related('team').order_by('player_name')

    # Get academy settings for branding
    from ttsaadmin.models import AcademySettings
    academy_settings = AcademySettings.objects.first()

    academy_settings = AcademySettings.objects.first()
    return tournament_players_pdf(tournament, players, academy_settings)
