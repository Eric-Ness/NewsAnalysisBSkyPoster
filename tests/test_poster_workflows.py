"""Workflow and entry point tests for main.py and youtube_poster.py."""

import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

import pandas as pd
import pytest

import main
import youtube_poster
from config import settings
from services.article_service import ArticleContent
from utils.exceptions import (
    AIServiceError, ArticleError, DatabaseError, NewsPosterError, SocialMediaError,
)

GOOGLE_URL = "https://news.google.com/rss/articles/abc"
APP_ERRORS = [AIServiceError, ArticleError, SocialMediaError, DatabaseError, NewsPosterError, RuntimeError]


def article(number, url=None):
    return {"URL": url or f"https://example.com/{number}", "Title": f"Story {number}",
            "News_Feed_ID": number}


@pytest.fixture
def news(monkeypatch):
    """A NewsPoster whose services all succeed; tests break one step at a time."""
    db = MagicMock()
    db.get_news_feed.return_value = pd.DataFrame([article(1), article(2)])
    db.get_daily_metrics.return_value = None
    monkeypatch.setattr(main, "db", db)

    articles, ai, social, twitter = MagicMock(), MagicMock(), MagicMock(), MagicMock()
    articles.is_url_in_history.return_value = False
    articles.fetch_article.side_effect = lambda url, feed_id: ArticleContent(
        url=url, title=f"Story {feed_id}", text="body", summary="", top_image=None, news_feed_id=feed_id)
    ai.select_news_articles.return_value = [article(1), article(2)]
    ai.check_content_similarity.return_value = False
    ai.generate_tweet.return_value = {"tweet_text": "Post", "facets": ["facet"]}
    social.get_recent_posts.return_value = ["bsky post"]
    social.post_to_social.return_value = (True, 10)
    social.get_profile_metrics.return_value = {
        "follower_count": 5, "following_count": 6, "total_posts_count": 7}
    twitter.get_recent_tweets.return_value = ["tweet"]
    twitter.post_tweet.return_value = (True, 20)
    poster = main.NewsPoster(articles, ai, social, twitter, validate=False)
    return SimpleNamespace(poster=poster, db=db, articles=articles, ai=ai, social=social, twitter=twitter)


class TestNewsWorkflow:
    def test_posts_first_article_to_every_platform(self, news):
        assert news.poster.run(platforms=["BlueSky", "Twitter"]) is True

        assert news.ai.select_news_articles.call_args.args[1] == ["bsky post", "tweet"]
        news.social.post_to_social.assert_called_once_with(
            "Post", "https://example.com/1", "Story 1", None, ["facet"], news_feed_id=1)
        news.twitter.post_tweet.assert_called_once()
        assert [c.kwargs["platform"] for c in news.db.update_news_feed.call_args_list] == ["bluesky", "twitter"]
        news.articles._add_url_to_history.assert_called_once_with("https://example.com/1")
        news.db.increment_stories_posted.assert_called_once()

    def test_test_mode_posts_nothing(self, news):
        assert news.poster.run(test_mode=True, platforms=["bluesky", "twitter"]) is True
        news.social.post_to_social.assert_not_called()
        news.twitter.post_tweet.assert_not_called()
        news.db.update_news_feed.assert_not_called()
        news.articles._add_url_to_history.assert_not_called()

    def test_one_platform_failing_still_records_the_post(self, news):
        news.social.post_to_social.return_value = (False, None)
        news.twitter.post_tweet.return_value = (True, None)
        assert news.poster.run(platforms=["bluesky", "twitter"]) is True
        news.articles._add_url_to_history.assert_called_once()
        news.db.increment_stories_posted.assert_not_called()

    def test_failed_posts_are_not_added_to_history(self, news):
        news.social.post_to_social.return_value = (False, None)
        news.twitter.post_tweet.return_value = (False, None)
        assert news.poster.run(platforms=["bluesky", "twitter"]) is False
        assert news.social.post_to_social.call_count == 2
        news.articles._add_url_to_history.assert_not_called()

    @pytest.mark.parametrize("break_first", [
        lambda n: setattr(n.articles.is_url_in_history, "side_effect", [True, False]),
        lambda n: setattr(n.ai.check_content_similarity, "side_effect", [True, False]),
        lambda n: setattr(n.ai.generate_tweet, "side_effect", [None, {"tweet_text": "Post"}]),
        lambda n: setattr(n.articles.fetch_article, "side_effect", [
            None, ArticleContent("https://example.com/2", "Story 2", "body", "", "img", 2)]),
    ], ids=["in history", "too similar", "no post text", "fetch failed"])
    def test_unusable_article_is_skipped_for_the_next(self, news, break_first):
        break_first(news)
        assert news.poster.run(platforms=["bluesky"]) is True
        news.social.post_to_social.assert_called_once()
        assert news.social.post_to_social.call_args.kwargs["news_feed_id"] == 2
        news.db.increment_stories_skipped.assert_called_once()

    @pytest.mark.parametrize("resolved", [
        f"https://{settings.BLOCKED_DOMAINS[0]}/story",
        "https://www.nasa.gov/story",
        f"https://{settings.PAYWALL_DOMAINS[0]}/story",
    ])
    def test_google_link_resolving_to_a_banned_site_is_skipped(self, news, resolved):
        news.ai.select_news_articles.return_value = [article(1, GOOGLE_URL)]
        news.articles.get_real_url.return_value = resolved
        assert news.poster.run(platforms=["bluesky"]) is False
        news.articles.fetch_article.assert_not_called()
        news.db.increment_stories_skipped.assert_called_once()

    @pytest.mark.parametrize("resolved, fetched", [
        ("https://example.org/real", "https://example.org/real"), (None, GOOGLE_URL),
    ])
    def test_google_link_is_resolved_before_fetching(self, news, resolved, fetched):
        news.ai.select_news_articles.return_value = [article(1, GOOGLE_URL)]
        news.articles.get_real_url.return_value = resolved
        assert news.poster.run(platforms=["bluesky"]) is True
        assert news.articles.fetch_article.call_args.args[0] == fetched

    def test_paywalled_candidates_never_reach_the_ai(self, news):
        news.db.get_news_feed.return_value = pd.DataFrame([
            article(1, f"https://www.{settings.PAYWALL_DOMAINS[0]}/story"), article(2)])
        news.poster.run(platforms=["bluesky"])
        assert [c["News_Feed_ID"] for c in news.ai.select_news_articles.call_args.args[0]] == [2]

    def test_nothing_selected(self, news):
        news.ai.select_news_articles.return_value = []
        assert news.poster.run(platforms=["bluesky"]) is False

    @pytest.mark.parametrize("error", APP_ERRORS)
    def test_errors_end_the_run_without_crashing(self, news, error):
        news.ai.select_news_articles.side_effect = error("boom")
        assert news.poster.run(platforms=["bluesky"]) is False

    def test_validates_settings_by_default(self, monkeypatch):
        validate = MagicMock()
        monkeypatch.setattr(settings, "validate_settings", validate)
        main.NewsPoster(MagicMock(), MagicMock(), MagicMock(), MagicMock())
        validate.assert_called_once()


def record_news(news):
    news.poster._record_profile_metrics("2026-01-01", ["bluesky"])


def record_video(video):
    video.poster._record_profile_metrics("2026-01-01")


@pytest.fixture
def video(monkeypatch):
    db, youtube, ai, social = MagicMock(), MagicMock(), MagicMock(), MagicMock()
    monkeypatch.setattr(youtube_poster, "db", db)
    selected = [{"YouTube_Video_ID": n, "Title": f"Video {n}", "url": f"https://youtu.be/{n}"}
                for n in (1, 2)]
    youtube.is_url_in_history.return_value = False
    ai.select_youtube_videos.return_value = selected
    ai.check_content_similarity.return_value = False
    ai.generate_tweet.return_value = {"tweet_text": "Post"}
    social.get_recent_posts.return_value = []
    social.post_to_social.return_value = (True, None)
    social.get_profile_metrics.return_value = {
        "follower_count": 5, "following_count": 6, "total_posts_count": 7}
    candidate = SimpleNamespace(**dict.fromkeys(
        ["youtube_video_id", "title", "description", "view_count", "like_count", "comment_count",
         "duration_seconds", "channel_name", "channel_handle", "tier", "url", "thumbnail_url",
         "youtube_video_key"]))
    youtube.get_video_candidates.return_value = [candidate]
    youtube.filter_candidates.return_value = [candidate]
    poster = youtube_poster.YouTubePoster(youtube, ai, social, validate=False)
    return SimpleNamespace(poster=poster, db=db, youtube=youtube, ai=ai, social=social)


class TestVideoWorkflow:
    def test_stops_at_max_posts(self, video):
        assert video.poster.run(max_posts=1) is True
        video.youtube.mark_video_posted.assert_called_once_with(1)

    def test_second_post_is_checked_against_the_first(self, video):
        assert video.poster.run(max_posts=2) is True
        assert [p.title for p in video.ai.check_content_similarity.call_args.args[2]] == ["Video 1", "Video 2"]
        assert video.youtube.mark_video_posted.call_count == 2

    def test_failed_post_is_not_marked(self, video):
        video.social.post_to_social.return_value = (False, None)
        assert video.poster.run() is False
        video.youtube.mark_video_posted.assert_not_called()
        video.youtube._add_url_to_history.assert_not_called()

    def test_everything_filtered_out(self, video):
        video.youtube.filter_candidates.return_value = []
        assert video.poster.run() is False
        video.ai.select_youtube_videos.assert_not_called()

    def test_nothing_selected(self, video):
        video.ai.select_youtube_videos.return_value = []
        assert video.poster.run() is False

    @pytest.mark.parametrize("error", APP_ERRORS)
    def test_errors_end_the_run_without_crashing(self, video, error):
        video.ai.select_youtube_videos.side_effect = error("boom")
        assert video.poster.run() is False

    def test_validates_settings_by_default(self, monkeypatch):
        validate = MagicMock()
        monkeypatch.setattr(settings, "validate_settings", validate)
        youtube_poster.YouTubePoster(MagicMock(), MagicMock(), MagicMock())
        validate.assert_called_once()


@pytest.mark.parametrize("fixture, record", [("news", record_news), ("video", record_video)])
class TestProfileMetrics:
    def test_preserves_counters_from_earlier_runs(self, request, fixture, record):
        app = request.getfixturevalue(fixture)
        app.db.get_daily_metrics.return_value = {"Stories_Posted": 3, "Stories_Skipped": 4}
        record(app)
        saved = app.db.upsert_daily_metrics.call_args.args[0]
        assert (saved.follower_count, saved.stories_posted, saved.stories_skipped) == (5, 3, 4)

    def test_nothing_saved_without_profile_data(self, request, fixture, record):
        app = request.getfixturevalue(fixture)
        app.social.get_profile_metrics.return_value = None
        record(app)
        app.db.upsert_daily_metrics.assert_not_called()

    def test_database_error_does_not_propagate(self, request, fixture, record):
        app = request.getfixturevalue(fixture)
        app.db.upsert_daily_metrics.side_effect = RuntimeError("db down")
        record(app)


def test_profile_metrics_need_bluesky(news):
    news.poster._record_profile_metrics("2026-01-01", ["twitter"])
    news.social.get_profile_metrics.assert_not_called()


@pytest.mark.parametrize("module, poster_name", [(main, "NewsPoster"), (youtube_poster, "YouTubePoster")])
class TestEntryPoints:
    @pytest.fixture
    def poster(self, monkeypatch, module, poster_name):
        poster_class = MagicMock()
        monkeypatch.setattr(module, poster_name, poster_class)
        monkeypatch.setattr(module, "setup_file_logging", MagicMock())
        monkeypatch.setattr("sys.argv", ["app"])
        return poster_class

    @pytest.mark.parametrize("succeeded, exit_code", [(True, 0), (False, 1)])
    def test_exit_code_reflects_result(self, module, poster_name, poster, succeeded, exit_code):
        poster.return_value.run.return_value = succeeded
        assert module.main() == exit_code

    def test_startup_failure_exits_2(self, module, poster_name, poster):
        poster.side_effect = RuntimeError("bad config")
        assert module.main() == 2

    def test_flags_reach_the_run(self, module, poster_name, poster, monkeypatch):
        monkeypatch.setattr("sys.argv", ["app", "--test", "--log-level", "DEBUG", "--log-file", "x.log"])
        module.main()
        assert poster.return_value.run.call_args.kwargs["test_mode"] is True
        module.setup_file_logging.assert_called_once_with("x.log", logging.DEBUG)


def test_platforms_flag_is_normalized(monkeypatch):
    poster = MagicMock()
    monkeypatch.setattr(main, "NewsPoster", poster)
    monkeypatch.setattr(main, "setup_file_logging", MagicMock())
    monkeypatch.setattr("sys.argv", ["main.py", "--platforms", "BlueSky, Twitter"])
    main.main()
    assert poster.return_value.run.call_args.kwargs["platforms"] == ["bluesky", "twitter"]


def test_max_posts_flag(monkeypatch):
    poster = MagicMock()
    monkeypatch.setattr(youtube_poster, "YouTubePoster", poster)
    monkeypatch.setattr(youtube_poster, "setup_file_logging", MagicMock())
    monkeypatch.setattr("sys.argv", ["youtube_poster.py", "--max-posts", "3"])
    youtube_poster.main()
    assert poster.return_value.run.call_args.kwargs["max_posts"] == 3
