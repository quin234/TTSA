from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth import update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.password_validation import validate_password
from django.contrib import messages
from django.http import JsonResponse, HttpResponseForbidden, FileResponse, HttpResponse
from django.views.decorators.http import require_POST, require_GET
from django.core.paginator import Paginator
from django.db.models import Q, Count, Sum, Avg, F, Max
from django.utils import timezone
from django.views.decorators.cache import cache_page
from django.core.cache import cache
from django.db import models
from functools import wraps
from datetime import timedelta
import logging
import os

# Import BBP service to ensure registration
from .bbp_pairings_service import BBPPairingsService
from ttsa_app.decorators import rate_limit

logger = logging.getLogger(__name__)
from .forms import (
    YouTubeChannelForm, VideoLessonForm, TournamentForm, 
    TournamentPlayerForm, TournamentGameForm, TournamentSearchForm
)
from ttsa_app.forms import AdminPlayerCreationForm, AdminPlayerEditForm
from .models import (
    YouTubeChannel, SyncNotification, Tournament, TournamentPlayer, TournamentGame,
    TournamentRound, TournamentStanding, TournamentResult, AcademySettings, SMSMessage
)
from .youtube_utils import validate_and_fetch_channel_metadata, YouTubeChannelError, fetch_channel_videos
from ttsa_app.models import (
    VideoLesson, User, PlayerProfile, OrganizerProfile, ChessGame, MultiplayerGame,
    PlayerPlusApplication
)
from .youtube_utils import validate_and_fetch_video_metadata, YouTubeVideoError
from django.db import transaction
from django.core.exceptions import ValidationError


def ttsa_admin_required(view_func):
    """Decorator for views that require TTSA Admin role."""
    @wraps(view_func)
    def _wrapped_view(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return JsonResponse({'success': False, 'error': 'Authentication required'}, status=401)
        if not request.user.is_ttsa_admin:
            return JsonResponse({'success': False, 'error': 'TTSA Admin access required'}, status=403)
        return view_func(request, *args, **kwargs)
    return _wrapped_view


def tournament_manager_required(view_func):
    """Decorator for views that require tournament management permissions (PLAYER_PLUS or TTSA Admin)."""
    @wraps(view_func)
    def _wrapped_view(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return JsonResponse({'success': False, 'error': 'Authentication required'}, status=401)
        if not request.user.can_manage_tournaments:
            return JsonResponse({'success': False, 'error': 'You do not have permission to manage tournaments. Upgrade to PLAYER_PLUS to create and manage tournaments.'}, status=403)
        return view_func(request, *args, **kwargs)
    return _wrapped_view


@login_required
def admin_dashboard(request):
    """Main dashboard view for TTSA admin portal"""
    if not request.user.is_ttsa_admin:
        return redirect('tournaments')
    
    from django.db.models import Count, Q
    from datetime import datetime, timedelta
    from .models import Tournament, TournamentPlayer, PageVisit
    from ttsa_app.models import PlayerProfile, ChessGame, MultiplayerGame
    
    # Get statistics
    now = timezone.now()
    seven_days_ago = now - timedelta(days=7)
    next_seven_days = now + timedelta(days=7)
    total_users = User.objects.filter(date_joined__gte=seven_days_ago).count()
    active_players = ChessGame.objects.filter(created_at__gte=seven_days_ago).count()
    games_today = MultiplayerGame.objects.filter(created_at__gte=seven_days_ago).count()
    completed_tournaments = Tournament.objects.filter(status='completed').filter(
        Q(completed_at__gte=seven_days_ago, completed_at__lte=now) |
        Q(completed_at__isnull=True, end_date__gte=seven_days_ago, end_date__lte=now)
    ).count()
    
    # Online users (visited in last 5 minutes)
    five_minutes_ago = now - timedelta(minutes=5)
    online_users = PageVisit.objects.filter(visited_at__gte=five_minutes_ago).values('user').distinct().count()
    
    # Total visits (last 7 days)
    total_visits = PageVisit.objects.filter(visited_at__gte=seven_days_ago).count()
    
    # Recent visits grouped by user/session (latest visit per user)
    # Get all recent visits and group by user/session in Python
    all_visits = PageVisit.objects.select_related('user').order_by('-visited_at')[:200]
    seen = {}
    recent_visits = []
    for visit in all_visits:
        key = (visit.user_id, visit.session_key)
        if key not in seen:
            seen[key] = True
            recent_visits.append(visit)
        if len(recent_visits) >= 50:
            break
    
    # Get upcoming tournaments (ongoing, upcoming, and completed tournaments)
    upcoming_tournaments = Tournament.objects.select_related('created_by').filter(
        status='upcoming',
        start_date__gte=now,
        start_date__lte=next_seven_days,
    ).order_by('start_date')
    
    # Add empty tournament form for creation
    from .forms import TournamentForm
    form = TournamentForm()

    # Prepare settings-related context safely
    player_profile = getattr(request.user, 'playerprofile', None)
    organizer_profile = getattr(request.user, 'organizer_profile', None)
    profile_photo_url = player_profile.avatar.url if player_profile and player_profile.avatar else ''
    admin_phone = organizer_profile.contact_phone if organizer_profile else ''

    context = {
        'user': request.user,
        'form': form,
        'total_users': total_users,
        'active_players': active_players,
        'games_today': games_today,
        'completed_tournaments': completed_tournaments,
        'online_users': online_users,
        'total_visits': total_visits,
        'recent_visits': recent_visits,
        'upcoming_tournaments': upcoming_tournaments,
        'show_tournament_form': False,  # Don't show form by default
        'profile_photo_url': profile_photo_url,
        'admin_phone': admin_phone,
    }
    return render(request, 'ttsaadmin/dashboard.html', context)


@login_required
def admin_dashboard_data(request):
    if not request.user.is_ttsa_admin:
        return JsonResponse({'success': False, 'error': 'TTSA Admin access required'}, status=403)

    from datetime import timedelta

    now = timezone.now()
    seven_days_ago = now - timedelta(days=7)
    next_seven_days = now + timedelta(days=7)
    upcoming_tournaments = Tournament.objects.filter(
        status='upcoming',
        start_date__gte=now,
        start_date__lte=next_seven_days,
    ).order_by('start_date')

    tournaments = [
        {
            'id': tournament.id,
            'name': tournament.name,
            'category': tournament.get_category_display(),
            'start_date': timezone.localtime(tournament.start_date).strftime('%b %d, %Y %H:%M'),
            'venue': tournament.venue,
            'current_players': tournament.current_players,
            'max_players': tournament.max_players,
            'available_slots': tournament.available_slots,
            'is_featured': tournament.is_featured,
            'status': tournament.get_status_display(),
        }
        for tournament in upcoming_tournaments
    ]

    return JsonResponse({
        'success': True,
        'stats': {
            'new_accounts': User.objects.filter(date_joined__gte=seven_days_ago).count(),
            'computer_games': ChessGame.objects.filter(created_at__gte=seven_days_ago).count(),
            'multiplayer_games': MultiplayerGame.objects.filter(created_at__gte=seven_days_ago).count(),
            'completed_tournaments': Tournament.objects.filter(status='completed').filter(
                Q(completed_at__gte=seven_days_ago, completed_at__lte=now) |
                Q(completed_at__isnull=True, end_date__gte=seven_days_ago, end_date__lte=now)
            ).count(),
            'total_players': PlayerProfile.objects.filter(user__role__in=['player', 'player_plus']).count(),
            'active_players': PlayerProfile.objects.filter(
                user__role__in=['player', 'player_plus'],
                last_played__gte=(now - timedelta(days=30)).date(),
            ).count(),
            'total_games_played': ChessGame.objects.count() + MultiplayerGame.objects.count(),
            'average_rating': round(
                PlayerProfile.objects.filter(user__role__in=['player', 'player_plus']).aggregate(
                    average_rating=Avg('rating')
                )['average_rating'] or 0
            ),
        },
        'upcoming_tournaments': tournaments,
    })


@login_required
def admin_players_data(request):
    if not request.user.is_ttsa_admin:
        return JsonResponse({'success': False, 'error': 'TTSA Admin access required'}, status=403)

    from datetime import timedelta

    profiles = list(
        PlayerProfile.objects.select_related('user').filter(
            user__role__in=['player', 'player_plus']
        ).order_by('-user__date_joined')
    )
    player_stats = {
        profile.id: {'games_played': 0, 'wins': 0, 'losses': 0}
        for profile in profiles
    }

    for game in ChessGame.objects.filter(
        player_id__in=player_stats,
        result__in=['win', 'loss', 'draw'],
    ).values('player_id').annotate(
        games_played=Count('id'),
        wins=Count('id', filter=Q(result='win')),
        losses=Count('id', filter=Q(result='loss')),
    ):
        player_stats[game['player_id']] = {
            'games_played': game['games_played'],
            'wins': game['wins'],
            'losses': game['losses'],
        }

    user_to_profile = {profile.user_id: profile.id for profile in profiles}
    multiplayer_games = MultiplayerGame.objects.filter(
        status='completed'
    ).values('white_player_id', 'black_player_id', 'result', 'winner')
    for game in multiplayer_games:
        winner = game['winner']
        if winner is None:
            # Legacy rows predating the winner field: direct results map to the
            # winner, draws are neutral, resignation/timeout winners are unknown.
            if game['result'] in ('white', 'black'):
                winner = game['result']
            elif game['result'] == 'draw':
                winner = 'draw'
        for player_id, side in (
            (game['white_player_id'], 'white'),
            (game['black_player_id'], 'black'),
        ):
            profile_id = user_to_profile.get(player_id)
            if profile_id is None:
                continue
            player_stats[profile_id]['games_played'] += 1
            if winner == side:
                player_stats[profile_id]['wins'] += 1
            elif winner in ('white', 'black'):
                player_stats[profile_id]['losses'] += 1

    active_since = (timezone.now() - timedelta(days=30)).date()

    # Get tournament participation count for each player
    from ttsaadmin.models import TournamentPlayer
    player_tournaments = {}
    for tp in TournamentPlayer.objects.filter(
        email__in=[profile.user.email for profile in profiles]
    ).values('email').annotate(
        tournaments_count=Count('id')
    ):
        player_tournaments[tp['email']] = tp['tournaments_count']

    players = [
        {
            'id': profile.user_id,
            'username': profile.user.username,
            'email': profile.user.email,
            'games_played': player_stats[profile.id]['games_played'],
            'wins': player_stats[profile.id]['wins'],
            'losses': player_stats[profile.id]['losses'],
            'rating': profile.rating,
            'status': 'active' if profile.last_played >= active_since else 'inactive',
            'joined': timezone.localtime(profile.user.date_joined).strftime('%b %d, %Y'),
            'phone_number': profile.phone_number or '',
            'id_number': profile.id_number or '',
            'first_name': profile.user.first_name or '',
            'last_name': profile.user.last_name or '',
            'tournaments_count': player_tournaments.get(profile.user.email, 0),
        }
        for profile in profiles
    ]

    return JsonResponse({'success': True, 'players': players})


@ttsa_admin_required
@require_POST
def admin_create_player(request):
    """Create a new player account from admin dashboard"""
    try:
        form = AdminPlayerCreationForm(request.POST)
        if form.is_valid():
            profile = form.save()
            return JsonResponse({
                'success': True,
                'message': f'Player {profile.user.username} created successfully!',
                'player': {
                    'id': profile.user_id,
                    'username': profile.user.username,
                    'email': profile.user.email,
                    'rating': profile.rating,
                    'status': 'active',
                    'joined': timezone.localtime(profile.user.date_joined).strftime('%b %d, %Y'),
                }
            })
        else:
            # Get the first validation error
            error_field = list(form.errors.keys())[0]
            error_message = form.errors[error_field][0]
            return JsonResponse({
                'success': False,
                'error': error_message,
                'field': error_field
            }, status=400)
    except Exception as e:
        logger.exception('Error creating player')
        error_message = str(e)
        
        # Check for specific database errors and provide user-friendly messages
        if 'Duplicate entry' in error_message and 'user_id' in error_message:
            return JsonResponse({
                'success': False,
                'error': 'A player profile for this user already exists. The user account may have been created by another process.'
            }, status=400)
        elif 'Duplicate entry' in error_message and 'username' in error_message:
            return JsonResponse({
                'success': False,
                'error': 'Username already exists. Please choose a different username.'
            }, status=400)
        else:
            return JsonResponse({
                'success': False,
                'error': f'Error creating player: {error_message}'
            }, status=500)


@ttsa_admin_required
@require_POST
def admin_edit_player(request, player_id):
    """Edit an existing player account from admin dashboard"""
    try:
        player = get_object_or_404(User, id=player_id, role__in=['player', 'player_plus'])
        
        form = AdminPlayerEditForm(request.POST, player_instance=player)
        if form.is_valid():
            profile = form.save()
            return JsonResponse({
                'success': True,
                'message': f'Player {profile.user.username} updated successfully!',
                'player': {
                    'id': profile.user_id,
                    'username': profile.user.username,
                    'email': profile.user.email,
                    'rating': profile.rating,
                    'status': 'active' if profile.last_played >= (timezone.now() - timedelta(days=30)).date() else 'inactive',
                    'joined': timezone.localtime(profile.user.date_joined).strftime('%b %d, %Y'),
                    'phone_number': profile.phone_number or '',
                    'id_number': profile.id_number or '',
                    'first_name': profile.user.first_name or '',
                    'last_name': profile.user.last_name or '',
                }
            })
        else:
            # Get the first validation error
            error_field = list(form.errors.keys())[0]
            error_message = form.errors[error_field][0]
            return JsonResponse({
                'success': False,
                'error': error_message,
                'field': error_field
            }, status=400)
    except User.DoesNotExist:
        return JsonResponse({
            'success': False,
            'error': 'Player not found'
        }, status=404)
    except Exception as e:
        logger.exception('Error editing player')
        error_message = str(e)
        
        # Check for specific database errors and provide user-friendly messages
        if 'Duplicate entry' in error_message and 'username' in error_message:
            return JsonResponse({
                'success': False,
                'error': 'Username already exists. Please choose a different username.'
            }, status=400)
        else:
            return JsonResponse({
                'success': False,
                'error': f'Error editing player: {error_message}'
            }, status=500)


@ttsa_admin_required
@require_POST
def admin_delete_player(request, player_id):
    """Delete a player account from admin dashboard"""
    try:
        player = get_object_or_404(User, id=player_id, role__in=['player', 'player_plus'])
        
        username = player.username
        
        # Delete the player (this will cascade to the profile due to ForeignKey)
        # Tournament data is NOT deleted - only the player profile and user account
        player.delete()
        
        return JsonResponse({
            'success': True,
            'message': f'Player {username} deleted successfully!'
        })
    except User.DoesNotExist:
        return JsonResponse({
            'success': False,
            'error': 'Player not found'
        }, status=404)
    except Exception as e:
        logger.exception('Error deleting player')
        return JsonResponse({
            'success': False,
            'error': f'Error deleting player: {str(e)}'
        }, status=500)


@ttsa_admin_required
@require_POST
def admin_bulk_delete_players(request):
    """Bulk delete multiple player accounts from admin dashboard"""
    try:
        import json
        data = json.loads(request.body)
        player_ids = data.get('player_ids', [])
        
        if not player_ids:
            return JsonResponse({
                'success': False,
                'error': 'No player IDs provided'
            }, status=400)
        
        # Get all players to delete
        players = User.objects.filter(
            id__in=player_ids,
            role__in=['player', 'player_plus']
        )
        
        count = players.count()
        
        if count == 0:
            return JsonResponse({
                'success': False,
                'error': 'No valid players found'
            }, status=404)
        
        # Delete players (this will cascade to profiles due to ForeignKey)
        # Tournament data is NOT deleted - only player profiles and user accounts
        usernames = list(players.values_list('username', flat=True))
        players.delete()
        
        return JsonResponse({
            'success': True,
            'message': f'Successfully deleted {count} player(s)',
            'deleted_count': count,
            'deleted_usernames': usernames
        })
    except json.JSONDecodeError:
        return JsonResponse({
            'success': False,
            'error': 'Invalid JSON data'
        }, status=400)
    except Exception as e:
        logger.exception('Error bulk deleting players')
        return JsonResponse({
            'success': False,
            'error': f'Error deleting players: {str(e)}'
        }, status=500)


@login_required
@require_GET
def admin_search_players(request):
    """API endpoint to search players by ID, passport (id_number), phone, email, or username"""
    if not request.user.is_ttsa_admin:
        return JsonResponse({'success': False, 'error': 'TTSA Admin access required'}, status=403)
    
    search_query = request.GET.get('q', '').strip()
    
    if not search_query:
        return JsonResponse({'success': False, 'error': 'Search query is required'}, status=400)
    
    try:
        from django.core.cache import cache
        
        # Create cache key for this search
        cache_key = f'admin_player_search_{search_query.lower()}'
        cached_results = cache.get(cache_key)
        
        if cached_results:
            return JsonResponse({
                'success': True,
                'players': cached_results,
                'cached': True
            })
        
        # Optimized search with exact matches first
        exact_matches = PlayerProfile.objects.select_related('user').filter(
            Q(user__id__iexact=search_query) |
            Q(id_number__iexact=search_query) |
            Q(phone_number__iexact=search_query) |
            Q(user__email__iexact=search_query) |
            Q(user__username__iexact=search_query)
        ).only('user__id', 'user__username', 'user__email', 'user__first_name', 'user__last_name', 'phone_number', 'id_number', 'rating')[:10]
        
        # If no exact matches, do partial search
        if not exact_matches:
            players = PlayerProfile.objects.select_related('user').filter(
                Q(user__id__icontains=search_query) |
                Q(id_number__icontains=search_query) |
                Q(phone_number__icontains=search_query) |
                Q(user__email__icontains=search_query) |
                Q(user__username__icontains=search_query)
            ).only('user__id', 'user__username', 'user__email', 'user__first_name', 'user__last_name', 'phone_number', 'id_number', 'rating')[:10]
        else:
            players = exact_matches
        
        players_data = [
            {
                'id': profile.user_id,
                'username': profile.user.username,
                'email': profile.user.email,
                'rating': profile.rating,
                'phone_number': profile.phone_number or '',
                'id_number': profile.id_number or '',
                'first_name': profile.user.first_name or '',
                'last_name': profile.user.last_name or '',
            }
            for profile in players
        ]
        
        # Cache results for 5 minutes
        cache.set(cache_key, players_data, 300)
        
        return JsonResponse({
            'success': True,
            'players': players_data,
            'cached': False
        })
        
    except Exception as e:
        logger.exception('Error searching players')
        return JsonResponse({
            'success': False,
            'error': f'Error searching players: {str(e)}'
        }, status=500)


@login_required
def add_youtube_channel(request):
    """View for adding a YouTube channel"""
    if not request.user.is_ttsa_admin:
        messages.error(request, 'You do not have permission to add YouTube channels.')
        return redirect('chess_game')
    
    if request.method == 'POST':
        form = YouTubeChannelForm(request.POST)
        if form.is_valid():
            try:
                channel = form.save()
                
                # Return JSON if requested via AJAX
                if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                    return JsonResponse({'success': True, 'message': f'Successfully added YouTube channel: {channel.channel_name}'})
                
                messages.success(
                    request,
                    f'Successfully added YouTube channel: {channel.channel_name}'
                )
                return redirect('youtube_channels_list')
            except Exception as e:
                # Return JSON if requested via AJAX
                if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                    return JsonResponse({'success': False, 'error': str(e)})
                
                messages.error(
                    request,
                    f'Error saving channel: {str(e)}'
                )
        else:
            # Return JSON if requested via AJAX
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                errors = {field: errors[0] for field, errors in form.errors.items()}
                return JsonResponse({'success': False, 'error': 'Please correct the errors in the form.', 'errors': errors})
            
            messages.error(
                request,
                'Please correct the errors in the form.'
            )
    else:
        form = YouTubeChannelForm()
    
    context = {
        'form': form,
        'user': request.user,
    }
    return render(request, 'ttsaadmin/add_youtube_channel.html', context)


@login_required
def youtube_channels_list(request):
    """View for listing all YouTube channels"""
    channels = YouTubeChannel.objects.filter(is_active=True).order_by('-created_at')
    
    # Return JSON if requested via AJAX
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        channels_data = [{
            'id': channel.id,
            'channel_id': channel.channel_id,
            'channel_url': channel.channel_url,
            'channel_name': channel.channel_name,
            'channel_description': channel.channel_description,
            'channel_thumbnail_url': channel.channel_thumbnail_url,
            'video_count': channel.video_count,
            'view_count': channel.view_count,
            'created_at': channel.created_at.isoformat(),
        } for channel in channels]
        return JsonResponse({'channels': channels_data})
    
    # For non-AJAX requests, redirect to dashboard since channels are now integrated there
    from django.shortcuts import redirect
    return redirect('admin_dashboard')


@login_required
@require_POST
def validate_channel_api(request):
    """API endpoint for validating YouTube channel before submission"""
    try:
        import json
        data = json.loads(request.body)
        channel_url = data.get('channel_url')
        
        if not channel_url:
            return JsonResponse({'success': False, 'error': 'Channel URL is required'})
        
        # Validate and fetch metadata
        channel_metadata = validate_and_fetch_channel_metadata(channel_url)
        
        # Check if channel already exists
        if YouTubeChannel.objects.filter(channel_id=channel_metadata['channel_id']).exists():
            return JsonResponse({'success': False, 'error': 'This YouTube channel has already been added'})
        
        return JsonResponse({
            'success': True,
            'channel_id': channel_metadata['channel_id'],
            'channel_url': channel_metadata['channel_url'],
            'channel_name': channel_metadata['channel_name'],
            'channel_description': channel_metadata['channel_description'],
            'channel_thumbnail_url': channel_metadata['channel_thumbnail_url'],
            'video_count': channel_metadata['video_count'],
        })
        
    except YouTubeChannelError as e:
        return JsonResponse({'success': False, 'error': str(e)})
    except Exception as e:
        return JsonResponse({'success': False, 'error': f'An error occurred: {str(e)}'})


@login_required
def add_video_lesson(request):
    """View for adding a YouTube video lesson"""
    if not request.user.is_ttsa_admin:
        messages.error(request, 'You do not have permission to add video lessons.')
        return redirect('chess_game')
    
    if request.method == 'POST':
        form = VideoLessonForm(request.POST)
        if form.is_valid():
            try:
                video = form.save()
                
                # Return JSON if requested via AJAX
                if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                    return JsonResponse({'success': True, 'message': f'Successfully added video lesson: {video.title}'})
                
                messages.success(
                    request,
                    f'Successfully added video lesson: {video.title}'
                )
                return redirect('video_library')
            except Exception as e:
                # Return JSON if requested via AJAX
                if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                    return JsonResponse({'success': False, 'error': str(e)})
                
                messages.error(
                    request,
                    f'Error saving video: {str(e)}'
                )
        else:
            # Return JSON if requested via AJAX
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                errors = {field: errors[0] for field, errors in form.errors.items()}
                return JsonResponse({'success': False, 'error': 'Please correct the errors in the form.', 'errors': errors})
            
            messages.error(
                request,
                'Please correct the errors in the form.'
            )
    else:
        form = VideoLessonForm()
    
    context = {
        'form': form,
        'user': request.user,
    }
    return render(request, 'ttsaadmin/add_video_lesson.html', context)


@login_required
def video_library(request):
    """View for listing all video lessons with pagination"""
    videos = VideoLesson.objects.all().order_by('order', '-created_at')
    
    # Return JSON if requested via AJAX
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        # Get pagination parameters
        page = int(request.GET.get('page', 1))
        per_page = int(request.GET.get('per_page', 10))
        
        # Apply pagination
        paginator = Paginator(videos, per_page)
        videos_page = paginator.get_page(page)
        
        videos_data = [{
            'id': video.id,
            'title': video.title,
            'description': video.description,
            'youtube_id': video.youtube_id,
            'thumbnail_url': video.thumbnail_url,
            'channel_name': video.channel_name,
            'duration': video.duration,
            'category': video.category,
            'difficulty': video.difficulty,
            'views': video.views,
            'created_at': video.created_at.isoformat(),
        } for video in videos_page]
        
        return JsonResponse({
            'videos': videos_data,
            'has_next': videos_page.has_next(),
            'has_previous': videos_page.has_previous(),
            'current_page': page,
            'total_pages': paginator.num_pages,
            'total_count': paginator.count
        })
    
    # For non-AJAX requests, redirect to dashboard since videos are now integrated there
    from django.shortcuts import redirect
    return redirect('admin_dashboard')


@login_required
@require_POST
def validate_video_api(request):
    """API endpoint for validating YouTube video before submission"""
    try:
        import json
        data = json.loads(request.body)
        video_url = data.get('video_url')
        
        if not video_url:
            return JsonResponse({'success': False, 'error': 'Video URL is required'})
        
        # Check if video already exists
        from .youtube_utils import extract_video_id
        video_id = extract_video_id(video_url)
        if video_id and VideoLesson.objects.filter(youtube_id=video_id).exists():
            return JsonResponse({'success': False, 'error': 'This YouTube video has already been added'})
        
        # Validate and fetch metadata
        video_metadata = validate_and_fetch_video_metadata(video_url)
        
        return JsonResponse({
            'success': True,
            'video_id': video_metadata['video_id'],
            'video_url': video_metadata['video_url'],
            'title': video_metadata['title'],
            'description': video_metadata.get('description', ''),
            'channel_name': video_metadata.get('channel_name', video_metadata.get('author_name', '')),
            'thumbnail_url': video_metadata['thumbnail_url'],
            'duration': video_metadata.get('duration', ''),
        })
        
    except YouTubeVideoError as e:
        return JsonResponse({'success': False, 'error': str(e)})
    except Exception as e:
        return JsonResponse({'success': False, 'error': f'An error occurred: {str(e)}'})


@login_required
@require_POST
def delete_video_lesson(request, video_id):
    """API endpoint for deleting a video lesson"""
    try:
        video = VideoLesson.objects.get(id=video_id)
        video.delete()
        
        # Return JSON if requested via AJAX
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({'success': True, 'message': 'Video deleted successfully'})
        
        messages.success(request, 'Video deleted successfully')
        return redirect('video_library')
        
    except VideoLesson.DoesNotExist:
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({'success': False, 'error': 'Video not found'})
        
        messages.error(request, 'Video not found')
        return redirect('video_library')
    except Exception as e:
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({'success': False, 'error': str(e)})
        
        messages.error(request, f'Error deleting video: {str(e)}')
        return redirect('video_library')


@login_required
@require_POST
def delete_youtube_channel(request, channel_id):
    """API endpoint for deleting a YouTube channel"""
    try:
        channel = YouTubeChannel.objects.get(id=channel_id)
        channel.delete()
        
        # Return JSON if requested via AJAX
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({'success': True, 'message': 'Channel deleted successfully'})
        
        messages.success(request, 'Channel deleted successfully')
        return redirect('youtube_channels_list')
        
    except YouTubeChannel.DoesNotExist:
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({'success': False, 'error': 'Channel not found'})
        
        messages.error(request, 'Channel not found')
        return redirect('youtube_channels_list')
    except Exception as e:
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({'success': False, 'error': str(e)})
        
        messages.error(request, f'Error deleting channel: {str(e)}')
        return redirect('youtube_channels_list')


@login_required
@require_POST
def sync_channel_videos(request):
    """API endpoint to sync videos from YouTube channels"""
    try:
        import json
        data = json.loads(request.body)
        channel_id = data.get('channel_id')
        category = data.get('category', 'strategy')
        difficulty = data.get('difficulty', 'intermediate')
        
        # Validate category and difficulty
        valid_categories = ['openings', 'middlegame', 'endgames', 'tactics', 'strategy']
        valid_difficulties = ['beginner', 'intermediate', 'advanced']
        
        if category not in valid_categories:
            return JsonResponse({'success': False, 'error': f'Invalid category. Valid options: {valid_categories}'})
        
        if difficulty not in valid_difficulties:
            return JsonResponse({'success': False, 'error': f'Invalid difficulty. Valid options: {valid_difficulties}'})
        
        # Get channels to sync - resolve handles/URLs to stored channel IDs
        from .youtube_utils import extract_channel_id, resolve_channel_id_from_page

        if channel_id:
            candidates = {channel_id, extract_channel_id(channel_id)}
            resolved_id = resolve_channel_id_from_page(channel_id)
            if resolved_id:
                candidates.add(resolved_id)
            channels = YouTubeChannel.objects.filter(
                Q(channel_id__in=candidates)
                | Q(channel_url__in=list(candidates) + [
                    f'https://www.youtube.com/channel/{c}' for c in candidates if c
                ]),
                is_active=True,
            )
            if not channels.exists():
                return JsonResponse({'success': False, 'error': f'Channel not found or not active: {channel_id}'})
        else:
            channels = YouTubeChannel.objects.filter(is_active=True)

        if not channels.exists():
            return JsonResponse({'success': False, 'error': 'No active YouTube channels found'})

        # Sync videos synchronously - bulk insert keeps this fast even for
        # large channels (Data API -> innertube -> RSS fallback chain)
        from .youtube_utils import fetch_channel_videos_auto, bulk_save_video_lessons, YouTubeChannelError

        total_added = 0
        total_skipped = 0
        errors = []

        for channel in channels:
            try:
                videos = fetch_channel_videos_auto(channel.channel_id, max_results=0)
                added_count, skipped_count = bulk_save_video_lessons(videos, category, difficulty)
                total_added += added_count
                total_skipped += skipped_count

            except YouTubeChannelError as e:
                errors.append(f'{channel.channel_name}: {str(e)}')
            except Exception as e:
                errors.append(f'{channel.channel_name}: {str(e)}')

        if errors and total_added == 0 and total_skipped == 0:
            return JsonResponse({'success': False, 'error': '; '.join(errors)})

        message = f'Sync completed. Added {total_added} videos, skipped {total_skipped} existing videos.'
        if errors:
            message += f' ({len(errors)} channel(s) failed: {"; ".join(errors)})'

        return JsonResponse({
            'success': True,
            'message': message,
            'videos_added': total_added,
            'videos_skipped': total_skipped,
        })
        
    except Exception as e:
        return JsonResponse({'success': False, 'error': f'An error occurred: {str(e)}'})


@login_required
@require_GET
def get_notifications(request):
    """API endpoint to get user notifications"""
    try:
        notifications = SyncNotification.objects.filter(
            user=request.user,
            is_read=False
        ).order_by('-created_at')[:10]
        
        notifications_data = [{
            'id': notification.id,
            'type': notification.notification_type,
            'title': notification.title,
            'message': notification.message,
            'channel_name': notification.channel_name,
            'video_title': notification.video_title,
            'videos_added': notification.videos_added,
            'videos_skipped': notification.videos_skipped,
            'created_at': notification.created_at.isoformat(),
        } for notification in notifications]
        
        unread_count = SyncNotification.objects.filter(user=request.user, is_read=False).count()
        
        return JsonResponse({
            'success': True,
            'notifications': notifications_data,
            'unread_count': unread_count
        })
        
    except Exception as e:
        return JsonResponse({'success': False, 'error': f'An error occurred: {str(e)}'})


@login_required
@require_POST
def mark_notification_read(request, notification_id):
    """API endpoint to mark notification as read"""
    try:
        notification = SyncNotification.objects.get(id=notification_id, user=request.user)
        notification.is_read = True
        notification.save()
        
        return JsonResponse({'success': True})
        
    except SyncNotification.DoesNotExist:
        return JsonResponse({'success': False, 'error': 'Notification not found'})
    except Exception as e:
        return JsonResponse({'success': False, 'error': f'An error occurred: {str(e)}'})


# Tournament Management Views

@login_required
def tournament_list(request):
    """View for listing tournaments with search, filtering, and pagination"""
    if not request.user.can_manage_tournaments:
        messages.error(request, 'You do not have permission to access tournament management.')
        return redirect('tournaments')
    search_form = TournamentSearchForm(request.GET)
    tournaments = Tournament.objects.select_related('created_by').prefetch_related('players')
    
    # Apply filters
    if search_form.is_valid():
        cleaned_data = search_form.cleaned_data
        
        # Search
        search = cleaned_data.get('search')
        if search:
            tournaments = tournaments.filter(
                Q(name__icontains=search) |
                Q(venue__icontains=search) |
                Q(description__icontains=search)
            )
        
        # Category filter
        category = cleaned_data.get('category')
        if category:
            tournaments = tournaments.filter(category=category)
        
        # Status filter
        status = cleaned_data.get('status')
        if status:
            tournaments = tournaments.filter(status=status)
        
        # Date range filter
        date_from = cleaned_data.get('date_from')
        if date_from:
            tournaments = tournaments.filter(start_date__date__gte=date_from)
        
        date_to = cleaned_data.get('date_to')
        if date_to:
            tournaments = tournaments.filter(start_date__date__lte=date_to)
        
        # Sorting
        sort_by = cleaned_data.get('sort_by') or '-created_at'
        tournaments = tournaments.order_by(sort_by)
    
    # Pagination
    paginator = Paginator(tournaments, 12)  # 12 tournaments per page
    page_number = request.GET.get('page', 1)
    page_obj = paginator.get_page(page_number)
    
    context = {
        'page_obj': page_obj,
        'search_form': search_form,
        'total_tournaments': tournaments.count(),
    }
    
    # Return JSON if requested via AJAX
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        tournaments_data = []
        for tournament in page_obj:
            tournaments_data.append({
                'id': tournament.id,
                'name': tournament.name,
                'venue': tournament.venue,
                'category': tournament.category,
                'format': tournament.format,
                'rounds': tournament.rounds,
                'time_control': tournament.time_control,
                'start_date': tournament.start_date.isoformat(),
                'end_date': tournament.end_date.isoformat(),
                'registration_deadline': tournament.registration_deadline.isoformat(),
                'entry_fee': float(tournament.entry_fee),
                'max_players': tournament.max_players,
                'current_players': tournament.registered_players_count,
                'available_slots': tournament.available_slots,
                'status': tournament.status,
                'is_active': tournament.is_active,
                'is_featured': tournament.is_featured,
                'created_by': tournament.created_by.username,
                'created_at': tournament.created_at.isoformat(),
                'updated_at': tournament.updated_at.isoformat(),
            })
        
        return JsonResponse({
            'success': True,
            'tournaments': tournaments_data,
            'has_next': page_obj.has_next(),
            'has_previous': page_obj.has_previous(),
            'num_pages': page_obj.paginator.num_pages,
            'current_page': page_obj.number,
            'total_count': tournaments.count(),
        })
    
    return render(request, 'ttsaadmin/tournament_list.html', context)


@login_required
def tournament_create(request):
    """View for creating new tournaments"""
    if not request.user.can_manage_tournaments:
        messages.error(request, 'You do not have permission to create tournaments. Upgrade to PLAYER_PLUS to create and manage tournaments.')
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
                    
                    # Return JSON if requested via AJAX
                    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                        return JsonResponse({
                            'success': True,
                            'message': f'Tournament "{tournament.name}" has been created successfully!'
                        })
                    
                    messages.success(
                        request, 
                        f'Tournament "{tournament.name}" has been created successfully!'
                    )
                    return redirect('admin_dashboard')
                    
            except Exception as e:
                # Return JSON if requested via AJAX
                if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                    return JsonResponse({
                        'success': False,
                        'error': f'An error occurred while creating the tournament: {str(e)}'
                    })
                
                messages.error(
                    request,
                    f'An error occurred while creating the tournament: {str(e)}'
                )
        else:
            # Return JSON if requested via AJAX
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return JsonResponse({
                    'success': False,
                    'error': 'Please correct the errors below and try again.',
                    'errors': form.errors
                })
            
            messages.error(
                request,
                'Please correct the errors below and try again.'
            )
    else:
        form = TournamentForm()
    
    # Get dashboard context
    from django.db.models import Count, Q
    from datetime import datetime, timedelta
    from .models import Tournament, TournamentPlayer
    from ttsa_app.models import PlayerProfile, ChessGame, MultiplayerGame
    
    # Get statistics
    total_users = User.objects.count()
    active_players = PlayerProfile.objects.filter(
        last_played__gte=timezone.now() - timedelta(days=30)
    ).count()
    
    # Games today (both single player and multiplayer)
    today = timezone.now().date()
    games_today = ChessGame.objects.filter(created_at__date=today).count() + \
                  MultiplayerGame.objects.filter(created_at__date=today).count()
    
    # Get upcoming tournaments
    upcoming_tournaments = Tournament.objects.select_related('created_by').filter(
        status__in=['ongoing', 'upcoming', 'completed']
    ).order_by('start_date')[:10]
    
    context = {
        'form': form,
        'total_users': total_users,
        'active_players': active_players,
        'games_today': games_today,
        'upcoming_tournaments': upcoming_tournaments,
        'show_tournament_form': True  # Flag to show the tournament form on load
    }
    
    return render(request, 'ttsaadmin/dashboard.html', context)


@login_required
def tournament_detail(request, tournament_id):
    """View for tournament details"""
    if not request.user.is_authenticated or not request.user.can_manage_tournaments:
        messages.error(request, 'You do not have permission to view tournament management details.')
        return redirect('tournaments')
    tournament = get_object_or_404(
        Tournament.objects.select_related('created_by').prefetch_related('players', 'games'),
        id=tournament_id
    )
    
    # Get tournament statistics
    players = tournament.players.filter(status='confirmed').order_by('-points', '-buchholz', '-sonneborn_berger')
    games = tournament.games.select_related('white_player', 'black_player').order_by('round_number', 'board_number')
    
    # Calculate statistics
    total_games = games.count()
    completed_games = games.filter(status='completed').count()
    current_round = games.aggregate(max_round=Max('round_number'))['max_round'] or 0
    
    context = {
        'tournament': tournament,
        'players': players,
        'games': games,
        'total_games': total_games,
        'completed_games': completed_games,
        'current_round': current_round,
    }
    
    return render(request, 'ttsaadmin/tournament_detail.html', context)


@login_required
def tournament_edit(request, tournament_id):
    """View for editing a tournament"""
    
    if not request.user.can_manage_tournaments:
        messages.error(request, 'You do not have permission to edit tournaments.')
        return redirect('tournaments')
    
    from .models import Tournament, TournamentPlayer
    from ttsa_app.models import PlayerProfile, ChessGame, MultiplayerGame
    
    tournament = get_object_or_404(Tournament, id=tournament_id)
    
    if request.method == 'POST':
        form = TournamentForm(request.POST, instance=tournament)
        if form.is_valid():
            try:
                tournament = form.save()
                
                # Return JSON if requested via AJAX
                if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                    return JsonResponse({
                        'success': True, 
                        'message': f'Tournament "{tournament.name}" updated successfully!'
                    })
                
                messages.success(request, f'Tournament "{tournament.name}" updated successfully!')
                return redirect('admin_dashboard')
                
            except Exception as e:
                # Return JSON if requested via AJAX
                if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                    return JsonResponse({'success': False, 'error': str(e)})
                
                messages.error(request, f'Error updating tournament: {str(e)}')
        else:
            # Return JSON if requested via AJAX
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return JsonResponse({
                    'success': False, 
                    'error': 'Form validation failed',
                    'errors': form.errors
                })
            
            messages.error(request, 'Please correct the errors below and try again.')
    else:
        form = TournamentForm(instance=tournament)
    
    # Get dashboard context
    from django.db.models import Count, Q
    from datetime import datetime, timedelta
    
    # Get statistics
    total_users = User.objects.count()
    active_players = PlayerProfile.objects.filter(
        last_played__gte=timezone.now() - timedelta(days=30)
    ).count()
    
    # Games today (both single player and multiplayer)
    today = timezone.now().date()
    games_today = ChessGame.objects.filter(created_at__date=today).count() + \
                  MultiplayerGame.objects.filter(created_at__date=today).count()
    
    # Get upcoming tournaments
    upcoming_tournaments = Tournament.objects.select_related('created_by').filter(
        status__in=['ongoing', 'upcoming', 'completed']
    ).order_by('start_date')[:10]
    
    context = {
        'form': form,
        'total_users': total_users,
        'active_players': active_players,
        'games_today': games_today,
        'upcoming_tournaments': upcoming_tournaments,
        'show_tournament_form': True,  # Flag to show the tournament form on load
        'edit_tournament': tournament  # Pass tournament data for edit mode
    }
    
    return render(request, 'ttsaadmin/dashboard.html', context)


@require_POST
def tournament_delete(request, tournament_id):
    """View for deleting a tournament"""
    
    # Check if user is authenticated for API requests
    if not request.user.is_authenticated:
        return JsonResponse({
            'success': False, 
            'error': 'Authentication required'
        }, status=401)
    
    if not request.user.can_manage_tournaments:
        return JsonResponse({
            'success': False,
            'error': 'You do not have permission to delete tournaments.'
        }, status=403)
    
    tournament = get_object_or_404(Tournament, id=tournament_id)
    
    try:
        tournament_name = tournament.name
        tournament.delete()
        
        # Return JSON if requested via AJAX
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({
                'success': True, 
                'message': f'Tournament "{tournament_name}" deleted successfully!'
            })
        
        messages.success(request, f'Tournament "{tournament_name}" deleted successfully!')
        return redirect('player_tournament_list')

    except Exception as e:
        # Return JSON if requested via AJAX
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({'success': False, 'error': str(e)})
        
        messages.error(request, f'Error deleting tournament: {str(e)}')
        return redirect('tournament_detail', tournament_id=tournament_id)


def tournament_players(request, tournament_id):
    """View for managing tournament players"""
    
    # Check if user is authenticated for API requests
    if not request.user.is_authenticated:
        return JsonResponse({
            'success': False, 
            'error': 'Authentication required'
        }, status=401)
    
    if not request.user.can_manage_tournaments:
        return JsonResponse({
            'success': False,
            'error': 'You do not have permission to manage tournament players.'
        }, status=403)
    
    tournament = get_object_or_404(Tournament, id=tournament_id)
    players = tournament.players.select_related('tournament').order_by('-points', '-buchholz', '-sonneborn_berger')
    
    if request.method == 'POST':
        form = TournamentPlayerForm(request.POST)
        if form.is_valid():
            try:
                player = form.save(commit=False)
                player.tournament = tournament
                player.save()
                
                # Update tournament player count
                tournament.current_players = tournament.players.filter(status='registered').count()
                tournament.save()
                
                # Return JSON if requested via AJAX
                if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                    return JsonResponse({
                        'success': True, 
                        'message': f'Player "{player.player_name}" added successfully!',
                        'player': {
                            'id': player.id,
                            'player_name': player.player_name,
                            'rating': player.rating,
                            'points': float(player.points),
                            'wins': player.wins,
                            'losses': player.losses,
                            'draws': player.draws,
                            'status': player.status,
                        }
                    })
                
                messages.success(request, f'Player "{player.player_name}" added successfully!')
                return redirect('tournament_players', tournament_id=tournament_id)
                
            except Exception as e:
                # Return JSON if requested via AJAX
                if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                    return JsonResponse({'success': False, 'error': str(e)})
                
                messages.error(request, f'Error adding player: {str(e)}')
        else:
            # Return JSON if requested via AJAX
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return JsonResponse({
                    'success': False, 
                    'error': 'Form validation failed',
                    'errors': form.errors
                })
    else:
        form = TournamentPlayerForm()
    
    context = {
        'tournament': tournament,
        'players': players,
        'form': form,
    }
    
    return render(request, 'ttsaadmin/tournament_players.html', context)


@login_required
def tournament_remove_player(request, tournament_id, player_id):
    """View for removing a player from tournament"""
    
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'POST method required'}, status=405)
    """View for removing a player from tournament"""
    
    if not request.user.can_manage_tournaments:
        return JsonResponse({
            'success': False,
            'error': 'You do not have permission to remove tournament players.'
        }, status=403)
    
    tournament = get_object_or_404(Tournament, id=tournament_id)
    player = get_object_or_404(TournamentPlayer, id=player_id, tournament=tournament)
    
    try:
        player_name = player.player_name
        player.delete()
        
        # Update tournament player count
        tournament.current_players = tournament.players.filter(status='registered').count()
        tournament.save()
        
        return JsonResponse({
            'success': True, 
            'message': f'Player "{player_name}" removed successfully!'
        })
        
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=500)


@login_required
def tournament_games(request, tournament_id):
    """View for managing tournament games"""
    if not request.user.can_manage_tournaments:
        messages.error(request, 'You do not have permission to manage tournament games.')
        return redirect('tournaments')
    
    tournament = get_object_or_404(Tournament, id=tournament_id)
    games = tournament.games.select_related('white_player', 'black_player').order_by('round_number', 'board_number')
    
    # Group games by round
    rounds = {}
    for game in games:
        round_num = game.round_number
        if round_num not in rounds:
            rounds[round_num] = []
        rounds[round_num].append(game)
    
    context = {
        'tournament': tournament,
        'rounds': rounds,
        'current_round': max(rounds.keys()) if rounds else 0,
    }
    
    return render(request, 'ttsaadmin/tournament_games.html', context)


@login_required
@require_POST
def tournament_update_game_result(request, tournament_id, game_id):
    """View for updating game result"""
    if not request.user.can_manage_tournaments:
        return JsonResponse({'success': False, 'error': 'You do not have permission to update game results.'}, status=403)
    
    tournament = get_object_or_404(Tournament, id=tournament_id)
    game = get_object_or_404(TournamentGame, id=game_id, tournament=tournament)
    
    try:
        result = request.POST.get('result')
        if result in dict(TournamentGame.RESULT_CHOICES):
            game.result = result
            if result != '*':
                game.status = 'completed'
                game.completed_at = timezone.now()
            game.save()
            
            # Update player statistics
            update_player_statistics(tournament)
            
            # Return JSON if requested via AJAX
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return JsonResponse({
                    'success': True, 
                    'message': 'Game result updated successfully!'
                })
            
            messages.success(request, 'Game result updated successfully!')
        else:
            raise ValidationError('Invalid result')
            
    except Exception as e:
        # Return JSON if requested via AJAX
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({'success': False, 'error': str(e)})
        
        messages.error(request, f'Error updating game result: {str(e)}')
    
    return redirect('tournament_games', tournament_id=tournament_id)


def update_player_statistics(tournament):
    """Update player statistics based on game results"""
    from django.db.models import Max
    
    players = tournament.players.all()
    
    for player in players:
        # Reset statistics
        player.wins = 0
        player.losses = 0
        player.draws = 0
        player.points = 0
        
        # Calculate from games
        white_games = tournament.games.filter(white_player=player, status='completed')
        black_games = tournament.games.filter(black_player=player, status='completed')
        
        for game in white_games:
            if game.result == '1-0':
                player.wins += 1
                player.points += 1
            elif game.result == '0-1':
                player.losses += 1
            elif game.result == '½-½':
                player.draws += 1
                player.points += 0.5
        
        for game in black_games:
            if game.result == '1-0':
                player.losses += 1
            elif game.result == '0-1':
                player.wins += 1
                player.points += 1
            elif game.result == '½-½':
                player.draws += 1
                player.points += 0.5
        
        player.save()
    
    # Update rankings and tie-breaks (simplified version)
    ranked_players = players.filter(status='confirmed').order_by('-points', '-buchholz', '-sonneborn_berger', 'player_name')
    for rank, player in enumerate(ranked_players, 1):
        player.rank = rank
        player.save()


def tournament_api_data(request, tournament_id=None):
    """API endpoint for tournament data"""
    
    # Check if user is authenticated for API requests
    if not request.user.is_authenticated:
        return JsonResponse({
            'success': False, 
            'error': 'Authentication required'
        }, status=401)
    
    if not request.user.can_manage_tournaments:
        return JsonResponse({
            'success': False,
            'error': 'You do not have permission to access tournament management data.'
        }, status=403)
    
    if tournament_id:
        # Single tournament data
        tournament = get_object_or_404(
            Tournament.objects.select_related('created_by').prefetch_related('players', 'games'),
            id=tournament_id
        )
        
        players_data = []
        for player in tournament.players.filter(status='registered'):
            players_data.append({
                'id': player.id,
                'player_name': player.player_name,
                'rating': player.rating,
                'email': player.email,
                'phone': player.phone,
                'category': player.category,
                'points': float(player.points),
                'wins': player.wins,
                'losses': player.losses,
                'draws': player.draws,
                'buchholz': float(player.buchholz),
                'sonneborn_berger': float(player.sonneborn_berger),
                'status': player.status,
                'rank': player.rank,
                'registered_at': player.registered_at.isoformat(),
            })
        
        games_data = []
        for game in tournament.games.all():
            games_data.append({
                'id': game.id,
                'round_number': game.round_number,
                'board_number': game.board_number,
                'white_player': {
                    'id': game.white_player.id,
                    'name': game.white_player.player_name,
                    'rating': game.white_player.rating,
                },
                'black_player': {
                    'id': game.black_player.id,
                    'name': game.black_player.player_name,
                    'rating': game.black_player.rating,
                },
                'result': game.result,
                'status': game.status,
                'scheduled_time': game.scheduled_time.isoformat(),
                'started_at': game.started_at.isoformat() if game.started_at else None,
                'completed_at': game.completed_at.isoformat() if game.completed_at else None,
                'pgn': game.pgn,
                'moves_count': game.moves_count,
            })
        
        data = {
            'success': True,
            'tournament': {
                'id': tournament.id,
                'name': tournament.name,
                'description': tournament.description,
                'venue': tournament.venue,
                'category': tournament.category,
                'format': tournament.format,
                'rounds': tournament.rounds,
                'time_control': tournament.time_control,
                'start_date': tournament.start_date.isoformat(),
                'end_date': tournament.end_date.isoformat(),
                'registration_deadline': tournament.registration_deadline.isoformat(),
                'entry_fee': float(tournament.entry_fee),
                'max_players': tournament.max_players,
                'current_players': tournament.registered_players_count,
                'available_slots': tournament.available_slots,
                'status': tournament.status,
                'is_active': tournament.is_active,
                'is_featured': tournament.is_featured,
                'created_by': tournament.created_by.username,
                'created_at': tournament.created_at.isoformat(),
                'updated_at': tournament.updated_at.isoformat(),
            },
            'players': players_data,
            'games': games_data,
        }
        
    else:
        # All tournaments data (with pagination)
        tournaments = Tournament.objects.select_related('created_by').prefetch_related('players')
        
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
        
        status = request.GET.get('status')
        if status:
            tournaments = tournaments.filter(status=status)
        
        # Pagination
        page = int(request.GET.get('page', 1))
        per_page = int(request.GET.get('per_page', 12))
        paginator = Paginator(tournaments, per_page)
        page_obj = paginator.get_page(page)
        
        tournaments_list = []
        for tournament in page_obj:
            tournaments_list.append({
                'id': tournament.id,
                'name': tournament.name,
                'venue': tournament.venue,
                'category': tournament.category,
                'format': tournament.format,
                'rounds': tournament.rounds,
                'time_control': tournament.time_control,
                'start_date': tournament.start_date.isoformat(),
                'end_date': tournament.end_date.isoformat(),
                'registration_deadline': tournament.registration_deadline.isoformat(),
                'entry_fee': float(tournament.entry_fee),
                'max_players': tournament.max_players,
                'current_players': tournament.registered_players_count,
                'available_slots': tournament.available_slots,
                'status': tournament.status,
                'is_active': tournament.is_active,
                'is_featured': tournament.is_featured,
                'created_by': tournament.created_by.username,
                'created_at': tournament.created_at.isoformat(),
                'updated_at': tournament.updated_at.isoformat(),
            })
        
        response_data = {
            'success': True,
            'tournaments': tournaments_list,
            'pagination': {
                'current_page': page_obj.number,
                'total_pages': page_obj.paginator.num_pages,
                'has_next': page_obj.has_next(),
                'has_previous': page_obj.has_previous(),
                'total_count': tournaments.count(),
            }
        }
    
    if tournament_id:
        return JsonResponse(data)
    else:
        return JsonResponse(response_data)


# Round Management Views
@tournament_manager_required
def tournament_rounds_api(request, tournament_id):
    """API endpoint for tournament rounds management"""
    
    if not request.user.is_authenticated:
        return JsonResponse({'success': False, 'error': 'Authentication required'}, status=401)
    
    tournament = get_object_or_404(Tournament, id=tournament_id)
    
    if request.method == 'GET':
        # Get all rounds for tournament
        rounds = TournamentRound.objects.filter(tournament=tournament).order_by('round_number')
        
        rounds_data = []
        for round_obj in rounds:
            rounds_data.append({
                'id': round_obj.id,
                'round_number': round_obj.round_number,
                'status': round_obj.status,
                'start_time': round_obj.start_time.isoformat() if round_obj.start_time else None,
                'end_time': round_obj.end_time.isoformat() if round_obj.end_time else None,
                'pairings_generated_at': round_obj.pairings_generated_at.isoformat() if round_obj.pairings_generated_at else None,
                'time_control': round_obj.time_control,
                'games_count': round_obj.games_count,
                'completed_games_count': round_obj.completed_games_count,
                'bye_players': [{'id': p.id, 'name': p.player_name} for p in round_obj.bye_players.all()]
            })
        
        return JsonResponse({
            'success': True,
            'rounds': rounds_data,
            'current_round': rounds.filter(status='active').first().round_number if rounds.filter(status='active').exists() else None
        })
    
    return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)


@login_required
def generate_next_round(request, tournament_id):
    """API endpoint to generate pairings for next round"""
    
    if not request.user.is_authenticated:
        return JsonResponse({'success': False, 'error': 'Authentication required'}, status=401)
    
    if not request.user.can_manage_tournaments:
        return JsonResponse({'success': False, 'error': 'You do not have permission to generate rounds.'}, status=403)
    
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)
    
    tournament = get_object_or_404(Tournament, id=tournament_id)
    
    try:
        from .pairing_manager import get_pairing_manager
        
        pairing_manager = get_pairing_manager()
        result = pairing_manager.generate_next_round(tournament)
        
        if result['success']:
            # Get the created round
            round_number = result['round_number']
            current_round = TournamentRound.objects.get(
                tournament=tournament, 
                round_number=round_number
            )
            
            # Get games for this round
            games = TournamentGame.objects.filter(
                tournament=tournament, 
                round_number=round_number
            )
            
            games_data = []
            for game in games:
                games_data.append({
                    'id': game.id,
                    'board_number': game.board_number,
                    'white_player': {
                        'id': game.white_player.id,
                        'name': game.white_player.player_name,
                        'rating': game.white_player.rating
                    },
                    'black_player': {
                        'id': game.black_player.id,
                        'name': game.black_player.player_name,
                        'rating': game.black_player.rating
                    },
                    'result': game.result,
                    'status': game.status,
                    'scheduled_time': game.scheduled_time.isoformat() if game.scheduled_time else None
                })
            
            return JsonResponse({
                'success': True,
                'round': {
                    'id': current_round.id,
                    'round_number': current_round.round_number,
                    'status': current_round.status,
                    'games_count': len(games_data)
                },
                'games': games_data,
                'message': result['message']
            })
        else:
            return JsonResponse(result, status=400)
        
    except Exception as e:
        logger.error(f"Error generating pairings: {e}")
        return JsonResponse({'success': False, 'error': 'Failed to generate pairings'}, status=500)


@login_required
def delete_round_pairings(request, tournament_id, round_number):
    """API endpoint to delete pairings for a specific round"""
    
    if not request.user.is_authenticated:
        return JsonResponse({'success': False, 'error': 'Authentication required'}, status=401)
    
    if not request.user.can_manage_tournaments:
        return JsonResponse({'success': False, 'error': 'You do not have permission to delete pairings.'}, status=403)
    
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)
    
    tournament = get_object_or_404(Tournament, id=tournament_id)
    
    try:
        from .pairing_manager import get_pairing_manager
        
        pairing_manager = get_pairing_manager()
        result = pairing_manager.delete_round_pairings(tournament, round_number)
        
        if result['success']:
            return JsonResponse(result)
        else:
            return JsonResponse(result, status=400)
        
    except Exception as e:
        logger.error(f"Error deleting round pairings: {e}")
        return JsonResponse({'success': False, 'error': 'Failed to delete round pairings'}, status=500)


@login_required
def generate_specific_round(request, tournament_id, round_number):
    """API endpoint to generate pairings for a specific round (for re-pairing)"""
    
    if not request.user.is_authenticated:
        return JsonResponse({'success': False, 'error': 'Authentication required'}, status=401)
    
    if not request.user.can_manage_tournaments:
        return JsonResponse({'success': False, 'error': 'You do not have permission to generate rounds.'}, status=403)
    
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)
    
    tournament = get_object_or_404(Tournament, id=tournament_id)
    
    try:
        from .pairing_manager import get_pairing_manager
        
        pairing_manager = get_pairing_manager()
        result = pairing_manager.generate_specific_round(tournament, round_number)
        
        if result['success']:
            # Get the created round
            current_round = TournamentRound.objects.get(
                tournament=tournament, 
                round_number=round_number
            )
            
            # Get games for this round
            games = TournamentGame.objects.filter(
                tournament=tournament, 
                round_number=round_number
            )
            
            games_data = []
            for game in games:
                games_data.append({
                    'id': game.id,
                    'board_number': game.board_number,
                    'white_player': {
                        'id': game.white_player.id,
                        'name': game.white_player.player_name,
                        'rating': game.white_player.rating
                    },
                    'black_player': {
                        'id': game.black_player.id,
                        'name': game.black_player.player_name,
                        'rating': game.black_player.rating
                    },
                    'result': game.result,
                    'status': game.status,
                    'scheduled_time': game.scheduled_time.isoformat() if game.scheduled_time else None
                })
            
            return JsonResponse({
                'success': True,
                'round': {
                    'id': current_round.id,
                    'round_number': current_round.round_number,
                    'status': current_round.status,
                    'games_count': len(games_data)
                },
                'games': games_data,
                'message': result['message']
            })
        else:
            return JsonResponse(result, status=400)
        
    except Exception as e:
        logger.error(f"Error generating specific round: {e}")
        return JsonResponse({'success': False, 'error': 'Failed to generate pairings'}, status=500)


@tournament_manager_required
@require_POST
def update_game_result_api(request, tournament_id, game_id):
    """API endpoint to update game result"""
    
    if not request.user.is_authenticated:
        return JsonResponse({'success': False, 'error': 'Authentication required'}, status=401)
    
    if not request.user.can_manage_tournaments:
        return JsonResponse({'success': False, 'error': 'You do not have permission to update game results.'}, status=403)
    
    try:
        result = request.POST.get('result', '*')
        if result not in ['*', '1-0', '0-1', '½-½']:
            return JsonResponse({'success': False, 'error': 'Invalid result value'}, status=400)
        
        from .pairing_manager import get_pairing_manager
        
        pairing_manager = get_pairing_manager()
        update_result = pairing_manager.update_game_result(game_id, result)
        
        if update_result['success']:
            # Broadcast standings update to all connected clients
            try:
                from ttsa_app.consumers import broadcast_tournament_standings
                broadcast_tournament_standings(tournament_id, 'game_result')
            except Exception as e:
                logger.error(f"Error broadcasting standings: {e}")
            
            return JsonResponse(update_result)
        else:
            return JsonResponse(update_result, status=400)
            
    except Exception as e:
        logger.error(f"Error updating game result: {e}")
        return JsonResponse({'success': False, 'error': 'Failed to update game result'}, status=500)


@tournament_manager_required
@require_POST
def submit_round_results_api(request, tournament_id):
    """API endpoint to submit/finalize all results for a round"""
    
    if not request.user.is_authenticated:
        return JsonResponse({'success': False, 'error': 'Authentication required'}, status=401)
    
    if not request.user.can_manage_tournaments:
        return JsonResponse({'success': False, 'error': 'You do not have permission to submit round results.'}, status=403)
    
    tournament = get_object_or_404(Tournament, id=tournament_id)
    
    try:
        round_number = request.POST.get('round_number')
        if not round_number:
            # Default to the latest active round
            latest_round = TournamentRound.objects.filter(
                tournament=tournament,
                status='active'
            ).order_by('-round_number').first()
            if latest_round:
                round_number = latest_round.round_number
            else:
                return JsonResponse({
                    'success': False,
                    'error': 'No active round to submit'
                }, status=400)
        else:
            round_number = int(round_number)
        
        from .pairing_manager import get_pairing_manager
        pairing_manager = get_pairing_manager()
        result = pairing_manager.submit_round_results(tournament, round_number)

        if result['success']:
            # Update player ratings using Glicko-2 algorithm
            try:
                from ttsa_utils.rating_utils import update_tournament_ratings
                update_tournament_ratings(tournament)
            except Exception as e:
                logger.error(f"Error updating tournament ratings: {e}")

            # Broadcast standings update
            try:
                from ttsa_app.consumers import broadcast_tournament_standings
                broadcast_tournament_standings(tournament_id, 'round_submitted')
            except Exception as e:
                logger.error(f"Error broadcasting round submission: {e}")

        if result['success']:
            return JsonResponse(result)
        else:
            return JsonResponse(result, status=400)
    
    except ValueError:
        return JsonResponse({'success': False, 'error': 'Invalid round number'}, status=400)
    except Exception as e:
        logger.error(f"Error submitting round results: {e}")
        return JsonResponse({'success': False, 'error': 'Failed to submit round results'}, status=500)


@tournament_manager_required
def tournament_games_api(request, tournament_id, round_number=None):
    """API endpoint for tournament games"""
    
    if not request.user.is_authenticated:
        return JsonResponse({'success': False, 'error': 'Authentication required'}, status=401)
    
    tournament = get_object_or_404(Tournament, id=tournament_id)
    
    if request.method == 'GET':
        # Filter by round if specified
        games = TournamentGame.objects.filter(tournament=tournament)
        if round_number:
            games = games.filter(round_number=round_number)
        
        games = games.order_by('round_number', 'board_number')
        
        games_data = []
        for game in games:
            games_data.append({
                'id': game.id,
                'round_number': game.round_number,
                'board_number': game.board_number,
                'white_player': {
                    'id': game.white_player.id,
                    'name': game.white_player.player_name,
                    'rating': game.white_player.rating
                },
                'black_player': {
                    'id': game.black_player.id,
                    'name': game.black_player.player_name,
                    'rating': game.black_player.rating
                },
                'result': game.result,
                'status': game.status,
                'scheduled_time': game.scheduled_time.isoformat(),
                'started_at': game.started_at.isoformat() if game.started_at else None,
                'completed_at': game.completed_at.isoformat() if game.completed_at else None,
                'pgn': game.pgn,
                'moves_count': game.moves_count
            })
        
        return JsonResponse({
            'success': True,
            'games': games_data
        })
    
    elif request.method == 'POST':
        # Update game result - requires tournament management permissions
        if not request.user.can_manage_tournaments:
            return JsonResponse({'success': False, 'error': 'You do not have permission to update game results.'}, status=403)
        
        game_id = request.POST.get('game_id')
        result = request.POST.get('result')
        
        if not game_id or not result:
            return JsonResponse({'success': False, 'error': 'Missing game_id or result'}, status=400)
        
        game = get_object_or_404(TournamentGame, id=game_id, tournament=tournament)
        
        if result not in ['1-0', '0-1', '½-½', '*']:
            return JsonResponse({'success': False, 'error': 'Invalid result'}, status=400)
        
        try:
            with transaction.atomic():
                # Update game result
                game.result = result
                if result != '*':
                    game.status = 'completed'
                    game.completed_at = timezone.now()
                game.save()
                
                # Create detailed result record
                TournamentResult.objects.update_or_create(
                    game=game,
                    defaults={
                        'result': result,
                        'entered_by': request.user,
                        'points_awarded': True
                    }
                )
                
                # Update player statistics
                if result != '*':
                    _update_player_stats(game, result)
                
                # Check if round is complete
                round_obj = game.round_number
                total_games = TournamentGame.objects.filter(tournament=tournament, round_number=round_obj).count()
                completed_games = TournamentGame.objects.filter(tournament=tournament, round_number=round_obj, status='completed').count()
                
                if completed_games == total_games:
                    # Mark round as complete
                    tournament_round = TournamentRound.objects.get(tournament=tournament, round_number=round_obj)
                    tournament_round.status = 'completed'
                    tournament_round.end_time = timezone.now()
                    tournament_round.save()
                    
                    # Update standings using the new pairing converter
                    from .pairing_converter import PairingDataConverter
                    PairingDataConverter.recalculate_standings(tournament, round_obj)
                
                return JsonResponse({
                    'success': True,
                    'message': 'Game result updated successfully'
                })
                
        except Exception as e:
            logger.error(f"Error updating game result: {e}")
            return JsonResponse({'success': False, 'error': 'Failed to update result'}, status=500)
    
    return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)


@tournament_manager_required
def tournament_standings_api(request, tournament_id, round_number=None):
    """API endpoint for tournament standings"""
    
    if not request.user.is_authenticated:
        return JsonResponse({'success': False, 'error': 'Authentication required'}, status=401)
    
    tournament = get_object_or_404(Tournament, id=tournament_id)
    
    if request.method == 'GET':
        # Recalculate and return current standings dynamically
        from .pairing_converter import PairingDataConverter

        # If a specific round is requested, prefer that round if it is completed.
        # Otherwise fall back to the latest completed round so "Current Standings"
        # always shows meaningful data.
        if round_number:
            target_round = round_number
            requested_round = TournamentRound.objects.filter(
                tournament=tournament, round_number=round_number
            ).first()
            if not requested_round or requested_round.status != 'completed':
                latest_round = TournamentRound.objects.filter(
                    tournament=tournament, status='completed'
                ).order_by('-round_number').first()
                if latest_round:
                    target_round = latest_round.round_number
        else:
            latest_round = TournamentRound.objects.filter(
                tournament=tournament, status='completed'
            ).order_by('-round_number').first()
            target_round = latest_round.round_number if latest_round else None

        standings_list = PairingDataConverter.recalculate_standings(tournament, target_round)

        # Determine the round number being returned
        display_round = target_round or 0

        standings_data = []
        for rank, standing in enumerate(standings_list, 1):
            player = standing['player']
            standings_data.append({
                'rank': rank,
                'player': {
                    'id': player.id,
                    'name': player.player_name,
                    'rating': player.rating
                },
                'points': float(standing['points']),
                'games_played': standing['games_played'],
                'wins': standing['wins'],
                'draws': standing['draws'],
                'losses': standing['losses'],
                'white_games': standing['white_games'],
                'black_games': standing['black_games'],
                'buchholz': float(standing['buchholz']),
                'sonneborn_berger': float(standing['sonneborn_berger']),
                'cumulative_score': float(standing['cumulative_score'])
            })
        
        return JsonResponse({
            'success': True,
            'standings': standings_data,
            'round_number': display_round
        })
    
    return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)


def _update_player_stats(game: TournamentGame, result: str):
    """Update player statistics after game result"""
    from decimal import Decimal
    
    # Update white player stats
    white_player = game.white_player
    if result == '1-0':
        white_player.points += Decimal('1')
        white_player.wins += 1
    elif result == '½-½':
        white_player.points += Decimal('0.5')
        white_player.draws += 1
    elif result == '0-1':
        white_player.losses += 1
    
    white_player.save()
    
    # Update black player stats
    black_player = game.black_player
    if result == '0-1':
        black_player.points += Decimal('1')
        black_player.wins += 1
    elif result == '½-½':
        black_player.points += Decimal('0.5')
        black_player.draws += 1
    elif result == '1-0':
        black_player.losses += 1
    
    black_player.save()


@login_required
def print_pairings(request, tournament_id, round_number):
    """API endpoint to generate a printable pairings PDF"""
    
    if not request.user.can_manage_tournaments:
        return JsonResponse({'success': False, 'error': 'You do not have permission to print pairings.'}, status=403)
    
    tournament = get_object_or_404(Tournament, id=tournament_id)
    
    # Get games for this round
    games = TournamentGame.objects.filter(
        tournament=tournament,
        round_number=round_number
    ).select_related('white_player', 'black_player').order_by('board_number')
    
    # Get bye players for this round, if any
    try:
        round_obj = TournamentRound.objects.get(tournament=tournament, round_number=round_number)
        bye_players = list(round_obj.bye_players.all())
    except TournamentRound.DoesNotExist:
        bye_players = []
    
    from .pdf_utils import generate_pairings_pdf
    pdf_buffer = generate_pairings_pdf(tournament, round_number, games, bye_players=bye_players)
    
    filename = f"{tournament.name.replace(' ', '_')}_Round_{round_number}_Pairings.pdf"
    response = FileResponse(
        pdf_buffer,
        content_type='application/pdf',
        filename=filename,
        as_attachment=False
    )
    response['Content-Disposition'] = f'inline; filename="{filename}"'
    return response


@login_required
def print_standings(request, tournament_id, round_number=None):
    """API endpoint to generate a printable standings PDF"""
    
    if not request.user.can_manage_tournaments:
        return JsonResponse({'success': False, 'error': 'You do not have permission to print standings.'}, status=403)
    
    tournament = get_object_or_404(Tournament, id=tournament_id)
    
    # Get standings
    if round_number:
        standings = TournamentStanding.objects.filter(tournament=tournament, round_number=round_number)
    else:
        latest_round = TournamentStanding.objects.filter(tournament=tournament).order_by('-round_number').first()
        if latest_round:
            standings = TournamentStanding.objects.filter(tournament=tournament, round_number=latest_round.round_number)
        else:
            standings = TournamentStanding.objects.none()
    
    standings = standings.select_related('player').order_by('rank')
    
    from .pdf_utils import generate_standings_pdf
    pdf_buffer = generate_standings_pdf(tournament, round_number, standings)
    
    filename = f"{tournament.name.replace(' ', '_')}_Standings_Round_{round_number or 'Latest'}.pdf"
    response = FileResponse(
        pdf_buffer,
        content_type='application/pdf',
        filename=filename,
        as_attachment=False
    )
    response['Content-Disposition'] = f'inline; filename="{filename}"'
    return response


@login_required
def print_certificates(request, tournament_id):
    """API endpoint to generate participant certificates"""
    
    if not request.user.can_manage_tournaments:
        return JsonResponse({'success': False, 'error': 'You do not have permission to print certificates.'}, status=403)
    
    tournament = get_object_or_404(Tournament, id=tournament_id)
    
    # Get all participants for this tournament
    players = tournament.players.filter(status='registered').select_related('team')
    
    if not players.exists():
        return JsonResponse({'success': False, 'error': 'No participants found for this tournament.'}, status=400)
    
    # Check if individual or bulk printing
    player_id = request.GET.get('player_id')
    bulk = request.GET.get('bulk', 'false').lower() == 'true'
    
    from .pdf_utils import _generate_single_certificate, generate_bulk_certificates_pdf
    
    if player_id:
        # Generate single certificate
        try:
            player = players.get(id=player_id)
            
            # Determine position (top 3) - use rank if available, otherwise calculate
            if player.rank and player.rank <= 3:
                position = player.rank
            else:
                sorted_players = list(players.order_by('-points', '-buchholz', '-sonneborn_berger', 'player_name'))
                position = None
                for idx, p in enumerate(sorted_players[:3], 1):
                    if p.id == player.id:
                        position = idx
                        break
            
            pdf_buffer = _generate_single_certificate(tournament, player, position)
            filename = f"Certificate_{player.player_name.replace(' ', '_')}_{tournament.name.replace(' ', '_')}.pdf"
            
            response = FileResponse(
                pdf_buffer,
                content_type='application/pdf',
                filename=filename,
                as_attachment=False
            )
            response['Content-Disposition'] = f'inline; filename="{filename}"'
            return response
            
        except TournamentPlayer.DoesNotExist:
            return JsonResponse({'success': False, 'error': 'Player not found.'}, status=404)
    elif bulk:
        # Generate bulk PDF with all certificates
        pdf_buffer = generate_bulk_certificates_pdf(tournament, players)
        filename = f"All_Certificates_{tournament.name.replace(' ', '_')}.pdf"
        
        response = FileResponse(
            pdf_buffer,
            content_type='application/pdf',
            filename=filename,
            as_attachment=False
        )
        response['Content-Disposition'] = f'inline; filename="{filename}"'
        return response
    else:
        # Return list of participants for bulk selection
        sorted_players = list(players.order_by('-points', '-buchholz', '-sonneborn_berger', 'player_name'))
        
        # Determine positions for top 3
        player_positions = {}
        for idx, player in enumerate(sorted_players[:3], 1):
            player_positions[player.id] = idx
        
        participants_data = []
        for player in sorted_players:
            participants_data.append({
                'id': player.id,
                'player_name': player.player_name,
                'position': player_positions.get(player.id, None),
                'points': float(player.points),
                'rank': player.rank
            })
        
        return JsonResponse({
            'success': True,
            'tournament_name': tournament.name,
            'participants': participants_data
        })


@login_required
def print_player_statistics(request, tournament_id):
    """API endpoint to generate player statistics reports."""
    
    if not request.user.can_manage_tournaments:
        return JsonResponse({'success': False, 'error': 'You do not have permission to print statistics.'}, status=403)
    
    tournament = get_object_or_404(Tournament, id=tournament_id)
    
    # Get all participants for this tournament
    players = tournament.players.filter(status='registered').select_related('team')
    
    if not players.exists():
        return JsonResponse({'success': False, 'error': 'No participants found for this tournament.'}, status=400)
    
    # Check if individual or bulk printing
    player_id = request.GET.get('player_id')
    bulk = request.GET.get('bulk', 'false').lower() == 'true'
    
    from .pdf_utils import generate_player_statistics_pdf, generate_bulk_player_statistics_pdf
    from django.utils import timezone
    from datetime import timedelta
    
    if player_id:
        # Generate single player statistics
        try:
            player = players.get(id=player_id)
            
            # Get current tournament data for this player
            current_round = tournament.tournament_rounds.filter(status='completed').count() if tournament.tournament_rounds.exists() else 0
            current_position = player.rank if player.rank else 'N/A'
            total_players = tournament.players.filter(status='registered').count()
            
            # Get current tournament standings (top 10)
            tournament_standings = tournament.players.filter(status='registered').order_by('-points', '-buchholz', '-sonneborn_berger', 'player_name')[:10]
            current_standings_data = []
            for idx, standing_player in enumerate(tournament_standings):
                current_standings_data.append({
                    'rank': idx + 1,
                    'player_name': standing_player.player_name,
                    'rating': standing_player.rating,
                    'points': float(standing_player.points),
                    'played': standing_player.games_played,
                    'wins': standing_player.wins,
                    'draws': standing_player.draws,
                    'losses': standing_player.losses,
                })
            
            # Get opponent data for current tournament
            from .models import TournamentGame
            opponent_games = TournamentGame.objects.filter(
                tournament=tournament
            ).filter(
                models.Q(white_player=player) | models.Q(black_player=player)
            ).select_related('white_player', 'black_player').order_by('round_number', 'board_number')
            
            current_opponents = []
            for game in opponent_games:
                opponent = game.black_player if game.white_player == player else game.white_player
                result = game.result
                # Convert result to score (1 for win, 0.5 for draw, 0 for loss)
                if game.white_player == player:
                    if result == '1-0':
                        score = 1
                    elif result == '½-½':
                        score = 0.5
                    elif result == '0-1':
                        score = 0
                    else:
                        score = 'N/A'
                else:
                    if result == '0-1':
                        score = 1
                    elif result == '½-½':
                        score = 0.5
                    elif result == '1-0':
                        score = 0
                    else:
                        score = 'N/A'
                
                current_opponents.append({
                    'board_number': game.board_number,
                    'round_number': game.round_number,
                    'opponent_name': opponent.player_name,
                    'opponent_rating': opponent.rating,
                    'score': score,
                    'result': result,
                })
            
            # Get player's tournament history (last 5)
            twelve_months_ago = timezone.now() - timedelta(days=365)
            player_tournaments = TournamentPlayer.objects.filter(
                player_name=player.player_name,
                tournament__start_date__gte=twelve_months_ago,
                tournament__status='completed'
            ).select_related('tournament').order_by('-tournament__start_date')[:5]
            
            last_5_tournaments = []
            for tp in player_tournaments:
                last_5_tournaments.append({
                    'name': tp.tournament.name,
                    'position': tp.rank,
                    'points': float(tp.points),
                })
            
            # Calculate overall stats from all tournaments
            all_tournaments = TournamentPlayer.objects.filter(
                player_name=player.player_name,
                tournament__start_date__gte=twelve_months_ago
            ).select_related('tournament')
            
            total_wins = sum(tp.wins for tp in all_tournaments)
            total_draws = sum(tp.draws for tp in all_tournaments)
            total_losses = sum(tp.losses for tp in all_tournaments)
            
            # Rating history (last 12 months)
            rating_history = []
            for tp in all_tournaments.order_by('tournament__start_date'):
                rating_history.append({
                    'date': tp.tournament.start_date.strftime('%b %Y') if tp.tournament.start_date else 'N/A',
                    'rating': tp.rating,
                })
            
            # Calculate rating change
            current_rating = player.rating
            rating_change = 0
            if len(rating_history) > 1:
                rating_change = current_rating - rating_history[0]['rating']
            
            # All tournaments with details
            all_tournaments_data = []
            for tp in all_tournaments.order_by('-tournament__start_date'):
                position = tp.rank
                all_tournaments_data.append({
                    'date': tp.tournament.start_date.strftime('%d %b %Y') if tp.tournament.start_date else 'N/A',
                    'name': tp.tournament.name,
                    'location': tp.tournament.venue,
                    'type': tp.tournament.format,
                    'position': position,
                    'rating_after': tp.rating,
                })
            
            # Skip last_5_games for individual as well (not used in PDF)
            last_5_games = []
            average_opponent_rating = 'N/A'
            
            player_data = {
                'player_name': player.player_name,
                'player_id': f"TTSA-{player.id:05d}",
                'date_of_birth': 'N/A',  # Can be enhanced with player profile model
                'category': player.category,
                'club_school': 'TTSA',  # Can be enhanced with player profile model
                'location': 'Voi, Taita Taveta',  # Can be enhanced with player profile model
                'phone': player.phone if player.phone else 'N/A',
                'current_rating': current_rating,
                'rating_change': rating_change,
                'total_tournaments': all_tournaments.count(),
                'wins': total_wins,
                'draws': total_draws,
                'losses': total_losses,
                'last_5_tournaments': last_5_tournaments,
                'all_tournaments': all_tournaments_data,
                'rating_history': rating_history,
                'last_5_games': last_5_games,
                'average_opponent_rating': average_opponent_rating,
                'tournament_name': tournament.name,  # Add tournament name
                'current_round': current_round,
                'current_position': current_position,
                'total_players': total_players,
                'current_standings': current_standings_data,
                'current_opponents': current_opponents,
                'achievements': [],  # Can be enhanced with achievement model
                'strengths': [],  # Can be enhanced with coach assessments
                'areas_for_improvement': [],  # Can be enhanced with coach assessments
                'next_goal': '',  # Can be enhanced with development plans
                'training_attendance': {},  # Can be enhanced with attendance tracking
            }
            
            try:
                pdf_buffer = generate_player_statistics_pdf(player_data)
                filename = f"Statistics_{player.player_name.replace(' ', '_')}.pdf"
                
                response = FileResponse(
                    pdf_buffer,
                    content_type='application/pdf',
                    filename=filename,
                    as_attachment=False
                )
                response['Content-Disposition'] = f'inline; filename="{filename}"'
                return response
            except Exception as e:
                import traceback
                return JsonResponse({'success': False, 'error': f'Error generating PDF: {str(e)}', 'traceback': traceback.format_exc()}, status=500)
            
        except TournamentPlayer.DoesNotExist:
            return JsonResponse({'success': False, 'error': 'Player not found.'}, status=404)
    elif bulk:
        # Generate bulk PDF with all player statistics
        players_data = []
        
        # Get current tournament data once for all players
        current_round = tournament.tournament_rounds.filter(status='completed').count() if tournament.tournament_rounds.exists() else 0
        total_players = tournament.players.filter(status='registered').count()
        
        # Get current tournament standings (top 10)
        tournament_standings = tournament.players.filter(status='registered').order_by('-points', '-buchholz', '-sonneborn_berger', 'player_name')[:10]
        current_standings_data = []
        for idx, standing_player in enumerate(tournament_standings):
            current_standings_data.append({
                'rank': idx + 1,
                'player_name': standing_player.player_name,
                'rating': standing_player.rating,
                'points': float(standing_player.points),
                'played': standing_player.games_played,
                'wins': standing_player.wins,
                'draws': standing_player.draws,
                'losses': standing_player.losses,
            })
        
        # Fetch all opponent games for current tournament in a single query
        from .models import TournamentGame
        all_opponent_games = TournamentGame.objects.filter(
            tournament=tournament
        ).select_related('white_player', 'black_player').order_by('round_number', 'board_number')
        
        # Organize games by player
        player_games_dict = {}
        for game in all_opponent_games:
            # For white player
            if game.white_player_id not in player_games_dict:
                player_games_dict[game.white_player_id] = []
            player_games_dict[game.white_player_id].append(game)
            
            # For black player
            if game.black_player_id not in player_games_dict:
                player_games_dict[game.black_player_id] = []
            player_games_dict[game.black_player_id].append(game)
        
        # Pre-fetch all tournament players for history (optimize with bulk query)
        twelve_months_ago = timezone.now() - timedelta(days=365)
        all_player_names = [p.player_name for p in players]
        all_tournament_players = TournamentPlayer.objects.filter(
            player_name__in=all_player_names,
            tournament__start_date__gte=twelve_months_ago
        ).select_related('tournament')
        
        # Organize by player name
        players_history_dict = {}
        for tp in all_tournament_players:
            if tp.player_name not in players_history_dict:
                players_history_dict[tp.player_name] = []
            players_history_dict[tp.player_name].append(tp)
        
        for player in players:
            # Get opponent data from pre-fetched dictionary
            current_opponents = []
            if player.id in player_games_dict:
                for game in player_games_dict[player.id]:
                    opponent = game.black_player if game.white_player == player else game.white_player
                    result = game.result
                    # Convert result to score (1 for win, 0.5 for draw, 0 for loss)
                    if game.white_player == player:
                        if result == '1-0':
                            score = 1
                        elif result == '½-½':
                            score = 0.5
                        elif result == '0-1':
                            score = 0
                        else:
                            score = 'N/A'
                    else:
                        if result == '0-1':
                            score = 1
                        elif result == '½-½':
                            score = 0.5
                        elif result == '1-0':
                            score = 0
                        else:
                            score = 'N/A'
                    
                    current_opponents.append({
                        'board_number': game.board_number,
                        'round_number': game.round_number,
                        'opponent_name': opponent.player_name,
                        'opponent_rating': opponent.rating,
                        'score': score,
                        'result': result,
                    })
            
            # Get player's tournament history from pre-fetched dictionary
            player_tournaments = players_history_dict.get(player.player_name, [])
            player_tournaments = [tp for tp in player_tournaments if tp.tournament.status == 'completed']
            player_tournaments = sorted(player_tournaments, key=lambda x: x.tournament.start_date or timezone.now(), reverse=True)[:5]
            
            last_5_tournaments = []
            for tp in player_tournaments:
                last_5_tournaments.append({
                    'name': tp.tournament.name,
                    'position': tp.rank,
                    'points': float(tp.points),
                })
            
            # Calculate overall stats from all tournaments
            all_tournaments = players_history_dict.get(player.player_name, [])
            
            total_wins = sum(tp.wins for tp in all_tournaments)
            total_draws = sum(tp.draws for tp in all_tournaments)
            total_losses = sum(tp.losses for tp in all_tournaments)
            
            # Rating history (last 12 months)
            rating_history = []
            for tp in sorted(all_tournaments, key=lambda x: x.tournament.start_date or timezone.now()):
                rating_history.append({
                    'date': tp.tournament.start_date.strftime('%b %Y') if tp.tournament.start_date else 'N/A',
                    'rating': tp.rating,
                })
            
            # Calculate rating change
            current_rating = player.rating
            rating_change = 0
            if len(rating_history) > 1:
                rating_change = current_rating - rating_history[0]['rating']
            
            # All tournaments with details
            all_tournaments_data = []
            for tp in sorted(all_tournaments, key=lambda x: x.tournament.start_date or timezone.now(), reverse=True):
                position = tp.rank
                all_tournaments_data.append({
                    'date': tp.tournament.start_date.strftime('%d %b %Y') if tp.tournament.start_date else 'N/A',
                    'name': tp.tournament.name,
                    'location': tp.tournament.venue,
                    'type': tp.tournament.format,
                    'position': position,
                    'rating_after': tp.rating,
                })
            
            # Last 5 games (skip for bulk to speed up - not used in PDF)
            last_5_games = []
            average_opponent_rating = 'N/A'
            
            current_position = player.rank if player.rank else 'N/A'
            
            player_data = {
                'player_name': player.player_name,
                'player_id': f"TTSA-{player.id:05d}",
                'date_of_birth': 'N/A',
                'category': player.category,
                'club_school': 'TTSA',
                'location': 'Voi, Taita Taveta',
                'phone': player.phone if player.phone else 'N/A',
                'current_rating': current_rating,
                'rating_change': rating_change,
                'total_tournaments': len(all_tournaments),
                'wins': total_wins,
                'draws': total_draws,
                'losses': total_losses,
                'last_5_tournaments': last_5_tournaments,
                'all_tournaments': all_tournaments_data,
                'rating_history': rating_history,
                'last_5_games': last_5_games,
                'average_opponent_rating': average_opponent_rating,
                'tournament_name': tournament.name,
                'current_round': current_round,
                'current_position': current_position,
                'total_players': total_players,
                'current_standings': current_standings_data,
                'current_opponents': current_opponents,
                'achievements': [],
                'strengths': [],
                'areas_for_improvement': [],
                'next_goal': '',
                'training_attendance': {},
            }
            players_data.append(player_data)
        
        try:
            pdf_buffer = generate_bulk_player_statistics_pdf(players_data)
            filename = f"All_Statistics_{tournament.name.replace(' ', '_')}.pdf"
            
            response = FileResponse(
                pdf_buffer,
                content_type='application/pdf',
                filename=filename,
                as_attachment=False
            )
            response['Content-Disposition'] = f'inline; filename="{filename}"'
            return response
        except Exception as e:
            import traceback
            return JsonResponse({'success': False, 'error': f'Error generating bulk PDF: {str(e)}', 'traceback': traceback.format_exc()}, status=500)
    else:
        # Return list of participants for bulk selection
        sorted_players = list(players.order_by('-points', '-buchholz', '-sonneborn_berger', 'player_name'))
        
        participants_data = []
        for player in sorted_players:
            participants_data.append({
                'id': player.id,
                'player_name': player.player_name,
                'rating': player.rating,
                'points': float(player.points),
                'rank': player.rank
            })
        
        return JsonResponse({
            'success': True,
            'tournament_name': tournament.name,
            'participants': participants_data
        })


# Player Plus Application Review Views

@login_required
def player_plus_applications(request):
    """List Player Plus applications for admin review."""
    if not request.user.is_ttsa_admin:
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({'success': False, 'error': 'TTSA Admin access required'}, status=403)
        messages.error(request, 'You do not have permission to access this page.')
        return redirect('admin_dashboard')
    
    status_filter = request.GET.get('status', 'pending')
    applications = PlayerPlusApplication.objects.select_related('user', 'reviewed_by').order_by('-submitted_at')
    if status_filter in ['pending', 'approved', 'rejected']:
        applications = applications.filter(status=status_filter)
    
    # Return JSON for AJAX requests
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        applications_data = [
            {
                'id': app.id,
                'username': app.user.username,
                'full_name': app.full_name,
                'phone_number': app.phone_number,
                'email': app.user.email,
                'additional_info': app.additional_info,
                'submitted_at': app.submitted_at.isoformat(),
                'status': app.status,
                'reviewed_at': app.reviewed_at.isoformat() if app.reviewed_at else None,
                'reviewed_by': {'username': app.reviewed_by.username} if app.reviewed_by else None,
            }
            for app in applications
        ]
        return JsonResponse({'success': True, 'applications': applications_data})
    
    context = {
        'applications': applications,
        'status_filter': status_filter,
    }
    return render(request, 'ttsaadmin/player_plus_applications.html', context)


@login_required
@require_POST
def approve_player_plus_application(request, application_id):
    """Approve a Player Plus application and upgrade the user."""
    if not request.user.is_ttsa_admin:
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({'success': False, 'error': 'TTSA Admin access required'}, status=403)
        messages.error(request, 'You do not have permission to approve applications.')
        return redirect('admin_dashboard')
    
    application = get_object_or_404(PlayerPlusApplication, id=application_id, status='pending')
    application.approve(request.user)
    
    # Return JSON for AJAX requests
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return JsonResponse({
            'success': True,
            'message': f'Approved {application.user.username} as Player Plus.'
        })
    
    messages.success(request, f'Approved {application.user.username} as Player Plus.')
    return redirect('admin_dashboard')


@login_required
@require_POST
def reject_player_plus_application(request, application_id):
    """Reject a Player Plus application."""
    if not request.user.is_ttsa_admin:
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({'success': False, 'error': 'TTSA Admin access required'}, status=403)
        messages.error(request, 'You do not have permission to reject applications.')
        return redirect('admin_dashboard')
    
    application = get_object_or_404(PlayerPlusApplication, id=application_id, status='pending')
    notes = request.POST.get('admin_notes', '')
    application.reject(request.user, notes)
    
    # Return JSON for AJAX requests
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return JsonResponse({
            'success': True,
            'message': f'Rejected {application.user.username}\'s application.'
        })
    
    messages.success(request, f'Rejected {application.user.username}\'s application.')
    return redirect('admin_dashboard')


# Settings / Profile management

@login_required
@require_POST
def admin_update_profile(request):
    """Update the logged-in admin's profile information."""
    if not request.user.is_ttsa_admin:
        return JsonResponse({'success': False, 'error': 'Admin access required.'}, status=403)

    user = request.user
    first_name = request.POST.get('first_name', '').strip()
    last_name = request.POST.get('last_name', '').strip()
    email = request.POST.get('email', '').strip()
    phone = request.POST.get('phone', '').strip()

    if email and '@' not in email:
        return JsonResponse({'success': False, 'error': 'Please enter a valid email address.'}, status=400)

    user.first_name = first_name
    user.last_name = last_name
    user.email = email
    user.save(update_fields=['first_name', 'last_name', 'email'])

    organizer, _ = OrganizerProfile.objects.get_or_create(
        user=user, defaults={'contact_email': email}
    )
    organizer.contact_email = email
    organizer.contact_phone = phone
    organizer.save(update_fields=['contact_email', 'contact_phone'])

    return JsonResponse({
        'success': True,
        'message': 'Profile updated successfully.',
        'first_name': user.first_name,
        'last_name': user.last_name,
        'email': user.email,
        'phone': organizer.contact_phone,
    })


@login_required
@require_POST
def admin_change_password(request):
    """Change the logged-in admin's password."""
    if not request.user.is_ttsa_admin:
        return JsonResponse({'success': False, 'error': 'Admin access required.'}, status=403)

    current_password = request.POST.get('current_password', '')
    new_password = request.POST.get('new_password', '')
    confirm_password = request.POST.get('confirm_password', '')

    if not request.user.check_password(current_password):
        return JsonResponse({'success': False, 'error': 'Current password is incorrect.'}, status=400)

    if new_password != confirm_password:
        return JsonResponse({'success': False, 'error': 'New passwords do not match.'}, status=400)

    try:
        validate_password(new_password, request.user)
    except ValidationError as e:
        return JsonResponse({'success': False, 'error': ' '.join(e.messages)}, status=400)

    request.user.set_password(new_password)
    request.user.save()
    update_session_auth_hash(request, request.user)

    return JsonResponse({'success': True, 'message': 'Password changed successfully.'})


@login_required
@require_POST
def admin_upload_profile_photo(request):
    """Upload or replace the admin's profile photo."""
    if not request.user.is_ttsa_admin:
        return JsonResponse({'success': False, 'error': 'Admin access required.'}, status=403)

    photo = request.FILES.get('profile_photo')
    if not photo:
        return JsonResponse({'success': False, 'error': 'No photo provided.'}, status=400)

    allowed_extensions = {'.jpg', '.jpeg', '.png', '.webp', '.gif'}
    ext = os.path.splitext(photo.name)[1].lower()
    if ext not in allowed_extensions:
        return JsonResponse({'success': False, 'error': 'Unsupported file type. Please upload JPG, PNG, WEBP, or GIF.'}, status=400)

    MAX_PROFILE_PHOTO_SIZE = 1024 * 1024  # 1 MB
    if photo.size > MAX_PROFILE_PHOTO_SIZE:
        return JsonResponse({'success': False, 'error': 'Profile photo must be less than 1 MB.'}, status=400)

    profile, _ = PlayerProfile.objects.get_or_create(user=request.user)

    # Delete the previous avatar if it exists and is not the default.
    if profile.avatar and profile.avatar.name != 'avatars/default.png':
        try:
            profile.avatar.delete(save=False)
        except Exception:
            logger.exception('Failed to delete old avatar')

    profile.avatar = photo
    profile.save()

    return JsonResponse({
        'success': True,
        'message': 'Profile photo updated successfully.',
        'avatar_url': profile.avatar.url,
    })


@login_required
@require_POST
def admin_update_branding(request):
    """Update academy-wide branding (name, logo, favicon)."""
    if not request.user.is_ttsa_admin:
        return JsonResponse({'success': False, 'error': 'Admin access required.'}, status=403)

    academy_name = request.POST.get('academy_name', '').strip()
    logo = request.FILES.get('logo')
    favicon = request.FILES.get('favicon')

    if not academy_name:
        return JsonResponse({'success': False, 'error': 'Academy name is required.'}, status=400)

    settings_obj = AcademySettings.get_settings()
    settings_obj.academy_name = academy_name

    if logo:
        ext = os.path.splitext(logo.name)[1].lower()
        if ext not in {'.png', '.jpg', '.jpeg', '.svg', '.webp'}:
            return JsonResponse({'success': False, 'error': 'Logo must be PNG, JPG, SVG, or WEBP.'}, status=400)
        if settings_obj.logo:
            try:
                settings_obj.logo.delete(save=False)
            except Exception:
                logger.exception('Failed to delete old logo')
        settings_obj.logo = logo

    if favicon:
        ext = os.path.splitext(favicon.name)[1].lower()
        if ext not in {'.png', '.jpg', '.jpeg', '.svg', '.ico', '.webp'}:
            return JsonResponse({'success': False, 'error': 'Favicon must be PNG, JPG, SVG, ICO, or WEBP.'}, status=400)
        if settings_obj.favicon:
            try:
                settings_obj.favicon.delete(save=False)
            except Exception:
                logger.exception('Failed to delete old favicon')
        settings_obj.favicon = favicon

    settings_obj.save()

    response_data = {
        'success': True,
        'message': 'Branding updated successfully.',
        'academy_name': settings_obj.academy_name,
    }
    if settings_obj.logo:
        response_data['logo_url'] = settings_obj.logo.url
    if settings_obj.favicon:
        response_data['favicon_url'] = settings_obj.favicon.url

    return JsonResponse(response_data)


# ==================== SMS MESSAGING VIEWS ====================

@ttsa_admin_required
@require_POST
def send_sms_message(request):
    """Send SMS message to selected players"""
    try:
        import json
        from .eleza_sms_service import get_eleza_sms_service, ElezaSMSError
        from .models import SMSMessage

        # Get SMS service
        sms_service = get_eleza_sms_service()
        if not sms_service:
            return JsonResponse({
                'success': False,
                'error': 'SMS service is not configured. Please set ELEZA_SMS_API_KEY in your environment.'
            }, status=500)

        data = json.loads(request.body)
        message_type = data.get('message_type', 'broadcast')
        message_content = data.get('message', '').strip()
        recipients_data = data.get('recipients', [])
        tournament_id = data.get('tournament_id')

        if not message_content:
            return JsonResponse({'success': False, 'error': 'Message content is required'}, status=400)

        if not recipients_data:
            return JsonResponse({'success': False, 'error': 'At least one recipient is required'}, status=400)

        # Extract phone numbers from recipient data
        phone_numbers = []
        recipient_details = []

        for recipient in recipients_data:
            phone = recipient.get('phone_number') or recipient.get('phone')
            if phone:
                try:
                    validated_phone = sms_service.validate_phone_number(phone)
                    phone_numbers.append(validated_phone)
                    recipient_details.append({
                        **{k: v for k, v in recipient.items() if k != 'phone'},
                        'phone_number': validated_phone,
                        'name': recipient.get('name') or recipient.get('first_name') or recipient.get('username', ''),
                    })
                except ElezaSMSError as e:
                    logger.warning(f"Invalid phone number {phone}: {str(e)}")

        if not phone_numbers:
            return JsonResponse({'success': False, 'error': 'No valid phone numbers provided'}, status=400)

        # Optional tournament context for {tournament}/{date}/{venue} placeholders
        tournament_ctx = {}
        if tournament_id:
            try:
                t_obj = Tournament.objects.filter(id=tournament_id).first()
                if t_obj:
                    tournament_ctx = _sms_tournament_context(t_obj)
            except Exception:
                pass

        # Create SMS message record
        sms_message = SMSMessage.objects.create(
            message_type=message_type,
            content=message_content,
            recipient_count=len(phone_numbers),
            recipients=phone_numbers,
            status='pending',
            sent_by=request.user
        )

        # Send SMS via Eleza API
        try:
            if message_type == 'personalized':
                # Personalized: resolve {name}/{phone}/{tournament}/{date}/{venue}/{points}
                # per recipient. Tournament fields prefer values stored on the
                # recipient (set when loaded from a tournament), then fall back
                # to the selected tournament.
                messages = []
                for phone, detail in zip(phone_numbers, recipient_details):
                    personalized_message = _render_sms_placeholders(
                        message_content, detail, tournament_ctx)
                    messages.append({
                        'phone_number': phone,
                        'message': personalized_message
                    })
                api_response = sms_service.send_personalized_sms(messages)
            else:
                # Broadcast: only tournament-level placeholders can be resolved
                broadcast_message = _render_sms_placeholders(
                    message_content, {}, tournament_ctx, include_recipient=False)
                api_response = sms_service.send_broadcast_sms(phone_numbers, broadcast_message)

            # Update SMS message record with API response
            # API returns a list of message results
            if isinstance(api_response, list) and len(api_response) > 0:
                # Extract message IDs from the response list
                message_ids = [msg.get('message_id', '') for msg in api_response]
                sms_message.api_message_id = ','.join(message_ids)
            else:
                sms_message.api_message_id = str(api_response) if api_response else ''
            sms_message.api_response = api_response
            sms_message.status = 'sent'
            sms_message.sent_at = timezone.now()
            sms_message.save()

            return JsonResponse({
                'success': True,
                'message': f'SMS sent successfully to {len(phone_numbers)} recipient(s)',
                'message_id': sms_message.id,
                'api_message_id': sms_message.api_message_id,
                'recipient_count': len(phone_numbers)
            })

        except ElezaSMSError as e:
            sms_message.status = 'failed'
            sms_message.error_message = str(e)
            sms_message.save()
            
            return JsonResponse({
                'success': False,
                'error': f'Failed to send SMS: {str(e)}'
            }, status=500)
            
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'error': 'Invalid JSON data'}, status=400)
    except Exception as e:
        logger.exception('Error sending SMS message')
        return JsonResponse({'success': False, 'error': f'Error sending SMS: {str(e)}'}, status=500)


@login_required
@require_GET
def sms_message_history(request):
    """Get SMS message history"""
    if not request.user.is_ttsa_admin:
        return JsonResponse({'success': False, 'error': 'TTSA Admin access required'}, status=403)
    
    try:
        limit = int(request.GET.get('limit', 20))
        offset = int(request.GET.get('offset', 0))
        
        messages = SMSMessage.objects.select_related('sent_by').order_by('-created_at')[offset:offset+limit]
        
        messages_data = []
        for msg in messages:
            messages_data.append({
                'id': msg.id,
                'message_type': msg.message_type,
                'content': msg.content[:100] + '...' if len(msg.content) > 100 else msg.content,
                'recipient_count': msg.recipient_count,
                'status': msg.status,
                'sent_at': msg.sent_at.isoformat() if msg.sent_at else None,
                'created_at': msg.created_at.isoformat(),
                'sent_by': msg.sent_by.username if msg.sent_by else 'System',
                'segments': msg.segments_count,
            })
        
        total_count = SMSMessage.objects.count()
        
        return JsonResponse({
            'success': True,
            'messages': messages_data,
            'total_count': total_count,
            'has_more': offset + limit < total_count
        })
        
    except Exception as e:
        logger.exception('Error fetching SMS history')
        return JsonResponse({'success': False, 'error': f'Error fetching history: {str(e)}'}, status=500)


@login_required
@require_GET
def sms_players_list(request):
    """Get paginated list of players for SMS messaging"""
    if not request.user.is_ttsa_admin:
        return JsonResponse({'success': False, 'error': 'TTSA Admin access required'}, status=403)
    
    try:
        from ttsa_app.models import PlayerProfile
        from django.core.paginator import Paginator
        
        page = int(request.GET.get('page', 1))
        per_page = int(request.GET.get('per_page', 20))
        search = request.GET.get('search', '').strip()
        
        # Build query
        queryset = PlayerProfile.objects.select_related('user').filter(
            user__role__in=['player', 'player_plus']
        )
        
        # Apply search filter if provided
        if search:
            queryset = queryset.filter(
                Q(user__username__icontains=search) |
                Q(user__first_name__icontains=search) |
                Q(user__last_name__icontains=search) |
                Q(user__email__icontains=search) |
                Q(phone_number__icontains=search)
            )
        
        # Order by most recently joined
        queryset = queryset.order_by('-user__date_joined')
        
        # Apply pagination
        paginator = Paginator(queryset, per_page)
        players_page = paginator.get_page(page)
        
        # Build response data
        players_data = []
        for profile in players_page:
            players_data.append({
                'id': profile.user_id,
                'username': profile.user.username,
                'first_name': profile.user.first_name or '',
                'last_name': profile.user.last_name or '',
                'email': profile.user.email,
                'phone_number': profile.phone_number or '',
                'rating': profile.rating,
                'role': profile.user.role,
            })
        
        return JsonResponse({
            'success': True,
            'players': players_data,
            'pagination': {
                'page': page,
                'per_page': per_page,
                'total_pages': paginator.num_pages,
                'total_count': paginator.count,
                'has_next': players_page.has_next(),
                'has_previous': players_page.has_previous(),
            }
        })
        
    except Exception as e:
        logger.exception('Error fetching SMS players list')
        return JsonResponse({'success': False, 'error': f'Error fetching players: {str(e)}'}, status=500)


@login_required
@require_GET
def get_quick_select_players(request):
    """Get players for quick select (active players, player plus, etc.)"""
    if not request.user.is_ttsa_admin:
        return JsonResponse({'success': False, 'error': 'TTSA Admin access required'}, status=403)
    
    try:
        from datetime import timedelta
        from ttsa_app.models import PlayerProfile
        
        select_type = request.GET.get('type', 'active')
        active_since = (timezone.now() - timedelta(days=30)).date()
        
        if select_type == 'active':
            # Active players (played in last 30 days)
            profiles = PlayerProfile.objects.select_related('user').filter(
                user__role__in=['player', 'player_plus'],
                last_played__gte=active_since,
                phone_number__isnull=False
            ).exclude(phone_number='').only('user__id', 'user__username', 'user__first_name', 'user__last_name', 'phone_number')[:100]
        elif select_type == 'player_plus':
            # Player Plus members
            profiles = PlayerProfile.objects.select_related('user').filter(
                user__role='player_plus',
                phone_number__isnull=False
            ).exclude(phone_number='').only('user__id', 'user__username', 'user__first_name', 'user__last_name', 'phone_number')[:100]
        elif select_type == 'all':
            # Every player account with a phone number (across the whole database)
            profiles = PlayerProfile.objects.select_related('user').filter(
                user__role__in=['player', 'player_plus'],
                phone_number__isnull=False
            ).exclude(phone_number='').only('user__id', 'user__username', 'user__first_name', 'user__last_name', 'phone_number')
        else:
            return JsonResponse({'success': False, 'error': 'Invalid select type'}, status=400)
        
        players_data = [
            {
                'id': profile.user_id,
                'username': profile.user.username,
                'first_name': profile.user.first_name or '',
                'last_name': profile.user.last_name or '',
                'phone_number': profile.phone_number or '',
            }
            for profile in profiles
        ]
        
        return JsonResponse({
            'success': True,
            'players': players_data,
            'count': len(players_data)
        })
        
    except Exception as e:
        logger.exception('Error fetching quick select players')
        return JsonResponse({'success': False, 'error': f'Error fetching players: {str(e)}'}, status=500)


def _render_sms_placeholders(template, recipient, tournament_ctx, include_recipient=True):
    """Replace {name}/{phone}/{tournament}/{date}/{venue}/{points} placeholders.

    Recipient-level values win; tournament context fills the rest. Missing
    values render as an em dash so no raw placeholder reaches the SMS.
    """
    mapping = {}
    if include_recipient:
        mapping.update({
            'name': recipient.get('name') or 'Player',
            'phone': recipient.get('phone_number') or recipient.get('phone') or '',
            'points': recipient.get('points') or '',
        })
    mapping.update({
        'tournament': recipient.get('tournament') or tournament_ctx.get('name') or '',
        'date': recipient.get('date') or tournament_ctx.get('date') or '',
        'venue': recipient.get('venue') or tournament_ctx.get('venue') or '',
    })
    for key, value in mapping.items():
        text = str(value) if value not in (None, '') else '—'
        template = template.replace('{' + key + '}', text)
    return template


def _sms_tournament_context(tournament):
    """Placeholder values derived from a tournament record."""
    start = getattr(tournament, 'start_date', None)
    return {
        'name': tournament.name or '',
        'date': start.strftime('%d %b %Y') if start else '',
        'venue': tournament.venue or '',
    }


def _profile_phone_for_name(player_name):
    """Best-effort phone lookup for a tournament player name via user accounts."""
    from ttsa_app.models import PlayerProfile, User
    parts = (player_name or '').strip().split(None, 1)
    if not parts:
        return ''
    first = parts[0]
    last = parts[1] if len(parts) > 1 else ''
    qs = User.objects.filter(first_name__iexact=first)
    if last:
        qs = qs.filter(last_name__iexact=last)
    profile = PlayerProfile.objects.select_related('user').filter(
        user__in=qs, phone_number__isnull=False
    ).exclude(phone_number='').first()
    return profile.phone_number if profile else ''


@login_required
@require_GET
def sms_tournaments_list(request):
    """List all tournaments (including historical) for SMS recipient selection."""
    if not request.user.is_ttsa_admin:
        return JsonResponse({'success': False, 'error': 'TTSA Admin access required'}, status=403)
    try:
        tournaments = Tournament.objects.order_by('-start_date').values(
            'id', 'name', 'venue', 'start_date', 'status'
        )[:500]
        data = [{
            'id': t['id'],
            'name': t['name'],
            'venue': t['venue'],
            'date': t['start_date'].strftime('%d %b %Y') if t['start_date'] else '',
            'status': t['status'],
        } for t in tournaments]
        return JsonResponse({'success': True, 'tournaments': data})
    except Exception as e:
        logger.exception('Error fetching SMS tournament list')
        return JsonResponse({'success': False, 'error': f'Error fetching tournaments: {str(e)}'}, status=500)


@login_required
@require_GET
def sms_tournament_players(request):
    """Get SMS recipients for every player who participated in a tournament.

    Works with historical tournaments. Players are deduplicated by phone
    number (falling back to name) so nobody receives the message twice.
    """
    if not request.user.is_ttsa_admin:
        return JsonResponse({'success': False, 'error': 'TTSA Admin access required'}, status=403)
    try:
        from .models import TournamentPlayer
        tournament_id = request.GET.get('tournament_id')
        tournament = get_object_or_404(Tournament, id=tournament_id)
        ctx = _sms_tournament_context(tournament)

        players = tournament.players.exclude(
            status__in=['withdrawn', 'disqualified', 'pending_payment']
        ).select_related('team').order_by('player_name')

        seen = set()
        recipients = []
        skipped_no_phone = 0
        for p in players:
            phone = (p.phone or '').strip()
            if not phone:
                phone = _profile_phone_for_name(p.player_name)
            if not phone:
                skipped_no_phone += 1
                continue
            dedupe_key = phone
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            recipients.append({
                'id': f'tp_{p.id}',
                'name': p.player_name,
                'first_name': p.player_name,
                'last_name': '',
                'username': p.player_name,
                'phone_number': phone,
                'rating': p.rating,
                'tournament': ctx['name'],
                'date': ctx['date'],
                'venue': ctx['venue'],
                'points': str(p.points),
            })

        return JsonResponse({
            'success': True,
            'tournament': {'id': tournament.id, **ctx},
            'players': recipients,
            'count': len(recipients),
            'skipped_no_phone': skipped_no_phone,
        })
    except Exception as e:
        logger.exception('Error fetching tournament players for SMS')
        return JsonResponse({'success': False, 'error': f'Error fetching tournament players: {str(e)}'}, status=500)
