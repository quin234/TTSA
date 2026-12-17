from django.urls import path
from . import views

urlpatterns = [
    path('', views.admin_dashboard, name='admin_dashboard'),
    path('api/dashboard/', views.admin_dashboard_data, name='admin_dashboard_data'),
    path('api/players/', views.admin_players_data, name='admin_players_data'),
    path('api/players/search/', views.admin_search_players, name='admin_search_players'),
    path('api/players/create/', views.admin_create_player, name='admin_create_player'),
    path('api/players/<int:player_id>/edit/', views.admin_edit_player, name='admin_edit_player'),
    path('api/players/<int:player_id>/delete/', views.admin_delete_player, name='admin_delete_player'),
    path('api/players/bulk-delete/', views.admin_bulk_delete_players, name='admin_bulk_delete_players'),
    path('youtube-channels/add/', views.add_youtube_channel, name='add_youtube_channel'),
    path('youtube-channels/', views.youtube_channels_list, name='youtube_channels_list'),
    path('youtube-channels/<int:channel_id>/delete/', views.delete_youtube_channel, name='delete_youtube_channel'),
    path('api/validate-channel/', views.validate_channel_api, name='validate_channel_api'),
    path('api/sync-channel-videos/', views.sync_channel_videos, name='sync_channel_videos'),
    path('api/notifications/', views.get_notifications, name='get_notifications'),
    path('api/notifications/<int:notification_id>/read/', views.mark_notification_read, name='mark_notification_read'),
    path('video-lessons/add/', views.add_video_lesson, name='add_video_lesson'),
    path('video-lessons/', views.video_library, name='video_library'),
    path('video-lessons/<int:video_id>/delete/', views.delete_video_lesson, name='delete_video_lesson'),
    path('api/validate-video/', views.validate_video_api, name='validate_video_api'),
    
    # Tournament URLs (legacy admin list removed; use /my-tournaments/ instead)
    path('tournaments/create/', views.tournament_create, name='tournament_create'),
    path('tournaments/<int:tournament_id>/', views.tournament_detail, name='tournament_detail'),
    path('tournaments/<int:tournament_id>/edit/', views.tournament_edit, name='tournament_edit'),
    path('tournaments/<int:tournament_id>/delete/', views.tournament_delete, name='tournament_delete'),
    path('tournaments/<int:tournament_id>/players/', views.tournament_players, name='tournament_players'),
    path('tournaments/<int:tournament_id>/players/<int:player_id>/remove/', views.tournament_remove_player, name='tournament_remove_player'),
    path('tournaments/<int:tournament_id>/games/', views.tournament_games, name='tournament_games'),
    path('tournaments/<int:tournament_id>/games/<int:game_id>/result/', views.tournament_update_game_result, name='tournament_update_game_result'),
    path('api/tournaments/', views.tournament_api_data, name='tournament_api_data'),
    path('api/tournaments/<int:tournament_id>/', views.tournament_api_data, name='tournament_api_detail'),
    
    # Round Management URLs
    path('api/tournaments/<int:tournament_id>/rounds/', views.tournament_rounds_api, name='tournament_rounds_api'),
    path('api/tournaments/<int:tournament_id>/generate-next-round/', views.generate_next_round, name='generate_next_round'),
    path('api/tournaments/<int:tournament_id>/generate-round/<int:round_number>/', views.generate_specific_round, name='generate_specific_round'),
    path('api/tournaments/<int:tournament_id>/delete-round-pairings/<int:round_number>/', views.delete_round_pairings, name='delete_round_pairings'),
    path('api/tournaments/<int:tournament_id>/games/<int:game_id>/result/', views.update_game_result_api, name='update_game_result_api'),
    path('api/tournaments/<int:tournament_id>/submit-round/', views.submit_round_results_api, name='submit_round_results_api'),
    path('api/tournaments/<int:tournament_id>/games/', views.tournament_games_api, name='tournament_games_api'),
    path('api/tournaments/<int:tournament_id>/games/<int:round_number>/', views.tournament_games_api, name='tournament_games_round'),
    path('api/tournaments/<int:tournament_id>/standings/', views.tournament_standings_api, name='tournament_standings_api'),
    path('api/tournaments/<int:tournament_id>/standings/<int:round_number>/', views.tournament_standings_api, name='tournament_standings_round'),
    path('api/tournaments/<int:tournament_id>/print-pairings/<int:round_number>/', views.print_pairings, name='print_pairings'),
    path('api/tournaments/<int:tournament_id>/print-certificates/', views.print_certificates, name='print_certificates'),
    path('api/tournaments/<int:tournament_id>/print-standings/', views.print_standings, name='print_standings'),
    path('api/tournaments/<int:tournament_id>/print-standings/<int:round_number>/', views.print_standings, name='print_standings_round'),
    path('api/tournaments/<int:tournament_id>/print-statistics/', views.print_player_statistics, name='print_player_statistics'),
    
    # Player Plus application review
    path('player-plus/applications/', views.player_plus_applications, name='player_plus_applications'),
    path('player-plus/applications/<int:application_id>/approve/', views.approve_player_plus_application, name='approve_player_plus_application'),
    path('player-plus/applications/<int:application_id>/reject/', views.reject_player_plus_application, name='reject_player_plus_application'),

    # Settings / Profile management
    path('settings/profile/update/', views.admin_update_profile, name='admin_update_profile'),
    path('settings/profile/change-password/', views.admin_change_password, name='admin_change_password'),
    path('settings/profile/upload-photo/', views.admin_upload_profile_photo, name='admin_upload_profile_photo'),
    path('settings/branding/update/', views.admin_update_branding, name='admin_update_branding'),

    # SMS Messaging
    path('api/sms/players/', views.sms_players_list, name='sms_players_list'),
    path('api/sms/send/', views.send_sms_message, name='send_sms_message'),
    path('api/sms/history/', views.sms_message_history, name='sms_message_history'),
    path('api/sms/quick-select/', views.get_quick_select_players, name='get_quick_select_players'),
    path('api/sms/tournaments/', views.sms_tournaments_list, name='sms_tournaments_list'),
    path('api/sms/tournament-players/', views.sms_tournament_players, name='sms_tournament_players'),
]
