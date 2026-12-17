"""Utility functions for YouTube channel operations"""
import re
import requests
import feedparser
from urllib.parse import urlparse, parse_qs
from django.conf import settings


class YouTubeChannelError(Exception):
    """Custom exception for YouTube channel errors"""
    pass


class YouTubeVideoError(Exception):
    """Custom exception for YouTube video errors"""
    pass


def fetch_channel_videos(channel_id, api_key=None, max_results=50):
    """
    Fetch all videos from a YouTube channel using the YouTube Data API
    
    Args:
        channel_id: YouTube channel ID or handle
        api_key: YouTube API key (optional, will use settings if not provided)
        max_results: Maximum number of videos to fetch per page (default: 50)
    
    Returns:
        List of video dictionaries with video metadata
    
    Raises:
        YouTubeChannelError: If API request fails or channel not found
    """
    if not api_key:
        api_key = getattr(settings, 'YOUTUBE_API_KEY', None)
    
    if not api_key:
        raise YouTubeChannelError("YouTube API key not configured")
    
    videos = []
    next_page_token = None
    
    while True:
        # Try to get videos by channel ID first
        api_url = f'https://www.googleapis.com/youtube/v3/search'
        params = {
            'part': 'snippet',
            'channelId': channel_id if not channel_id.startswith('@') else None,
            'forHandle': channel_id.lstrip('@') if channel_id.startswith('@') else None,
            'order': 'date',
            'type': 'video',
            'maxResults': max_results,
            'key': api_key
        }
        
        # Remove None values
        params = {k: v for k, v in params.items() if v is not None}
        
        if next_page_token:
            params['pageToken'] = next_page_token
        
        try:
            response = requests.get(api_url, params=params, timeout=10)
            response.raise_for_status()
            data = response.json()
        except requests.RequestException as e:
            raise YouTubeChannelError(f"Failed to fetch videos from YouTube API: {str(e)}")
        
        if not data.get('items'):
            break
        
        for item in data['items']:
            snippet = item.get('snippet', {})
            video_id = item.get('id', {}).get('videoId') if isinstance(item.get('id'), dict) else item.get('id')
            
            if not video_id:
                continue
            
            video_data = {
                'video_id': video_id,
                'title': snippet.get('title', ''),
                'description': snippet.get('description', ''),
                'channel_name': snippet.get('channelTitle', ''),
                'published_at': snippet.get('publishedAt', ''),
                'thumbnail_url': snippet.get('thumbnails', {}).get('high', {}).get('url', '') or \
                               snippet.get('thumbnails', {}).get('medium', {}).get('url', '') or \
                               snippet.get('thumbnails', {}).get('default', {}).get('url', ''),
            }
            videos.append(video_data)
        
        next_page_token = data.get('nextPageToken')
        if not next_page_token:
            break
    
    return videos


INNERTUBE_URL = 'https://www.youtube.com/youtubei/v1/browse?prettyPrint=false'
INNERTUBE_CLIENT = {
    'clientName': 'WEB',
    'clientVersion': '2.20250312.04.00',
    'hl': 'en',
    'gl': 'US',
}


def _walk_json(obj, key):
    """Yield every value stored under `key` anywhere in a nested JSON structure."""
    if isinstance(obj, dict):
        if key in obj:
            yield obj[key]
        for value in obj.values():
            yield from _walk_json(value, key)
    elif isinstance(obj, list):
        for value in obj:
            yield from _walk_json(value, key)


def _innertube_browse(payload):
    headers = {
        'Content-Type': 'application/json',
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                      '(KHTML, like Gecko) Chrome/124.0 Safari/537.36',
        'X-YouTube-Client-Name': 'WEB',
        'X-YouTube-Client-Version': INNERTUBE_CLIENT['clientVersion'],
    }
    body = {'context': {'client': INNERTUBE_CLIENT}}
    body.update(payload)
    try:
        response = requests.post(INNERTUBE_URL, json=body, headers=headers, timeout=15)
        response.raise_for_status()
        return response.json()
    except (requests.RequestException, ValueError) as e:
        raise YouTubeChannelError(f"Failed to fetch from YouTube innertube API: {str(e)}")


def fetch_channel_videos_innertube(channel_id, max_results=500):
    """
    Fetch channel videos through YouTube's internal innertube browse API by
    paginating the channel's uploads playlist. Works without an API key and
    without hitting the consent wall. Returns the same dict shape as
    fetch_channel_videos.
    """
    if not re.match(r'^UC[A-Za-z0-9_-]{22}$', channel_id):
        raise YouTubeChannelError("Innertube video fetch requires a UC... channel ID")

    # A channel's uploads playlist id is 'UU' + channel_id without the 'UC' prefix;
    # innertube addresses playlists with a 'VL' prefix.
    uploads_playlist_id = 'UU' + channel_id[2:]
    browse_id = 'VL' + uploads_playlist_id

    videos = []
    seen_ids = set()
    continuation = None

    # Each page returns ~100 videos; cap pages defensively
    for _ in range(50):
        payload = {'continuation': continuation} if continuation else {'browseId': browse_id}
        data = _innertube_browse(payload)

        for lockup in _walk_json(data, 'lockupViewModel'):
            if not isinstance(lockup, dict):
                continue
            video_id = lockup.get('contentId')
            if not video_id or video_id in seen_ids:
                continue
            seen_ids.add(video_id)

            meta = lockup.get('metadata', {}).get('lockupMetadataViewModel', {})
            title = meta.get('title', {}).get('content', '')

            channel_name = ''
            rows = meta.get('metadata', {}).get('contentMetadataViewModel', {}).get('metadataRows', [])
            if rows:
                parts = rows[0].get('metadataParts', [])
                if parts:
                    channel_name = parts[0].get('text', {}).get('content', '')

            videos.append({
                'video_id': video_id,
                'title': title,
                'description': '',
                'channel_name': channel_name,
                'published_at': '',
                'thumbnail_url': f'https://i.ytimg.com/vi/{video_id}/hqdefault.jpg',
            })

            if max_results and max_results > 0 and len(videos) >= max_results:
                return videos[:max_results]

        # Find the next-page continuation token
        continuation = None
        for command in _walk_json(data, 'continuationCommand'):
            if isinstance(command, dict) and command.get('token'):
                continuation = command['token']
                break
        if not continuation:
            break

    return videos[:max_results] if max_results and max_results > 0 else videos


def fetch_channel_videos_rss(channel_id, max_results=15):
    """
    Fetch recent videos from a YouTube channel via the public RSS feed.
    Works without an API key but only returns the latest ~15 uploads.

    Returns a list of video dicts in the same shape as fetch_channel_videos.
    Raises YouTubeChannelError on failure.
    """
    rss_url = get_rss_feed_url(channel_id)

    try:
        response = requests.get(rss_url, timeout=10)
        response.raise_for_status()
    except requests.RequestException as e:
        raise YouTubeChannelError(f"Failed to fetch channel RSS feed: {str(e)}")

    feed = feedparser.parse(response.content)
    if not feed or not feed.entries:
        raise YouTubeChannelError("Channel RSS feed returned no videos")

    channel_name = feed.feed.get('title', '')
    videos = []

    entries = feed.entries[:max_results] if max_results and max_results > 0 else feed.entries

    for entry in entries:
        video_id = (
            entry.get('yt_videoid')
            or (entry.get('id', '').split(':')[-1] if entry.get('id') else None)
        )
        if not video_id:
            continue

        thumbnail_url = ''
        media_thumbs = entry.get('media_thumbnail') or []
        if media_thumbs:
            thumbnail_url = media_thumbs[0].get('url', '')
        if not thumbnail_url:
            for link in entry.get('links', []):
                if link.get('rel') == 'enclosure':
                    thumbnail_url = link.get('href', '')
                    break

        videos.append({
            'video_id': video_id,
            'title': entry.get('title', ''),
            'description': entry.get('summary', '') or '',
            'channel_name': channel_name or entry.get('author', ''),
            'published_at': entry.get('published', ''),
            'thumbnail_url': thumbnail_url,
        })

    return videos


def fetch_channel_videos_auto(channel_id, api_key=None, max_results=50):
    """
    Fetch channel videos, preferring the YouTube Data API when a key is
    configured, then the innertube playlist API (full history, no key),
    and finally the public RSS feed (latest ~15 uploads only).
    """
    api_error = None
    try:
        # The Data API needs a positive page size; 0/None means "fetch all"
        return fetch_channel_videos(channel_id, api_key=api_key, max_results=max_results or 50)
    except YouTubeChannelError as e:
        api_error = e

    try:
        return fetch_channel_videos_innertube(channel_id, max_results=max_results)
    except YouTubeChannelError:
        pass

    try:
        return fetch_channel_videos_rss(channel_id, max_results=max_results)
    except YouTubeChannelError as rss_error:
        raise YouTubeChannelError(
            f"Could not fetch videos. API error: {str(api_error)}. RSS error: {str(rss_error)}"
        )


def bulk_save_video_lessons(videos, category, difficulty):
    """
    Save fetched video dicts as VideoLesson rows in bulk.
    Returns (added_count, skipped_count).
    """
    from ttsa_app.models import VideoLesson

    video_ids = [v['video_id'] for v in videos if v.get('video_id')]
    if not video_ids:
        return 0, 0

    existing_ids = set(
        VideoLesson.objects.filter(youtube_id__in=video_ids)
        .values_list('youtube_id', flat=True)
    )

    new_lessons = [
        VideoLesson(
            title=video_data.get('title', '')[:200],
            description=(video_data.get('description') or '')[:2000],
            youtube_id=video_data['video_id'],
            thumbnail_url=video_data.get('thumbnail_url', ''),
            channel_name=video_data.get('channel_name', ''),
            duration='',
            category=category,
            difficulty=difficulty,
            views=0,
            order=0,
        )
        for video_data in videos
        if video_data.get('video_id') and video_data['video_id'] not in existing_ids
    ]

    if new_lessons:
        VideoLesson.objects.bulk_create(new_lessons, batch_size=200, ignore_conflicts=True)

    return len(new_lessons), len(video_ids) - len(new_lessons)


def extract_channel_id(url_or_id):
    """
    Extract channel ID from various YouTube URL formats or return as-is if it's already an ID
    
    Supported formats:
    - https://www.youtube.com/channel/CHANNEL_ID
    - https://www.youtube.com/c/CHANNEL_NAME
    - https://www.youtube.com/@HANDLE
    - https://www.youtube.com/user/USERNAME
    - Direct channel ID (e.g., UC...)
    - Direct handle (e.g., @handle)
    """
    url_or_id = url_or_id.strip()
    
    # If it's already a channel ID (starts with UC), return as-is
    if re.match(r'^UC[A-Za-z0-9_-]{22}$', url_or_id):
        return url_or_id
    
    # If it's a handle (starts with @), return as-is
    if url_or_id.startswith('@'):
        return url_or_id
    
    # Channel ID format
    channel_match = re.search(r'youtube\.com/channel/([A-Za-z0-9_-]{24})', url_or_id)
    if channel_match:
        return channel_match.group(1)
    
    # Custom URL format (/c/)
    custom_match = re.search(r'youtube\.com/c/([A-Za-z0-9_-]+)', url_or_id)
    if custom_match:
        return custom_match.group(1)
    
    # Handle format (@)
    handle_match = re.search(r'youtube\.com/@([A-Za-z0-9_.-]+)', url_or_id)
    if handle_match:
        return f"@{handle_match.group(1)}"
    
    # User format
    user_match = re.search(r'youtube\.com/user/([A-Za-z0-9_-]+)', url_or_id)
    if user_match:
        return user_match.group(1)
    
    # Return as-is if no pattern matches (might be a custom channel name)
    return url_or_id


def get_rss_feed_url(channel_id):
    """
    Generate RSS feed URL for a YouTube channel
    """
    return f'https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}'


def resolve_channel_id_from_page(ref):
    """
    Resolve a YouTube handle, custom URL name, or channel page URL to its
    UC... channel ID without the Data API.

    Fetches the public channel page and extracts the channel ID embedded in the
    page HTML. Returns the channel ID or None if it cannot be resolved.
    """
    ref = ref.strip()
    if not ref:
        return None

    if re.match(r'^UC[A-Za-z0-9_-]{22}$', ref):
        return ref

    # Build candidate page URLs to try, in order
    candidates = []
    if ref.startswith('@'):
        candidates.append(f'https://www.youtube.com/{ref}')
    elif 'youtube.com' in ref or 'youtu.be' in ref:
        candidates.append(ref if ref.startswith('http') else f'https://{ref}')
    else:
        # Bare custom name - could be a legacy /c/ or /user/ URL
        candidates.append(f'https://www.youtube.com/c/{ref}')
        candidates.append(f'https://www.youtube.com/@{ref}')
        candidates.append(f'https://www.youtube.com/user/{ref}')

    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                      '(KHTML, like Gecko) Chrome/124.0 Safari/537.36',
        'Accept-Language': 'en-US,en;q=0.9',
    }

    # Channel pages embed "channelId":"UC..." in ytInitialData / meta tags,
    # and expose a canonical /channel/UC... link.
    patterns = [
        r'"channelId"\s*:\s*"(UC[A-Za-z0-9_-]{22})"',
        r'"channel_id"\s*:\s*"(UC[A-Za-z0-9_-]{22})"',
        r'youtube\.com/channel/(UC[A-Za-z0-9_-]{22})',
        r'<link rel="canonical" href="https://www\.youtube\.com/channel/(UC[A-Za-z0-9_-]{22})"',
    ]

    for url in candidates:
        html = None
        try:
            response = requests.get(url, headers=headers, timeout=15, allow_redirects=True)
            response.raise_for_status()
            # YouTube redirects to a consent page in some regions; that page
            # contains no channel data, so treat it as a failed fetch.
            if 'consent.youtube.com' not in response.url:
                html = response.text
        except requests.RequestException:
            pass

        # Fallback: fetch through a reader proxy when the consent wall (or a
        # network block) prevents reading the channel page directly.
        if html is None:
            try:
                proxy_response = requests.get(
                    f'https://r.jina.ai/{url}', timeout=20,
                    headers={'User-Agent': 'Mozilla/5.0'},
                )
                if proxy_response.status_code == 200:
                    html = proxy_response.text
            except requests.RequestException:
                pass

        if not html:
            continue

        for pattern in patterns:
            match = re.search(pattern, html)
            if match:
                return match.group(1)

        # Reader-proxy output is markdown and may only contain bare UC... ids;
        # the channel's own ID appears first (page header precedes video lists).
        bare = re.search(r'UC[A-Za-z0-9_-]{22}', html)
        if bare:
            return bare.group(0)

    return None


def fetch_channel_metadata_from_rss(channel_id):
    """
    Fetch channel metadata from YouTube RSS feed
    
    Returns dict with channel information or raises YouTubeChannelError
    """
    rss_url = get_rss_feed_url(channel_id)
    
    try:
        response = requests.get(rss_url, timeout=10)
        response.raise_for_status()
    except requests.RequestException as e:
        raise YouTubeChannelError(f"Failed to fetch RSS feed: {str(e)}")
    
    feed = feedparser.parse(response.content)
    
    if not feed or not feed.feed:
        raise YouTubeChannelError("Invalid RSS feed response")
    
    # Extract channel information from RSS feed
    channel_info = {
        'channel_id': channel_id,
        'channel_url': f'https://www.youtube.com/channel/{channel_id}',
        'channel_name': feed.feed.get('title', ''),
        'channel_description': feed.feed.get('description', ''),
        'channel_thumbnail_url': feed.feed.get('image', {}).get('href', ''),
    }
    
    # YouTube RSS feeds don't provide view counts, so we set defaults
    channel_info['video_count'] = len(feed.entries) if feed.entries else 0
    channel_info['view_count'] = 0
    
    return channel_info


def fetch_channel_metadata_from_api(channel_id, api_key=None):
    """
    Fetch channel metadata from YouTube Data API v3
    
    Returns dict with channel information or raises YouTubeChannelError
    """
    if not api_key:
        api_key = getattr(settings, 'YOUTUBE_API_KEY', None)
    
    if not api_key:
        raise YouTubeChannelError("YouTube API key not configured")
    
    # Try to get channel by ID first
    api_url = f'https://www.googleapis.com/youtube/v3/channels'
    params = {
        'part': 'snippet,statistics',
        'id': channel_id,
        'key': api_key
    }
    
    try:
        response = requests.get(api_url, params=params, timeout=10)
        response.raise_for_status()
        data = response.json()
    except requests.RequestException as e:
        raise YouTubeChannelError(f"Failed to fetch from YouTube API: {str(e)}")
    
    # If no results with channel_id, try with forHandle parameter (for @handles)
    if not data.get('items'):
        # Remove @ if present for forHandle parameter
        handle = channel_id.lstrip('@')
        params = {
            'part': 'snippet,statistics',
            'forHandle': handle,
            'key': api_key
        }
        
        try:
            response = requests.get(api_url, params=params, timeout=10)
            response.raise_for_status()
            data = response.json()
        except requests.RequestException as e:
            # If forHandle fails, try with forUsername parameter
            params = {
                'part': 'snippet,statistics',
                'forUsername': channel_id,
                'key': api_key
            }
            
            try:
                response = requests.get(api_url, params=params, timeout=10)
                response.raise_for_status()
                data = response.json()
            except requests.RequestException as e:
                raise YouTubeChannelError(f"Failed to fetch from YouTube API: {str(e)}")
    
    if not data.get('items'):
        raise YouTubeChannelError("Channel not found or inaccessible")
    
    channel_data = data['items'][0]
    snippet = channel_data.get('snippet', {})
    statistics = channel_data.get('statistics', {})
    
    # Get thumbnail URL (prefer high quality)
    thumbnails = snippet.get('thumbnails', {})
    thumbnail_url = thumbnails.get('high', {}).get('url', '') or \
                   thumbnails.get('medium', {}).get('url', '') or \
                   thumbnails.get('default', {}).get('url', '')
    
    channel_info = {
        'channel_id': channel_data.get('id', channel_id),
        'channel_url': f'https://www.youtube.com/channel/{channel_data.get("id", channel_id)}',
        'channel_name': snippet.get('title', ''),
        'channel_description': snippet.get('description', ''),
        'channel_thumbnail_url': thumbnail_url,
        'video_count': int(statistics.get('videoCount', 0)),
        'view_count': int(statistics.get('viewCount', 0)),
    }
    
    return channel_info


def validate_and_fetch_channel_metadata(url_or_id, use_api=True, api_key=None):
    """
    Validate YouTube channel URL/ID and fetch metadata
    
    Args:
        url_or_id: YouTube channel URL, channel ID, or handle
        use_api: Whether to try YouTube Data API first (fallback to RSS)
        api_key: Optional YouTube API key (will use settings if not provided)
    
    Returns:
        dict with channel information
    
    Raises:
        YouTubeChannelError: If URL/ID is invalid or channel cannot be fetched
    """
    # Extract channel ID from URL or return as-is if it's already an ID
    channel_id = extract_channel_id(url_or_id)
    if not channel_id:
        raise YouTubeChannelError("Invalid YouTube channel URL or ID format")
    
    # Check if this is a handle (starts with @) or if the original input was a handle URL
    is_handle = channel_id.startswith('@') or re.search(r'youtube\.com/@', url_or_id)
    
    # Try RSS first if use_api is False, or as fallback
    if not use_api:
        if is_handle:
            raise YouTubeChannelError("YouTube handles (@username) require the YouTube Data API. Please provide a channel ID (UC...) or configure a YouTube API key.")
        try:
            return fetch_channel_metadata_from_rss(channel_id)
        except YouTubeChannelError:
            raise YouTubeChannelError("Could not fetch channel metadata via RSS")
    
    # Try YouTube Data API first if available
    try:
        return fetch_channel_metadata_from_api(channel_id, api_key)
    except YouTubeChannelError as api_error:
        # Only fallback to RSS if this is not a handle (handles don't work with RSS)
        if is_handle:
            # Handles cannot be used with the RSS feed directly, but the public
            # channel page exposes the underlying UC... channel ID, which RSS
            # does support. Resolve the handle first, then use RSS.
            resolved_id = resolve_channel_id_from_page(channel_id)
            if resolved_id:
                try:
                    metadata = fetch_channel_metadata_from_rss(resolved_id)
                    metadata['channel_id'] = resolved_id
                    return metadata
                except YouTubeChannelError:
                    pass
            raise YouTubeChannelError(f"Could not fetch channel metadata for handle '{channel_id}'. YouTube handles require the YouTube Data API. Please configure a YouTube API key or use the channel ID instead.")
        
        # Fallback to RSS feed for channel IDs
        try:
            return fetch_channel_metadata_from_rss(channel_id)
        except YouTubeChannelError as rss_error:
            # Legacy /c/, /user/ names and custom URLs also fail with RSS;
            # try resolving them to a UC... ID via the public channel page.
            resolved_id = resolve_channel_id_from_page(url_or_id)
            if resolved_id and resolved_id != channel_id:
                try:
                    metadata = fetch_channel_metadata_from_rss(resolved_id)
                    metadata['channel_id'] = resolved_id
                    return metadata
                except YouTubeChannelError:
                    pass
            raise YouTubeChannelError(f"Could not fetch channel metadata. API error: {str(api_error)}. RSS error: {str(rss_error)}")


def extract_video_id(url_or_id):
    """
    Extract YouTube video ID from various URL formats or return as-is if it's already an ID
    
    Supported formats:
    - https://www.youtube.com/watch?v=VIDEO_ID
    - https://youtu.be/VIDEO_ID
    - https://www.youtube.com/embed/VIDEO_ID
    - https://www.youtube.com/v/VIDEO_ID
    - Direct video ID (e.g., dQw4w9WgXcQ)
    """
    url_or_id = url_or_id.strip()
    
    # If it's already a video ID (11 characters), return as-is
    if re.match(r'^[A-Za-z0-9_-]{11}$', url_or_id):
        return url_or_id
    
    # Standard watch URL
    watch_match = re.search(r'[?&]v=([A-Za-z0-9_-]{11})', url_or_id)
    if watch_match:
        return watch_match.group(1)
    
    # Short URL (youtu.be)
    short_match = re.search(r'youtu\.be/([A-Za-z0-9_-]{11})', url_or_id)
    if short_match:
        return short_match.group(1)
    
    # Embed URL
    embed_match = re.search(r'embed/([A-Za-z0-9_-]{11})', url_or_id)
    if embed_match:
        return embed_match.group(1)
    
    # v URL parameter
    v_match = re.search(r'/v/([A-Za-z0-9_-]{11})', url_or_id)
    if v_match:
        return v_match.group(1)
    
    return None


def fetch_video_metadata_from_oembed(video_id):
    """
    Fetch video metadata from YouTube oEmbed API
    
    Returns dict with video information or raises YouTubeVideoError
    """
    oembed_url = 'https://www.youtube.com/oembed'
    params = {
        'url': f'https://www.youtube.com/watch?v={video_id}',
        'format': 'json'
    }
    
    try:
        response = requests.get(oembed_url, params=params, timeout=10)
        response.raise_for_status()
        data = response.json()
    except requests.RequestException as e:
        raise YouTubeVideoError(f"Failed to fetch oEmbed data: {str(e)}")
    
    if not data:
        raise YouTubeVideoError("Invalid oEmbed response")
    
    video_info = {
        'video_id': video_id,
        'video_url': f'https://www.youtube.com/watch?v={video_id}',
        'title': data.get('title', ''),
        'author_name': data.get('author_name', ''),
        'thumbnail_url': data.get('thumbnail_url', ''),
        'duration': '',  # oEmbed doesn't provide duration
    }
    
    return video_info


def fetch_video_metadata_from_api(video_id, api_key=None):
    """
    Fetch video metadata from YouTube Data API v3
    
    Returns dict with video information or raises YouTubeVideoError
    """
    if not api_key:
        api_key = getattr(settings, 'YOUTUBE_API_KEY', None)
    
    if not api_key:
        raise YouTubeVideoError("YouTube API key not configured")
    
    api_url = 'https://www.googleapis.com/youtube/v3/videos'
    params = {
        'part': 'snippet,contentDetails,statistics',
        'id': video_id,
        'key': api_key
    }
    
    try:
        response = requests.get(api_url, params=params, timeout=10)
        response.raise_for_status()
        data = response.json()
    except requests.RequestException as e:
        raise YouTubeVideoError(f"Failed to fetch from YouTube API: {str(e)}")
    
    if not data.get('items'):
        raise YouTubeVideoError("Video not found or inaccessible")
    
    video_data = data['items'][0]
    snippet = video_data.get('snippet', {})
    content_details = video_data.get('contentDetails', {})
    
    # Parse duration from ISO 8601 format (PT10M30S -> 10:30)
    duration = content_details.get('duration', '')
    if duration:
        duration = parse_duration(duration)
    
    # Get thumbnail URL (prefer high quality)
    thumbnails = snippet.get('thumbnails', {})
    thumbnail_url = thumbnails.get('maxres', {}).get('url', '') or \
                   thumbnails.get('high', {}).get('url', '') or \
                   thumbnails.get('medium', {}).get('url', '') or \
                   thumbnails.get('default', {}).get('url', '')
    
    video_info = {
        'video_id': video_id,
        'video_url': f'https://www.youtube.com/watch?v={video_id}',
        'title': snippet.get('title', ''),
        'description': snippet.get('description', ''),
        'channel_name': snippet.get('channelTitle', ''),
        'thumbnail_url': thumbnail_url,
        'duration': duration,
    }
    
    return video_info


def parse_duration(iso_duration):
    """
    Parse YouTube ISO 8601 duration format to human-readable format
    
    Args:
        iso_duration: Duration in ISO 8601 format (e.g., PT10M30S)
    
    Returns:
        Human-readable duration string (e.g., "10:30")
    """
    import re
    
    # Extract hours, minutes, seconds
    match = re.match(r'PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?', iso_duration)
    if not match:
        return ''
    
    hours = int(match.group(1) or 0)
    minutes = int(match.group(2) or 0)
    seconds = int(match.group(3) or 0)
    
    # Format as HH:MM:SS or MM:SS
    if hours > 0:
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    else:
        return f"{minutes}:{seconds:02d}"


def validate_and_fetch_video_metadata(url_or_id, use_api=True, api_key=None):
    """
    Validate YouTube video URL/ID and fetch metadata
    
    Args:
        url_or_id: YouTube video URL or video ID
        use_api: Whether to try YouTube Data API first (fallback to oEmbed)
        api_key: Optional YouTube API key (will use settings if not provided)
    
    Returns:
        dict with video information
    
    Raises:
        YouTubeVideoError: If URL/ID is invalid or video cannot be fetched
    """
    # Extract video ID from URL or return as-is if it's already an ID
    video_id = extract_video_id(url_or_id)
    if not video_id:
        raise YouTubeVideoError("Invalid YouTube video URL or ID format")
    
    # Try oEmbed first if use_api is False, or as fallback
    if not use_api:
        try:
            return fetch_video_metadata_from_oembed(video_id)
        except YouTubeVideoError:
            raise YouTubeVideoError("Could not fetch video metadata via oEmbed")
    
    # Try YouTube Data API first if available
    try:
        return fetch_video_metadata_from_api(video_id, api_key)
    except YouTubeVideoError:
        # Fallback to oEmbed
        try:
            return fetch_video_metadata_from_oembed(video_id)
        except YouTubeVideoError as e:
            raise YouTubeVideoError(f"Could not fetch video metadata: {str(e)}")
