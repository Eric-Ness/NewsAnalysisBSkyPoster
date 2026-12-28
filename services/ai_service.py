"""
AI Service Module

This module handles AI operations using Google's Gemini API.
It provides functionality for content generation, article selection,
and assessing article similarity.
"""

from typing import Optional, List, Dict, Any, Callable
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
import json
import re
import time

import google.genai as genai
from google.genai import types
from atproto import models
from pydantic import BaseModel, Field

from config import settings
from utils.logger import get_logger
from utils.exceptions import AIServiceError, TweetGenerationError, ArticleSelectionError
from utils.helpers import is_domain_match, extract_base_domain

logger = get_logger(__name__)

# Sentinel returned by per-provider attempt helpers to mean "this attempt failed,
# try the next provider". A unique object so it can't be confused with any
# legitimate return value (including None, False, empty list, etc.).
_NO_RESULT = object()


def _is_transient_gemini_error(exc: Exception) -> bool:
    """Return True if the error is worth retrying on the same model.

    503 UNAVAILABLE and 429 RESOURCE_EXHAUSTED are transient capacity/load issues —
    a short backoff often clears them. Everything else (auth, invalid prompt, model
    deprecation, parse failure) is not retryable and should move to the next model
    immediately.
    """
    msg = str(exc)
    return "503" in msg or "UNAVAILABLE" in msg or "429" in msg or "RESOURCE_EXHAUSTED" in msg

@dataclass
class FeedPost:
    """Data class to store AT Protocol feed post content."""
    text: str
    url: Optional[str]
    title: Optional[str]
    timestamp: datetime


class SimilarityResult(Enum):
    """Enum for AI similarity check responses."""
    SIMILAR = "SIMILAR"
    DIFFERENT = "DIFFERENT"


class SelectedArticle(BaseModel):
    """Model for a selected article from AI article selection."""
    url: str = Field(description="The exact URL from the candidates list")
    title: str = Field(description="The exact title from the candidates list")


class SelectedVideo(BaseModel):
    """Model for a selected YouTube video from AI video selection."""
    url: str = Field(description="The exact YouTube URL from the candidates list")
    title: str = Field(description="The exact title from the candidates list")


class TweetResponse(BaseModel):
    """Model for AI-generated tweet/post content."""
    tweet_text: str = Field(description="Factual social media post under 260 chars")
    hashtag: str = Field(description="One relevant hashtag without # symbol")
    summary: str = Field(description="One sentence summary of the article")


class AIService:
    """Service for AI operations with Google's Gemini API.

    This service can be instantiated with custom configuration for dependency injection,
    or use default values from settings for backward compatibility.
    """

    def __init__(
        self,
        api_key: Optional[str] = None,
        model_preferences: Optional[List[str]] = None
    ):
        """Initialize the AI service with the Gemini API.

        Args:
            api_key: Google AI API key. Defaults to settings.GOOGLE_AI_API_KEY.
            model_preferences: List of preferred model names in priority order.
                              Defaults to settings.DEFAULT_AI_MODELS.

        Raises:
            ValueError: If API key is missing or no models are available.
            AIServiceError: If initialization fails.
        """
        # Use provided values or fall back to settings
        api_key = api_key if api_key is not None else settings.GOOGLE_AI_API_KEY
        model_preferences = model_preferences if model_preferences is not None else settings.DEFAULT_AI_MODELS

        if not api_key:
            raise ValueError("Missing required GOOGLE_AI_API_KEY")

        # Create the genai client
        self.client = genai.Client(api_key=api_key)

        # Resolve the Gemini fallback chain — every preferred model that's available, in order
        try:
            models_list = self.client.models.list()
            available_models = [m.name for m in models_list]

            gemini_models: List[str] = []
            for preferred in model_preferences:
                for available in available_models:
                    if preferred in available and available not in gemini_models:
                        gemini_models.append(available)
                        break

            if not gemini_models and available_models:
                # No preferred models available — fall back to first available so the service still functions
                gemini_models = [available_models[0]]

            if not gemini_models:
                raise ValueError("No Gemini models available")

            self._gemini_models: List[str] = gemini_models
            self.model_name = gemini_models[0]  # Legacy attribute, kept for backward compatibility
            logger.info(f"Gemini fallback chain: {gemini_models}")

        except AIServiceError:
            raise
        except Exception as e:
            logger.error(f"Error initializing Gemini AI: {e}")
            raise AIServiceError(f"Failed to initialize AI service: {e}") from e

        # Optional Arli AI (OpenAI-compatible) fallback provider
        self._arli_client: Optional[Any] = None
        self._arli_model: Optional[str] = None
        if settings.ARLI_API_KEY:
            try:
                from openai import OpenAI
                self._arli_client = OpenAI(
                    base_url=settings.ARLI_BASE_URL,
                    api_key=settings.ARLI_API_KEY,
                )
                self._arli_model = settings.ARLI_MODEL
                logger.info(f"Arli AI fallback configured: {settings.ARLI_MODEL}")
            except Exception as e:
                logger.warning(f"Failed to configure Arli AI fallback (continuing without it): {e}")
                self._arli_client = None

        # Resolve primary provider — controls the order of the fallback chain.
        # Valid values: "gemini" (default), "arli". Unknown values fall back to "gemini".
        primary = settings.AI_PRIMARY_PROVIDER
        if primary not in ("gemini", "arli"):
            logger.warning(
                f"Unknown AI_PRIMARY_PROVIDER={primary!r}, defaulting to 'gemini'. "
                "Valid values: 'gemini', 'arli'."
            )
            primary = "gemini"
        self._primary_provider = primary
        logger.info(f"AI primary provider: {self._primary_provider}")

    def _try_with_fallback(
        self,
        operation_label: str,
        gemini_fn: Callable[[str], Any],
        arli_fn: Optional[Callable[[], Any]] = None,
        force_gemini_first: bool = False,
    ) -> Any:
        """Try each provider in the configured fallback chain. Ordering depends on
        AI_PRIMARY_PROVIDER: when "arli", Arli runs first then Gemini models; when
        "gemini" (default), Gemini models run first then Arli.

        If force_gemini_first is True, the Gemini chain runs first regardless of the
        AI_PRIMARY_PROVIDER setting (Arli still acts as the final safety net). Use this
        for call sites where Arli is known to perform poorly — for example, article
        selection, where the large structured output reliably truncates on Mistral.

        Raises the last exception if all providers fail.
        """
        last_exc: Optional[Exception] = None

        def _try_arli() -> Any:
            nonlocal last_exc
            if not (arli_fn and self._arli_client):
                return _NO_RESULT
            try:
                logger.info(f"{operation_label}: trying Arli AI")
                result = arli_fn()
                logger.info(f"{operation_label}: succeeded via Arli AI")
                return result
            except Exception as e:
                last_exc = e
                logger.warning(
                    f"{operation_label}: Arli AI failed "
                    f"({type(e).__name__}: {str(e)[:140]})"
                )
                return _NO_RESULT

        def _try_gemini_chain() -> Any:
            nonlocal last_exc
            max_attempts = max(1, settings.GEMINI_MAX_ATTEMPTS_PER_MODEL)
            for model_name in self._gemini_models:
                for attempt in range(1, max_attempts + 1):
                    try:
                        return gemini_fn(model_name)
                    except Exception as e:
                        last_exc = e
                        is_transient = _is_transient_gemini_error(e)
                        more_attempts = attempt < max_attempts
                        if more_attempts and is_transient:
                            logger.info(
                                f"{operation_label}: Gemini {model_name} attempt {attempt} "
                                f"hit transient error, retrying in "
                                f"{settings.GEMINI_RETRY_BACKOFF_SEC:.1f}s"
                            )
                            time.sleep(settings.GEMINI_RETRY_BACKOFF_SEC)
                            continue
                        logger.warning(
                            f"{operation_label}: Gemini {model_name} failed "
                            f"({type(e).__name__}: {str(e)[:140]})"
                        )
                        break  # non-retryable or out of attempts — move to next model
            return _NO_RESULT

        # Order the chain based on the configured primary provider, unless the call
        # site has explicitly requested Gemini-first (force_gemini_first=True).
        if not force_gemini_first and self._primary_provider == "arli":
            attempts = (_try_arli, _try_gemini_chain)
        else:
            attempts = (_try_gemini_chain, _try_arli)

        for attempt in attempts:
            result = attempt()
            if result is not _NO_RESULT:
                return result

        if last_exc:
            raise last_exc
        raise AIServiceError(f"{operation_label}: no providers available")

    def _gemini_config(self, **kwargs: Any) -> "types.GenerateContentConfig":
        """Build a GenerateContentConfig with the configured thinking budget applied.

        Centralizes thinking_config so call sites don't have to remember to set it.
        Settings GEMINI_THINKING_BUDGET=-1 keeps Google's default behavior (full thinking).
        """
        budget = settings.GEMINI_THINKING_BUDGET
        if budget != -1:
            kwargs["thinking_config"] = types.ThinkingConfig(thinking_budget=budget)
        return types.GenerateContentConfig(**kwargs)

    def _arli_chat_json(self, prompt: str, parse_fn: Callable[[Any], Any]) -> Any:
        """Call Arli AI (OpenAI-compatible) requesting JSON output, then apply parse_fn.

        Strips any markdown fences the model may emit before json.loads.
        """
        assert self._arli_client is not None and self._arli_model is not None
        resp = self._arli_client.chat.completions.create(
            model=self._arli_model,
            messages=[
                {"role": "system", "content": "Respond with valid JSON only. No markdown fences, no commentary, no prose outside the JSON object."},
                {"role": "user", "content": prompt},
            ],
            response_format={"type": "json_object"},
            max_tokens=settings.ARLI_MAX_TOKENS,
        )
        text = (resp.choices[0].message.content or "").strip()
        # Strip markdown fences if the model added them despite the system instruction
        text = re.sub(r'^```(?:json)?\s*|\s*```$', '', text, flags=re.MULTILINE).strip()
        data = json.loads(text)
        return parse_fn(data)
    
    def check_content_similarity(self, article_title: str, article_text: str, recent_posts: List[FeedPost]) -> bool:
        """
        Checks if an article is too similar to recently posted content.
        Uses a tiered approach: first basic title comparison, then AI similarity check if needed.
        
        Args:
            article_title: Title of the candidate article
            article_text: Text content of the candidate article
            recent_posts: List of recent posts to compare against
            
        Returns:
            bool: True if content is similar to recent posts, False otherwise
        """
        try:
            # Optimize: Reduce number of posts to compare against
            posts_to_check = recent_posts[:settings.SIMILARITY_CHECK_POSTS_LIMIT]
            
            # Add basic keyword matching as a pre-filter
            # Extract important keywords from title (simple approach)
            title_words = set(re.sub(r'[^\w\s]', '', article_title.lower()).split())
            title_words = {w for w in title_words if len(w) > settings.MIN_KEYWORD_LENGTH}  # Only keep meaningful words
            
            # Check for basic title similarity first (cheaper than AI check)
            for post in posts_to_check:
                if not post.title:
                    continue
                    
                post_title_words = set(re.sub(r'[^\w\s]', '', post.title.lower()).split())
                post_title_words = {w for w in post_title_words if len(w) > settings.MIN_KEYWORD_LENGTH}
                
                # If more than 50% of important words match, likely similar content
                if title_words and post_title_words:
                    word_overlap = len(title_words.intersection(post_title_words))
                    similarity_ratio = word_overlap / min(len(title_words), len(post_title_words))
                    
                    if similarity_ratio > settings.TITLE_SIMILARITY_THRESHOLD:
                        logger.info(f"Title keyword similarity detected ({similarity_ratio:.2f}): '{article_title[:50]}...'")
                        return True
            
            # Only use AI for borderline cases
            # Prepare content for AI comparison, using less text
            recent_content = "\n".join([
                f"Title: {post.title}"  # Just use titles for comparison
                for post in posts_to_check
                if post.title
            ])
            
            # Simplified prompt with fewer tokens
            prompt = f"""Compare this new article with recent posts. Are they about the same news event?

New Article:
Title: {article_title}
Text: {article_text[:settings.AI_COMPARISON_TEXT_LENGTH]}...

Recent Post Titles:
{recent_content}
"""

            # Multi-provider fallback: try each Gemini model, then Arli AI
            def _gemini_call(model_name: str) -> bool:
                config = self._gemini_config(
                    response_mime_type='text/x.enum',
                    response_schema=SimilarityResult,
                )
                response = self.client.models.generate_content(
                    model=model_name, contents=prompt, config=config
                )
                if response.text is None:
                    raise ValueError("Empty Gemini response for similarity check")
                return response.text.strip() == "SIMILAR"

            def _arli_call() -> bool:
                return self._arli_chat_json(
                    prompt + '\n\nReply with ONLY one of: {"verdict": "SIMILAR"} or {"verdict": "DIFFERENT"}',
                    lambda d: str(d.get("verdict", "")).strip().upper() == "SIMILAR"
                )

            try:
                result = self._try_with_fallback("AI similarity check", _gemini_call, _arli_call)
                logger.info(f"AI similarity check for '{article_title[:30]}...': {'SIMILAR' if result else 'DIFFERENT'}")
                return result
            except Exception as e:
                logger.error(f"Error in AI similarity check, defaulting to not similar: {e}")
                return False

        except AIServiceError:
            raise
        except Exception as e:
            logger.error(f"Error checking content similarity: {e}")
            return False
    
    def select_news_articles(self, candidates: List[Dict[str, Any]], recent_posts: List[FeedPost], max_count: int = 3) -> List[Dict[str, Any]]:
        """
        Selects multiple newsworthy articles from a list of candidates in order of priority.

        Args:
            candidates: A list of candidate articles with URL, Title, and News_Feed_ID.
            recent_posts: A list of recent feed posts.
            max_count: Maximum number of articles to select.

        Returns:
            List[Dict]: The selected articles in priority order, empty list if no articles selected.
        """
        try:
            # Pre-filter: Remove blocked domains and PR-style content before AI selection
            # This ensures these are never selected regardless of AI behavior
            def is_blocked_url(url: str) -> bool:
                # Check .gov and .mil TLDs using proper domain extraction
                domain = extract_base_domain(url)
                if domain and (domain.endswith('.gov') or domain.endswith('.mil')):
                    return True
                # Check explicit blocklist with secure domain matching
                return is_domain_match(url, settings.BLOCKED_DOMAINS)

            def is_pr_title(title: str) -> bool:
                """Check if title matches PR/corporate statement patterns."""
                title_lower = title.lower()
                for pattern in settings.PR_TITLE_PATTERNS:
                    if re.search(pattern, title_lower):
                        return True
                return False

            # Filter blocked domains
            filtered_candidates = [c for c in candidates if not is_blocked_url(c.get('URL', ''))]
            domain_blocked = len(candidates) - len(filtered_candidates)

            # Filter PR-style titles
            filtered_candidates = [c for c in filtered_candidates if not is_pr_title(c.get('Title', ''))]
            title_blocked = (len(candidates) - domain_blocked) - len(filtered_candidates)

            if domain_blocked > 0 or title_blocked > 0:
                logger.info(f"Filtered out {domain_blocked} blocked domains, {title_blocked} PR-style titles")

            # Prioritize breaking news (Source_Count > 1) while maintaining variety
            import random

            # Separate breaking news from regular articles
            breaking_news = [c for c in filtered_candidates if c.get('Source_Count', 1) > 1]
            regular_news = [c for c in filtered_candidates if c.get('Source_Count', 1) <= 1]

            # Sort breaking news by Source_Count descending (highest priority first)
            breaking_news.sort(key=lambda x: x.get('Source_Count', 1), reverse=True)

            # Cap breaking news at 50% of slots to ensure variety
            breaking_limit = min(len(breaking_news), settings.CANDIDATE_SELECTION_LIMIT // 2)
            selected_breaking = breaking_news[:breaking_limit]

            # Randomize regular news and fill remaining slots
            random.shuffle(regular_news)
            remaining_slots = settings.CANDIDATE_SELECTION_LIMIT - len(selected_breaking)
            selected_regular = regular_news[:remaining_slots]

            # Combine: breaking news first, then regular
            candidate_list = selected_breaking + selected_regular

            if len(selected_breaking) > 0:
                logger.info(f"Breaking news prioritization: {len(selected_breaking)} breaking, {len(selected_regular)} regular candidates")

            # Generate a string of recent post titles
            recent_titles = "\n".join([
                f"- {post.title}" for post in recent_posts if post.title
            ])

            # Generate a string of candidate titles with source counts
            # Format: [Sources: N] Title (URL)
            candidate_titles = "\n".join([
                f"- [Sources: {item.get('Source_Count', 1)}] {item['Title']} ({item['URL']})"
                for item in candidate_list
            ])

            # Create a prompt for selecting multiple newsworthy articles
            # Note: Religious sites, fake news, .gov/.mil are pre-filtered by code
            prompt = f"""You are a news editor selecting stories for a general audience. Select the {max_count} most newsworthy articles.

SELECTION CRITERIA (in priority order):
1. BREAKING/TRENDING: Stories with higher source counts (shown as [Sources: N]) indicate more outlets are covering it - these are likely breaking news or major stories. STRONGLY PREFER stories with Source counts > 1.
2. IMPACT: Choose stories with significant public interest or real-world consequences
3. CREDIBILITY: Select factual reporting, not opinion, speculation, or pseudo-science
4. DIVERSITY: Pick stories covering different topics, not multiple articles about the same event

MUST AVOID:
- Corporate press releases, product announcements, or company earnings reports (these are PR, not news)
- Stories that are essentially advertisements for a company's products, services, or achievements
- Video game launches, platform reveals (PS5/Xbox/Switch 2 versions), DLC or season-pass drops, vendor showcases (Xbox Games Showcase, etc.), or gameplay trailers — these are PR-shaped industry coverage, not news
- Celebrity gossip, sports scores, or entertainment news (unless major cultural impact)
- Financial product promotions (loans, mortgages, credit cards)
- Sales events or deal roundups (unless truly newsworthy like major economic events)
- Obituaries (unless major public figures with societal impact)
- Articles too similar to the recent posts listed below
- No horiscopes, astrology, or pseudoscience

Recent posts:
{recent_titles}

Candidates (format: [Sources: count] Title (URL)):
{candidate_titles}"""

            try:
                # Multi-provider fallback for article selection
                def _gemini_call(model_name: str):
                    config = self._gemini_config(
                        response_mime_type='application/json',
                        response_schema=list[SelectedArticle],
                    )
                    response = self.client.models.generate_content(
                        model=model_name, contents=prompt, config=config
                    )
                    if response.parsed is None:
                        raise ValueError("Empty Gemini parsed response for article selection")
                    return response.parsed

                def _arli_call():
                    return self._arli_chat_json(
                        prompt + f'\n\nReply with JSON: {{"selected": [{{"url": "...", "title": "..."}}, ...]}} — choose exactly {max_count} items from the candidates.',
                        lambda d: [
                            SelectedArticle(url=str(item.get("url", "")), title=str(item.get("title", "")))
                            for item in (d.get("selected") or [])
                            if item.get("url") and item.get("title")
                        ]
                    )

                # Article selection has a large structured output (~30 URL+title pairs)
                # that Mistral truncates reliably. Pin to Gemini-first regardless of
                # AI_PRIMARY_PROVIDER; Arli is still tried as a final safety net.
                parsed_articles = self._try_with_fallback(
                    "AI article selection", _gemini_call, _arli_call, force_gemini_first=True
                )

                # Extract ranked articles from structured response
                selected_articles = []
                for article in parsed_articles:
                    url = article.url.strip()
                    title = article.title.strip()
                    selected_item = next(
                        (item for item in candidate_list if item['URL'] == url),
                        None
                    )
                    if selected_item:
                        selected_articles.append({
                            'URL': url,
                            'Title': title,
                            'News_Feed_ID': selected_item['News_Feed_ID']
                        })

                if selected_articles:
                    return selected_articles[:max_count]

            except ArticleSelectionError:
                raise
            except Exception as e:
                logger.error(f"Error parsing AI response for article selection: {e}")

            # Fallback: use top candidates if AI selection fails
            logger.warning("Falling back to direct candidate selection")
            return [
                {
                    'URL': item['URL'],
                    'Title': item['Title'],
                    'News_Feed_ID': item['News_Feed_ID']
                }
                for item in candidate_list[:max_count]
            ]

        except ArticleSelectionError:
            raise
        except Exception as e:
            logger.error(f"Error selecting news articles: {e}")
            # Return a few random candidates as fallback
            if candidates and len(candidates) > 0:
                logger.warning("Using random candidates due to error")
                return [
                    {
                        'URL': item['URL'],
                        'Title': item['Title'],
                        'News_Feed_ID': item['News_Feed_ID']
                    }
                    for item in candidates[:max_count]
                ]
            return []
    
    def select_news_article(self, candidates: List[Dict[str, Any]], recent_posts: List[FeedPost]) -> Optional[Dict[str, Any]]:
        """
        Selects the most newsworthy article from a list of candidates.

        Args:
            candidates: A list of candidate articles with URL, Title, and News_Feed_ID.
            recent_posts: A list of recent feed posts.

        Returns:
            Optional[Dict]: The selected article, or None if no article is selected.
        """
        articles = self.select_news_articles(candidates, recent_posts, max_count=1)
        return articles[0] if articles else None
    
    def select_youtube_videos(
        self,
        candidates: List[Dict[str, Any]],
        recent_posts: List[FeedPost],
        max_count: int = 5
    ) -> List[Dict[str, Any]]:
        """
        Selects the most newsworthy YouTube videos from a list of candidates.

        Args:
            candidates: List of video candidate dicts with YouTube_Video_ID, Title, Description,
                       View_Count, Like_Count, Comment_Count, Duration_Seconds, Channel_Name, url.
            recent_posts: Recent feed posts to avoid topic duplication.
            max_count: Maximum number of videos to select.

        Returns:
            List[Dict]: Selected videos in priority order, empty list if none selected.
        """
        try:
            import random

            # Format engagement numbers for readability
            def format_count(n: int) -> str:
                if n >= 1_000_000:
                    return f"{n / 1_000_000:.1f}M"
                elif n >= 1_000:
                    return f"{n / 1_000:.1f}K"
                return str(n)

            def format_duration(seconds: int) -> str:
                if seconds >= 3600:
                    return f"{seconds // 3600}h{(seconds % 3600) // 60}m"
                return f"{seconds // 60}min"

            # Randomize to avoid always picking the same top-engagement videos
            candidate_list = list(candidates)
            # Keep top engagement videos first, then shuffle the rest
            top_count = min(len(candidate_list) // 3, settings.YOUTUBE_CANDIDATE_SELECTION_LIMIT // 2)
            top_candidates = candidate_list[:top_count]
            rest_candidates = candidate_list[top_count:]
            random.shuffle(rest_candidates)
            candidate_list = (top_candidates + rest_candidates)[:settings.YOUTUBE_CANDIDATE_SELECTION_LIMIT]

            # Generate recent post titles for dedup
            recent_titles = "\n".join([
                f"- {post.title}" for post in recent_posts if post.title
            ])

            # Format candidates with engagement metrics and source tier
            candidate_entries = "\n".join([
                f"- [Tier {item.get('Tier', 2)}] "
                f"[Views: {format_count(item.get('View_Count', 0))} | "
                f"Likes: {format_count(item.get('Like_Count', 0))} | "
                f"Comments: {format_count(item.get('Comment_Count', 0))} | "
                f"{format_duration(item.get('Duration_Seconds', 0))}] "
                f"\"{item['Title']}\" by {item.get('Channel_Name', 'Unknown')} ({item['url']})"
                for item in candidate_list
            ])

            prompt = f"""You are a senior news editor in the tradition of Edward R. Murrow — committed to factual, objective, straight-news reporting. Select the {max_count} most newsworthy videos for a general English-speaking audience.

EDITORIAL STANDARD:
- Factual reporting only: hard news about events, developments, and their consequences
- Objective and impartial: no partisan lean, no advocacy, no taking sides
- Single news items preferred: one clearly defined story, not a multi-topic show segment
- Duration sweet spot: 1-5 minute focused reports are ideal; long panel discussions or full shows are not

SELECTION CRITERIA (in priority order):
1. SOURCE QUALITY: Strongly prefer Tier 1 (wire services, public broadcasters) and Tier 2 (major mainstream). Tier 3 sources are opinion-heavy — pick them only for truly breaking news that Tier 1/2 sources haven't covered.
2. NEWSWORTHINESS: Breaking news, major developments, or stories with real-world consequences
3. STRAIGHT NEWS: Factual reporting with clear who/what/where/when — not opinion, analysis shows, or commentary
4. ENGLISH LANGUAGE: Only select videos that are clearly in English (English title, English-language channel)
5. ENGAGEMENT: Higher view counts and likes suggest broader public interest
6. DIVERSITY: Cover different topics — do not select multiple videos about the same event
7. RECENCY: Prefer more recent videos when newsworthiness is comparable

MUST AVOID:
- Opinion, commentary, editorial, or analysis programs (even from reputable channels)
- Partisan or advocacy content from any political perspective
- Talk shows, panel discussions, debate formats, or interview-heavy segments
- Celebrity gossip, sports highlights, or entertainment content
- Promotional, sponsored, or corporate content
- Clickbait, sensationalized, or emotionally manipulative titles
- Non-English language content
- Compilation, recap, or highlight reel videos
- Videos too similar to the recent posts listed below

Recent posts (avoid similar topics):
{recent_titles}

Candidate videos (format: [engagement metrics] "Title" by Channel (URL)):
{candidate_entries}"""

            try:
                # Multi-provider fallback for YouTube video selection
                def _gemini_call(model_name: str):
                    config = self._gemini_config(
                        response_mime_type='application/json',
                        response_schema=list[SelectedVideo],
                    )
                    response = self.client.models.generate_content(
                        model=model_name, contents=prompt, config=config
                    )
                    if response.parsed is None:
                        raise ValueError("Empty Gemini parsed response for video selection")
                    return response.parsed

                def _arli_call():
                    return self._arli_chat_json(
                        prompt + f'\n\nReply with JSON: {{"selected": [{{"url": "...", "title": "..."}}, ...]}} — choose exactly {max_count} items from the candidates.',
                        lambda d: [
                            SelectedVideo(url=str(item.get("url", "")), title=str(item.get("title", "")))
                            for item in (d.get("selected") or [])
                            if item.get("url") and item.get("title")
                        ]
                    )

                # Same reasoning as article selection: large structured output
                # truncates on Mistral, so pin to Gemini-first regardless of primary.
                parsed_videos = self._try_with_fallback(
                    "AI YouTube video selection", _gemini_call, _arli_call, force_gemini_first=True
                )

                selected_videos = []
                for video in parsed_videos:
                    url = video.url.strip()
                    title = video.title.strip()
                    selected_item = next(
                        (item for item in candidate_list if item['url'] == url),
                        None
                    )
                    if selected_item:
                        selected_videos.append(selected_item)

                if selected_videos:
                    return selected_videos[:max_count]

            except ArticleSelectionError:
                raise
            except Exception as e:
                logger.error(f"Error parsing AI response for YouTube video selection: {e}")

            # Fallback: use top candidates if AI selection fails
            logger.warning("Falling back to direct YouTube candidate selection")
            return candidate_list[:max_count]

        except ArticleSelectionError:
            raise
        except Exception as e:
            logger.error(f"Error selecting YouTube videos: {e}")
            return candidates[:max_count] if candidates else []

    def generate_tweet(self, article_text: str, article_title: str, article_url: str,
                       content_type: str = "article", channel_name: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """
        Generate a tweet-like post for an article using AI, including hashtags and facets.
        
        Args:
            article_text: The full text of the article
            article_title: The title of the article
            article_url: The URL of the article
            
        Returns:
            Optional[Dict]: Dictionary with tweet text, summary, and facets for hashtag formatting
        """
        try:
            # Limit article text to reduce token usage
            truncated_text = article_text[:settings.ARTICLE_TEXT_TRUNCATE_LENGTH] if article_text else ""

            if content_type == "youtube_video":
                content_label = "news video"
                channel_info = f"\nChannel: {channel_name}" if channel_name else ""
                prompt = f"""Write an ORIGINAL social media post about the news story described below. Use the title and description only as source material — do NOT copy or closely paraphrase them.

Video Title: {article_title}{channel_info}
Video URL: {article_url}
Video Description: {truncated_text}

Requirements:
1. Write your OWN sentence(s) that convey the key facts — do not reuse the title or description wording
2. Be factual and objective - no editorializing or opinions
3. Include the most important information only (who, what, where, when)
4. Keep it under {settings.TWEET_CHARACTER_LIMIT} characters (excluding hashtags)
5. Use neutral, straightforward language
6. Add ONE relevant hashtag that best represents the subject or category
7. Do NOT mention that this is a video or use words like "watch" or "video" - just report the news"""
            else:
                prompt = f"""Create a brief, informative social media post for the following news article.

Article Title: {article_title}
Article URL: {article_url}
Article Content: {truncated_text}

Requirements:
1. Be factual and objective - no editorializing or opinions
2. Include the most important information only (who, what, where, when)
3. Keep it under {settings.TWEET_CHARACTER_LIMIT} characters (excluding hashtags)
4. Use neutral, straightforward language
5. Add ONE relevant hashtag that best represents the subject or category"""

            # Multi-provider fallback for tweet generation
            def _gemini_call(model_name: str):
                config = self._gemini_config(
                    response_mime_type='application/json',
                    response_schema=TweetResponse,
                )
                response = self.client.models.generate_content(
                    model=model_name, contents=prompt, config=config
                )
                if response.parsed is None:
                    raise ValueError("Empty Gemini parsed response for tweet generation")
                return response.parsed

            def _arli_call():
                return self._arli_chat_json(
                    prompt + '\n\nReply with JSON: {"tweet_text": "...", "hashtag": "OneWordTag", "summary": "..."}',
                    lambda d: TweetResponse(
                        tweet_text=str(d.get("tweet_text", "")).strip(),
                        hashtag=str(d.get("hashtag", "")).strip(),
                        summary=str(d.get("summary", "")).strip(),
                    )
                )

            try:
                parsed = self._try_with_fallback("tweet generation", _gemini_call, _arli_call)
            except Exception as e:
                logger.error(f"Tweet generation failed across all providers: {e}")
                return None

            tweet_text = parsed.tweet_text
            generated_hashtag = parsed.hashtag
            summary_text = parsed.summary

            # Remove # if it was included
            if generated_hashtag.startswith('#'):
                generated_hashtag = generated_hashtag[1:]

            # If no hashtag was found or it's invalid, use a fallback
            if not generated_hashtag or not re.match(r'^\w+$', generated_hashtag):
                keywords = ["Update", "Breaking", "Latest", "Report"]
                import random
                generated_hashtag = random.choice(keywords)

            # Add hashtags with proper spacing
            final_tweet = f"{tweet_text} #{generated_hashtag} #News"
            
            # Create facets for both hashtags. AT Protocol indexes facets by UTF-8
            # byte offset, not character, so accents, curly quotes and emoji count extra.
            facets = []
            
            # Facet for the generated hashtag
            generated_hashtag_start = len(tweet_text.encode('utf-8')) + 1  # +1 for the space before hashtag
            generated_hashtag_end = generated_hashtag_start + len(generated_hashtag.encode('utf-8')) + 1  # +1 for the # symbol
            
            facets.append(
                models.AppBskyRichtextFacet.Main(
                    features=[
                        models.AppBskyRichtextFacet.Tag(
                            tag=generated_hashtag
                        )
                    ],
                    index=models.AppBskyRichtextFacet.ByteSlice(
                        byteStart=generated_hashtag_start,
                        byteEnd=generated_hashtag_end
                    )
                )
            )
            
            # Facet for the "#News" hashtag
            news_hashtag_start = generated_hashtag_end + 1  # +1 for the space between hashtags
            news_hashtag_end = news_hashtag_start + 5  # Length of "#News"
            
            facets.append(
                models.AppBskyRichtextFacet.Main(
                    features=[
                        models.AppBskyRichtextFacet.Tag(
                            tag="News"
                        )
                    ],
                    index=models.AppBskyRichtextFacet.ByteSlice(
                        byteStart=news_hashtag_start,
                        byteEnd=news_hashtag_end
                    )
                )
            )
            
            return {
                'tweet_text': final_tweet,
                'summary': summary_text,
                'facets': facets
            }
                
        except TweetGenerationError:
            raise
        except Exception as e:
            logger.error(f"Error generating tweet: {e}")
            return None