from django.db import models
from django.core.exceptions import ValidationError
from django.conf import settings
from django.utils import timezone
import re


class YouTubeChannel(models.Model):
    """Model for storing YouTube channel information"""
    
    channel_id = models.CharField(max_length=100, unique=True, db_index=True)
    channel_url = models.URLField(max_length=255, unique=True)
    channel_name = models.CharField(max_length=255)
    channel_description = models.TextField(blank=True)
    channel_thumbnail_url = models.URLField(max_length=255, blank=True)
    video_count = models.PositiveIntegerField(default=0)
    view_count = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    is_active = models.BooleanField(default=True)
    
    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['channel_id']),
            models.Index(fields=['channel_name']),
            models.Index(fields=['is_active']),
        ]
    
    def __str__(self):
        return self.channel_name
    
    def clean(self):
        """Validate channel URL format"""
        if not self.is_valid_youtube_channel_url(self.channel_url):
            raise ValidationError({'channel_url': 'Invalid YouTube channel URL format'})
    
    @staticmethod
    def is_valid_youtube_channel_url(url):
        """Validate if the URL is a valid YouTube channel URL"""
        patterns = [
            r'^https?://(www\.)?youtube\.com/channel/[A-Za-z0-9_-]{24}$',
            r'^https?://(www\.)?youtube\.com/c/[A-Za-z0-9_-]+$',
            r'^https?://(www\.)?youtube\.com/@[A-Za-z0-9_.-]+$',
            r'^https?://(www\.)?youtube\.com/user/[A-Za-z0-9_-]+$',
        ]
        return any(re.match(pattern, url) for pattern in patterns)


class SyncNotification(models.Model):
    """Model for tracking video sync notifications"""
    
    NOTIFICATION_TYPES = [
        ('sync_started', 'Sync Started'),
        ('sync_completed', 'Sync Completed'),
        ('sync_failed', 'Sync Failed'),
        ('video_added', 'Video Added'),
    ]
    
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, db_index=True, db_constraint=False)
    notification_type = models.CharField(max_length=20, choices=NOTIFICATION_TYPES, db_index=True)
    title = models.CharField(max_length=200)
    message = models.TextField()
    channel_name = models.CharField(max_length=255, blank=True)
    video_title = models.CharField(max_length=255, blank=True)
    task_id = models.CharField(max_length=255, blank=True, db_index=True)
    videos_added = models.IntegerField(default=0)
    videos_skipped = models.IntegerField(default=0)
    is_read = models.BooleanField(default=False, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    
    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['user', '-created_at']),
            models.Index(fields=['user', 'is_read', '-created_at']),
            models.Index(fields=['notification_type', '-created_at']),
        ]
    
    def __str__(self):
        return f"{self.user.username} - {self.title}"


class Tournament(models.Model):
    """Model for chess tournaments"""
    
    STATUS_CHOICES = [
        ('draft', 'Draft'),
        ('published', 'Published'),
        ('registration', 'Open for Registration'),
        ('upcoming', 'Upcoming'),
        ('in_progress', 'In Progress'),
        ('ongoing', 'Ongoing'),
        ('completed', 'Completed'),
        ('finished', 'Finished'),
        ('cancelled', 'Cancelled'),
        ('closed', 'Closed'),
    ]
    
    CATEGORY_CHOICES = [
        ('open', 'Open'),
        ('junior', 'Junior'),
        ('senior', 'Senior'),
        ('rapid', 'Rapid'),
        ('blitz', 'Blitz'),
    ]
    
    FORMAT_CHOICES = [
        ('swiss', 'Swiss System'),
        ('round_robin', 'Round Robin'),
        ('elimination', 'Knockout'),
        ('double_elimination', 'Double Elimination'),
    ]

    TYPE_CHOICES = [
        ('individual', 'Individual'),
        ('team', 'Team'),
    ]
    
    # Basic Information
    name = models.CharField(max_length=255, db_index=True)
    slug = models.SlugField(max_length=255, unique=True, db_index=True)
    description = models.TextField(blank=True)
    venue = models.CharField(max_length=255, db_index=True)
    
    # Tournament Details
    category = models.CharField(max_length=20, choices=CATEGORY_CHOICES, db_index=True)
    format = models.CharField(max_length=20, choices=FORMAT_CHOICES, default='swiss')
    tournament_type = models.CharField(max_length=20, choices=TYPE_CHOICES, default='individual', db_index=True)
    rounds = models.PositiveIntegerField(default=7)
    time_control = models.CharField(max_length=20, help_text="e.g., '90+30', '15+10'")
    
    # Dates and Times
    start_date = models.DateTimeField(db_index=True)
    end_date = models.DateTimeField()
    registration_deadline = models.DateTimeField()
    
    # Registration
    entry_fee = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    max_players = models.PositiveIntegerField(default=32)
    current_players = models.PositiveIntegerField(default=0, editable=False)
    
    # Status and Management
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='draft', db_index=True)
    is_active = models.BooleanField(default=True, db_index=True)
    is_featured = models.BooleanField(default=False, db_index=True)
    
    # Awards
    first_place_prize = models.CharField(max_length=255, blank=True, help_text="Prize for first place")
    second_place_prize = models.CharField(max_length=255, blank=True, help_text="Prize for second place")
    third_place_prize = models.CharField(max_length=255, blank=True, help_text="Prize for third place")
    certificate_available = models.BooleanField(default=True, help_text="Whether certificates are available for participants")
    
    # Metadata
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, db_index=True, db_constraint=False)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)
    completed_at = models.DateTimeField(null=True, blank=True, db_index=True)
    
    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['name']),
            models.Index(fields=['category', 'status']),
            models.Index(fields=['start_date', 'status']),
            models.Index(fields=['created_by', '-created_at']),
            models.Index(fields=['is_active', 'status', '-start_date']),
        ]
    
    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        # Generate slug if not provided
        if not self.slug:
            from django.utils.text import slugify
            base_slug = slugify(self.name)
            slug = base_slug
            counter = 1
            # Ensure slug is unique
            while Tournament.objects.filter(slug=slug).exists():
                slug = f"{base_slug}-{counter}"
                counter += 1
            self.slug = slug
        
        update_fields = kwargs.get('update_fields')
        if self.status == 'completed' and self.completed_at is None:
            self.completed_at = timezone.now()
            if update_fields is not None:
                kwargs['update_fields'] = set(update_fields) | {'completed_at'}
        elif self.status != 'completed' and self.completed_at is not None:
            self.completed_at = None
            if update_fields is not None:
                kwargs['update_fields'] = set(update_fields) | {'completed_at'}
        super().save(*args, **kwargs)
    
    def clean(self):
        """Validate tournament data"""
        # Validate dates only if they are not None
        if self.end_date is not None and self.start_date is not None and self.end_date <= self.start_date:
            raise ValidationError('End date must be after start date')
        
        if self.registration_deadline is not None and self.start_date is not None and self.registration_deadline >= self.start_date:
            raise ValidationError('Registration deadline must be before tournament start date')
        
        # Validate numeric values only if they are not None
        if self.max_players is not None and self.max_players < 2:
            raise ValidationError('Maximum players must be at least 2')
        
        if self.rounds is not None and self.rounds < 1:
            raise ValidationError('Number of rounds must be at least 1')
    
    @property
    def available_slots(self):
        """Calculate available slots"""
        return max(0, self.max_players - self.current_players)
    
    @property
    def is_registration_open(self):
        """Check if registration is still open"""
        return (
            self.status in ['published', 'registration', 'upcoming'] and
            self.registration_deadline > timezone.now() and
            self.available_slots > 0
        )
    
    @property
    def registered_players_count(self):
        """Get count of registered players only"""
        return self.players.filter(status='registered').count()
    
    @property
    def is_full(self):
        """Check if tournament is full"""
        return self.current_players >= self.max_players


class TournamentPlayer(models.Model):
    """Model for tournament participants"""
    
    STATUS_CHOICES = [
        ('pending_payment', 'Pending Payment'),
        ('registered', 'Registered'),
        ('confirmed', 'Confirmed'),
        ('withdrawn', 'Withdrawn'),
        ('disqualified', 'Disqualified'),
    ]

    PAYMENT_STATUS_CHOICES = [
        ('unpaid', 'Unpaid'),
        ('pending', 'Payment Pending'),
        ('paid', 'Paid'),
        ('free', 'Free'),
    ]

    tournament = models.ForeignKey(Tournament, on_delete=models.CASCADE, related_name='players', db_index=True)
    team = models.ForeignKey('TournamentTeam', on_delete=models.SET_NULL, null=True, blank=True, related_name='members', db_index=True)
    player_name = models.CharField(max_length=255, db_index=True)
    rating = models.PositiveIntegerField(db_index=True)
    rating_deviation = models.FloatField(default=350.0)  # Glicko-2 rating deviation
    volatility = models.FloatField(default=0.06)  # Glicko-2 volatility
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=20, blank=True)
    category = models.CharField(max_length=20, choices=Tournament.CATEGORY_CHOICES)
    
    # Tournament Statistics
    points = models.DecimalField(max_digits=5, decimal_places=2, default=0, db_index=True)
    wins = models.PositiveIntegerField(default=0)
    losses = models.PositiveIntegerField(default=0)
    draws = models.PositiveIntegerField(default=0)
    
    # Tie-break scores
    buchholz = models.DecimalField(max_digits=6, decimal_places=2, default=0)
    sonneborn_berger = models.DecimalField(max_digits=6, decimal_places=2, default=0)
    
    # Status and Metadata
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='registered', db_index=True)
    payment_status = models.CharField(max_length=20, choices=PAYMENT_STATUS_CHOICES, default='unpaid', db_index=True)
    rank = models.PositiveIntegerField(null=True, blank=True, db_index=True)
    registered_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-points', '-buchholz', '-sonneborn_berger', 'player_name']
        indexes = [
            models.Index(fields=['tournament', '-points']),
            models.Index(fields=['tournament', 'status']),
            models.Index(fields=['tournament', 'rank']),
            models.Index(fields=['rating']),
            models.Index(fields=['player_name']),
            models.Index(fields=['team']),
            models.Index(fields=['tournament', 'player_name']),  # Composite index for faster duplicate checks
        ]
        unique_together = ['tournament', 'player_name', 'team']
    
    def __str__(self):
        return f"{self.player_name} - {self.tournament.name}"
    
    @property
    def games_played(self):
        """Calculate total games played"""
        return self.wins + self.losses + self.draws


class TournamentTeam(models.Model):
    """Model for team tournaments"""

    TEAM_STATUS_CHOICES = [
        ('registered', 'Registered'),
        ('confirmed', 'Confirmed'),
        ('withdrawn', 'Withdrawn'),
        ('disqualified', 'Disqualified'),
    ]

    tournament = models.ForeignKey(Tournament, on_delete=models.CASCADE, related_name='teams', db_index=True)
    team_name = models.CharField(max_length=255, db_index=True)
    team_captain = models.ForeignKey(TournamentPlayer, on_delete=models.SET_NULL, null=True, blank=True, related_name='captained_teams')
    category = models.CharField(max_length=20, choices=Tournament.CATEGORY_CHOICES)

    # Team Statistics
    points = models.DecimalField(max_digits=5, decimal_places=2, default=0, db_index=True)
    wins = models.PositiveIntegerField(default=0)
    losses = models.PositiveIntegerField(default=0)
    draws = models.PositiveIntegerField(default=0)

    # Tie-break scores
    buchholz = models.DecimalField(max_digits=6, decimal_places=2, default=0)
    sonneborn_berger = models.DecimalField(max_digits=6, decimal_places=2, default=0)

    # Status and Metadata
    status = models.CharField(max_length=20, choices=TEAM_STATUS_CHOICES, default='registered', db_index=True)
    rank = models.PositiveIntegerField(null=True, blank=True, db_index=True)
    registered_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-points', '-buchholz', '-sonneborn_berger', 'team_name']
        indexes = [
            models.Index(fields=['tournament', '-points']),
            models.Index(fields=['tournament', 'status']),
            models.Index(fields=['tournament', 'rank']),
            models.Index(fields=['team_name']),
        ]
        unique_together = ['tournament', 'team_name']

    def __str__(self):
        return f"{self.team_name} - {self.tournament.name}"

    @property
    def games_played(self):
        """Calculate total games played"""
        return self.wins + self.losses + self.draws


class TournamentGame(models.Model):
    """Model for individual tournament games"""
    
    RESULT_CHOICES = [
        ('1-0', 'White Wins'),
        ('0-1', 'Black Wins'),
        ('½-½', 'Draw'),
        ('*', 'Not Started/In Progress'),
    ]
    
    STATUS_CHOICES = [
        ('scheduled', 'Scheduled'),
        ('in_progress', 'In Progress'),
        ('completed', 'Completed'),
        ('adjourned', 'Adjourned'),
        ('forfeit', 'Forfeit'),
    ]
    
    tournament = models.ForeignKey(Tournament, on_delete=models.CASCADE, related_name='games', db_index=True)
    round_number = models.PositiveIntegerField(db_index=True)
    board_number = models.PositiveIntegerField(db_index=True)
    
    # Players
    white_player = models.ForeignKey(TournamentPlayer, on_delete=models.CASCADE, related_name='white_games', db_index=True)
    black_player = models.ForeignKey(TournamentPlayer, on_delete=models.CASCADE, related_name='black_games', db_index=True)
    
    # Game Details
    result = models.CharField(max_length=5, choices=RESULT_CHOICES, default='*', db_index=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='scheduled', db_index=True)
    
    # Timing
    scheduled_time = models.DateTimeField()
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    
    # Game Data
    pgn = models.TextField(blank=True, help_text="PGN notation of the game")
    moves_count = models.PositiveIntegerField(default=0)
    
    # Metadata
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        ordering = ['round_number', 'board_number']
        indexes = [
            models.Index(fields=['tournament', 'round_number', 'board_number']),
            models.Index(fields=['white_player', 'tournament']),
            models.Index(fields=['black_player', 'tournament']),
            models.Index(fields=['tournament', 'status']),
            models.Index(fields=['tournament', 'result']),
            models.Index(fields=['scheduled_time']),
        ]
        unique_together = ['tournament', 'round_number', 'board_number']
    
    def __str__(self):
        return f"Round {self.round_number}, Board {self.board_number}: {self.white_player.player_name} vs {self.black_player.player_name}"
    
    def clean(self):
        """Validate game data"""
        if self.white_player == self.black_player:
            raise ValidationError('White and black players must be different')
        
        if self.white_player.tournament != self.black_player.tournament:
            raise ValidationError('Both players must be from the same tournament')
        
        if self.white_player.tournament != self.tournament:
            raise ValidationError('Players must be from the specified tournament')
    
    @property
    def is_completed(self):
        """Check if game is completed"""
        return self.status == 'completed' and self.result != '*'
    
    @property
    def winner(self):
        """Determine the winner of the game"""
        if self.result == '1-0':
            return self.white_player
        elif self.result == '0-1':
            return self.black_player
        elif self.result == '½-½':
            return None
        return None


class TournamentRound(models.Model):
    """Model for tournament rounds"""
    
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('pairing', 'Pairing'),
        ('active', 'Active'),
        ('completed', 'Completed'),
        ('cancelled', 'Cancelled'),
    ]
    
    tournament = models.ForeignKey(Tournament, on_delete=models.CASCADE, related_name='tournament_rounds', db_index=True)
    round_number = models.PositiveIntegerField(db_index=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending', db_index=True)
    
    # Timing
    start_time = models.DateTimeField(null=True, blank=True)
    end_time = models.DateTimeField(null=True, blank=True)
    pairings_generated_at = models.DateTimeField(null=True, blank=True)
    
    # Configuration
    time_control = models.CharField(max_length=20, help_text="Time control for this round")
    bye_players = models.ManyToManyField(TournamentPlayer, related_name='bye_rounds', blank=True)
    
    # Metadata
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        ordering = ['round_number']
        indexes = [
            models.Index(fields=['tournament', 'round_number']),
            models.Index(fields=['status']),
        ]
        unique_together = ['tournament', 'round_number']
    
    def __str__(self):
        return f"{self.tournament.name} - Round {self.round_number}"
    
    @property
    def games_count(self):
        return TournamentGame.objects.filter(tournament=self.tournament, round_number=self.round_number).count()
    
    @property
    def completed_games_count(self):
        return TournamentGame.objects.filter(tournament=self.tournament, round_number=self.round_number, status='completed').count()
    
    @property
    def is_active(self):
        return self.status == 'active'
    
    @property
    def is_completed(self):
        return self.status == 'completed'


class TournamentStanding(models.Model):
    """Model for tournament standings and tie-break calculations"""
    
    tournament = models.ForeignKey(Tournament, on_delete=models.CASCADE, related_name='standings', db_index=True)
    player = models.ForeignKey(TournamentPlayer, on_delete=models.CASCADE, related_name='standings', db_index=True)
    round_number = models.PositiveIntegerField(db_index=True)
    
    # Basic Statistics
    points = models.DecimalField(max_digits=5, decimal_places=2, default=0, db_index=True)
    games_played = models.PositiveIntegerField(default=0)
    wins = models.PositiveIntegerField(default=0)
    draws = models.PositiveIntegerField(default=0)
    losses = models.PositiveIntegerField(default=0)
    
    # Tie-break scores
    buchholz = models.DecimalField(max_digits=6, decimal_places=2, default=0, db_index=True)
    sonneborn_berger = models.DecimalField(max_digits=6, decimal_places=2, default=0, db_index=True)
    cumulative_score = models.DecimalField(max_digits=6, decimal_places=2, default=0)
    progressive_score = models.DecimalField(max_digits=6, decimal_places=2, default=0)
    
    # Color balance
    white_games = models.PositiveIntegerField(default=0)
    black_games = models.PositiveIntegerField(default=0)
    
    # Ranking
    rank = models.PositiveIntegerField(null=True, blank=True, db_index=True)
    previous_rank = models.PositiveIntegerField(null=True, blank=True)
    
    # Metadata
    calculated_at = models.DateTimeField(auto_now=True, db_index=True)
    
    class Meta:
        ordering = ['-points', '-buchholz', '-sonneborn_berger', 'player__player_name']
        indexes = [
            models.Index(fields=['tournament', 'round_number', '-points']),
            models.Index(fields=['tournament', 'player', 'round_number']),
            models.Index(fields=['rank']),
        ]
        unique_together = ['tournament', 'player', 'round_number']
    
    def __str__(self):
        return f"{self.player.player_name} - {self.points} points (R{self.round_number})"


class TournamentPairing(models.Model):
    """Model for tournament pairings and pairing history"""
    
    tournament = models.ForeignKey(Tournament, on_delete=models.CASCADE, related_name='pairings', db_index=True)
    round_number = models.PositiveIntegerField(db_index=True)
    white_player = models.ForeignKey(TournamentPlayer, on_delete=models.CASCADE, related_name='white_pairings', db_index=True)
    black_player = models.ForeignKey(TournamentPlayer, on_delete=models.CASCADE, related_name='black_pairings', db_index=True)
    
    # Pairing details
    board_number = models.PositiveIntegerField()
    pairing_method = models.CharField(max_length=50, default='swiss')  # swiss, manual, etc.
    color_preference = models.CharField(max_length=10, default='balanced')
    
    # Pairing scores (for Swiss algorithm)
    white_score = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    black_score = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    score_difference = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    
    # Opponent history
    mutual_games = models.PositiveIntegerField(default=0, help_text="Number of times these players have faced each other")
    
    # Metadata
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    
    class Meta:
        ordering = ['round_number', 'board_number']
        indexes = [
            models.Index(fields=['tournament', 'round_number', 'board_number']),
            models.Index(fields=['white_player', 'tournament']),
            models.Index(fields=['black_player', 'tournament']),
        ]
        unique_together = ['tournament', 'round_number', 'board_number']
    
    def __str__(self):
        return f"R{self.round_number} B{self.board_number}: {self.white_player.player_name} (W) vs {self.black_player.player_name} (B)"


class TournamentResult(models.Model):
    """Model for detailed game results"""
    
    game = models.OneToOneField(TournamentGame, on_delete=models.CASCADE, related_name='detailed_result', db_index=True)
    
    # Result details
    result = models.CharField(max_length=5, choices=TournamentGame.RESULT_CHOICES)
    result_method = models.CharField(max_length=50, default='normal')  # normal, forfeit, default, etc.
    
    # Time information
    white_time_remaining = models.CharField(max_length=20, blank=True)
    black_time_remaining = models.CharField(max_length=20, blank=True)
    
    # Additional details
    moves = models.TextField(blank=True, help_text="Full move list in algebraic notation")
    opening = models.CharField(max_length=100, blank=True)
    termination = models.CharField(max_length=100, blank=True)
    
    # Scoring confirmation
    points_awarded = models.BooleanField(default=False)
    standings_updated = models.BooleanField(default=False)
    
    # Metadata
    entered_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, db_index=True, db_constraint=False)
    entered_at = models.DateTimeField(auto_now_add=True)
    verified_at = models.DateTimeField(null=True, blank=True)
    
    class Meta:
        indexes = [
            models.Index(fields=['game', 'result']),
            models.Index(fields=['entered_at']),
        ]
    
    def __str__(self):
        return f"Result for {self.game}: {self.result}"


class AcademySettings(models.Model):
    """Singleton settings model for academy-wide branding."""
    
    academy_name = models.CharField(max_length=255, default='TTSA Chess Academy')
    logo = models.ImageField(upload_to='academy/', blank=True, null=True)
    favicon = models.ImageField(upload_to='academy/', blank=True, null=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        verbose_name = 'Academy Settings'
        verbose_name_plural = 'Academy Settings'
    
    def save(self, *args, **kwargs):
        # Enforce a single settings row.
        self.pk = 1
        super().save(*args, **kwargs)
    
    @classmethod
    def get_settings(cls):
        settings_obj, _ = cls.objects.get_or_create(pk=1, defaults={
            'academy_name': 'TTSA Chess Academy',
        })
        return settings_obj


class SMSMessage(models.Model):
    """Model for tracking SMS messages sent to players"""
    
    MESSAGE_TYPE_CHOICES = [
        ('broadcast', 'Broadcast'),
        ('personalized', 'Personalized'),
        ('transactional', 'Transactional'),
    ]
    
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('sent', 'Sent'),
        ('delivered', 'Delivered'),
        ('failed', 'Failed'),
        ('cancelled', 'Cancelled'),
    ]
    
    # Message details
    message_type = models.CharField(max_length=20, choices=MESSAGE_TYPE_CHOICES, db_index=True)
    content = models.TextField()
    recipient_count = models.PositiveIntegerField(default=0, db_index=True)
    
    # Recipients (stored as JSON array of phone numbers)
    recipients = models.JSONField(default=list, help_text="List of recipient phone numbers")
    
    # Status tracking
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending', db_index=True)
    
    # API response details
    api_message_id = models.TextField(blank=True, help_text="Message ID from SMS provider")
    api_response = models.JSONField(default=dict, blank=True, help_text="Full API response from SMS provider")
    
    # Delivery tracking
    delivery_status = models.JSONField(default=dict, blank=True, help_text="Delivery status for each recipient")
    callback_received = models.BooleanField(default=False, db_index=True)
    
    # Error handling
    error_message = models.TextField(blank=True)
    retry_count = models.PositiveIntegerField(default=0)
    
    # Metadata
    sent_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, db_index=True, db_constraint=False)
    sent_at = models.DateTimeField(null=True, blank=True, db_index=True)
    delivered_at = models.DateTimeField(null=True, blank=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['message_type', '-created_at']),
            models.Index(fields=['status', '-created_at']),
            models.Index(fields=['sent_by', '-created_at']),
        ]
    
    def __str__(self):
        return f"{self.message_type} message to {self.recipient_count} recipients - {self.status}"
    
    @property
    def segments_count(self):
        """Calculate SMS segments based on character count"""
        return max(1, (len(self.content) + 159) // 160)


# ---------------------------------------------------------------------------
# M-Pesa (Daraja) integration for tournament registration payments
# ---------------------------------------------------------------------------

def _get_encryption_key():
    """Derive a Fernet key from ENCRYPTION_KEY or the project SECRET_KEY."""
    import base64
    import hashlib
    key = getattr(settings, 'ENCRYPTION_KEY', None)
    if not key:
        key = hashlib.sha256(settings.SECRET_KEY.encode()).digest()
        key = base64.urlsafe_b64encode(key[:32])
    elif isinstance(key, str):
        key = key.encode()
    return key


def encrypt_value(value):
    """Encrypt a sensitive string value for storage."""
    if not value:
        return value
    try:
        from cryptography.fernet import Fernet
        return Fernet(_get_encryption_key()).encrypt(value.encode()).decode()
    except Exception:
        return value


def decrypt_value(encrypted_value):
    """Decrypt a value encrypted by encrypt_value (returns input on failure)."""
    if not encrypted_value:
        return encrypted_value
    try:
        from cryptography.fernet import Fernet
        return Fernet(_get_encryption_key()).decrypt(encrypted_value.encode()).decode()
    except Exception:
        return encrypted_value


class MpesaSettings(models.Model):
    """Singleton Daraja M-Pesa configuration for TTSA tournament payments.

    Credentials are stored encrypted and are never exposed to the frontend.
    """

    ACCOUNT_TYPE_CHOICES = [
        ('paybill', 'PayBill'),
        ('till', 'Buy Goods Till'),
    ]

    account_type = models.CharField(
        max_length=10,
        choices=ACCOUNT_TYPE_CHOICES,
        default='paybill',
        db_index=True,
    )
    shortcode = models.CharField(max_length=20, blank=True)
    till_number = models.CharField(max_length=20, blank=True)

    consumer_key = models.TextField(blank=True)
    consumer_secret = models.TextField(blank=True)
    passkey = models.TextField(blank=True)

    is_active = models.BooleanField(default=False, db_index=True)
    is_test_mode = models.BooleanField(default=True)

    callback_url = models.URLField(blank=True)
    account_reference = models.CharField(max_length=30, default='TTSA')
    transaction_description = models.CharField(max_length=30, default='Tournament Fee')

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'M-Pesa Settings'
        verbose_name_plural = 'M-Pesa Settings'

    def __str__(self):
        return f'M-Pesa Settings ({"test" if self.is_test_mode else "live"})'

    def save(self, *args, **kwargs):
        self.pk = 1
        if self.account_type not in dict(self.ACCOUNT_TYPE_CHOICES):
            self.account_type = 'paybill'
        for field in ('consumer_key', 'consumer_secret', 'passkey'):
            value = getattr(self, field)
            if value and not value.startswith('gAAAAA'):
                setattr(self, field, encrypt_value(value))
        super().save(*args, **kwargs)

    @classmethod
    def get_settings(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    def get_consumer_key(self):
        return decrypt_value(self.consumer_key) if self.consumer_key else None

    def get_consumer_secret(self):
        return decrypt_value(self.consumer_secret) if self.consumer_secret else None

    def get_passkey(self):
        return decrypt_value(self.passkey) if self.passkey else None

    def get_base_url(self):
        if self.is_test_mode:
            return 'https://sandbox.safaricom.co.ke'
        return 'https://api.safaricom.co.ke'

    @property
    def party_b(self):
        """PartyB for STK push: till number for Buy Goods, shortcode for PayBill."""
        if self.account_type == 'till':
            return str(self.till_number or self.shortcode)
        return str(self.shortcode)


class TournamentPayment(models.Model):
    """M-Pesa payment record for a tournament registration."""

    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('processing', 'Processing'),
        ('completed', 'Completed'),
        ('failed', 'Failed'),
        ('cancelled', 'Cancelled'),
        ('verification_failed', 'Verification Failed'),
    ]

    tournament = models.ForeignKey(
        'Tournament', on_delete=models.CASCADE, related_name='payments', db_index=True
    )
    registration = models.ForeignKey(
        'TournamentPlayer', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='payments', db_index=True
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='tournament_payments', db_index=True
    )

    amount = models.DecimalField(max_digits=10, decimal_places=2, db_index=True)
    currency = models.CharField(max_length=3, default='KES')
    phone_number = models.CharField(max_length=20, db_index=True)

    checkout_request_id = models.CharField(max_length=100, unique=True, db_index=True)
    merchant_request_id = models.CharField(max_length=100, blank=True, db_index=True)
    mpesa_receipt_number = models.CharField(max_length=50, unique=True, null=True, blank=True, db_index=True)

    account_reference = models.CharField(max_length=30, blank=True)
    transaction_desc = models.CharField(max_length=30, blank=True)

    status = models.CharField(max_length=30, choices=STATUS_CHOICES, default='pending', db_index=True)
    result_code = models.CharField(max_length=20, blank=True)
    result_desc = models.TextField(blank=True)
    callback_data = models.JSONField(default=dict, blank=True)

    paid_at = models.DateTimeField(null=True, blank=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['tournament', 'status']),
            models.Index(fields=['user', 'tournament']),
            models.Index(fields=['registration', 'status']),
        ]

    def __str__(self):
        return f"Payment {self.mpesa_receipt_number or self.checkout_request_id} - KES {self.amount} ({self.status})"


class PageVisit(models.Model):
    """Track page visits for analytics (online users and site traffic)."""
    path = models.CharField(max_length=255, db_index=True, help_text="URL path visited")
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.TextField(blank=True)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='page_visits')
    session_key = models.CharField(max_length=255, blank=True, null=True, db_index=True, help_text="Session key for online tracking")
    visited_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        verbose_name = "Page Visit"
        verbose_name_plural = "Page Visits"
        ordering = ['-visited_at']
        indexes = [
            models.Index(fields=['visited_at']),
            models.Index(fields=['user', 'visited_at']),
            models.Index(fields=['session_key', 'visited_at']),
        ]

    def __str__(self):
        return f"{self.path} at {self.visited_at}"
