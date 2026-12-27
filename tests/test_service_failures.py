"""Failure and fallback paths in the article, social, Twitter and YouTube services."""

import inspect
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from config import settings
from services import article_service, protocols, social_service, twitter_service
from services.ai_service import AIService
from services.article_service import ArticleService
from services.social_service import SocialService
from services.twitter_service import TwitterService
from services.youtube_service import YouTubeVideoService
from utils import atproto_transport
from utils.exceptions import (
    ArticleFetchError, AuthenticationError, MediaUploadError, PostingError, SocialMediaError,
)

PRIVATE_URL = "http://192.168.0.1/admin"


@pytest.mark.parametrize("protocol, implementation", [
    (protocols.ArticleServiceProtocol, ArticleService), (protocols.AIServiceProtocol, AIService),
])
def test_services_match_their_protocols(protocol, implementation):
    methods = [n for n, f in vars(protocol).items() if inspect.isfunction(f) and not n.startswith("__")
               and n not in ("_no_init_or_replace_init", "_proto_hook")]
    assert methods
    for name in methods:
        expected = list(inspect.signature(getattr(protocol, name)).parameters)
        actual = list(inspect.signature(getattr(implementation, name)).parameters)
        assert actual[:len(expected)] == expected


class TestArticleService:
    @pytest.fixture
    def service(self, tmp_path):
        return ArticleService(url_history_file=str(tmp_path / "history.txt"),
                              max_history_lines=3, cleanup_threshold=2)

    @pytest.fixture
    def driver(self, monkeypatch, tmp_path):
        driver = MagicMock(title="Title", page_source="<html>caf\u00e9</html>")
        monkeypatch.setattr(article_service.webdriver, "Chrome", MagicMock(return_value=driver))
        monkeypatch.setattr(article_service.time, "sleep", MagicMock())
        monkeypatch.chdir(tmp_path)  # debug HTML is written relative to the working directory
        return driver

    def elements(self, driver, paragraphs="", meta=None, image=None, body=None):
        """Answer the four find_elements calls by selector."""
        def find(by, selector):
            if selector.startswith("//p"):
                return [MagicMock(text=paragraphs)]
            if selector.startswith("meta"):
                return [MagicMock(**{"get_attribute.return_value": meta})] if meta else []
            if selector.startswith("article img"):
                return [MagicMock(**{"get_attribute.return_value": image})] if image else []
            return [MagicMock(text=body)] if body else []
        driver.find_elements.side_effect = find

    @pytest.mark.parametrize("method", ["get_real_url", "fetch_article", "_fetch_with_selenium"])
    def test_internal_urls_are_never_requested(self, service, driver, method):
        assert getattr(service, method)(PRIVATE_URL) is None
        article_service.webdriver.Chrome.assert_not_called()

    @pytest.mark.parametrize("method", ["get_real_url", "_fetch_with_selenium"])
    def test_application_errors_propagate_and_browser_closes(self, service, driver, method):
        driver.get.side_effect = ArticleFetchError("blocked")
        with pytest.raises(ArticleFetchError):
            getattr(service, method)("https://example.com")
        driver.quit.assert_called_once()

    @pytest.mark.parametrize("method", ["get_real_url", "_fetch_with_selenium"])
    def test_browser_that_will_not_start(self, service, driver, method):
        article_service.webdriver.Chrome.side_effect = RuntimeError("no chromedriver")
        assert getattr(service, method)("https://example.com") is None

    def test_selenium_uses_article_image_when_no_meta_image(self, service, driver):
        self.elements(driver, paragraphs="word " * 100, image="https://example.com/a.jpg")
        result = service._fetch_with_selenium("https://example.com", 7)
        assert result.top_image == "https://example.com/a.jpg"
        assert result.news_feed_id == 7
        assert result.summary.endswith("...")

    def test_selenium_falls_back_to_article_element(self, service, driver):
        self.elements(driver, paragraphs="too short", meta="https://example.com/m.jpg", body="word " * 100)
        result = service._fetch_with_selenium("https://example.com")
        assert len(result.text.split()) == 100
        assert result.top_image == "https://example.com/m.jpg"

    def test_selenium_saves_html_when_content_is_too_short(self, service, driver, tmp_path):
        self.elements(driver, paragraphs="too short")
        assert service._fetch_with_selenium("https://www.example.com/x") is None
        saved, = (tmp_path / "debug_html").glob("example.com_*.html")
        assert saved.read_text(encoding="utf-8") == "<html>caf\u00e9</html>"
        driver.quit.assert_called_once()

    def test_history_drops_oldest_and_ignores_duplicates(self, service):
        for url in ("a", "b", "b", "c", "d"):
            service._add_url_to_history(url)
        assert service._get_posted_urls() == ["c", "d"]

    def test_unwritable_history_is_contained(self, tmp_path):
        service = ArticleService(url_history_file=str(tmp_path))  # a directory, not a file
        assert service._get_posted_urls() == []
        service._add_url_to_history("a")


class TestYouTubeHistory:
    def test_drops_oldest_and_ignores_duplicates(self, mock_youtube_db, tmp_path):
        service = YouTubeVideoService(youtube_database=mock_youtube_db, url_history_file=str(tmp_path / "h.txt"),
                                      max_history_lines=3, cleanup_threshold=2)
        for url in ("a", "b", "b", "c", "d"):
            service._add_url_to_history(url)
        assert service._get_posted_urls() == ["c", "d"]

    def test_unwritable_history_is_contained(self, mock_youtube_db, tmp_path):
        service = YouTubeVideoService(youtube_database=mock_youtube_db, url_history_file=str(tmp_path))
        assert service._get_posted_urls() == []
        service._add_url_to_history("a")

    def test_very_short_titles_are_not_language_checked(self):
        assert YouTubeVideoService._is_likely_english("\u65b0\u95fb", "") is True


class TestSocialService:
    @pytest.fixture
    def client(self):
        client = MagicMock()
        client.send_post.return_value = SimpleNamespace(uri="at://did/app.bsky.feed.post/abc", cid="cid1")
        return client

    @pytest.fixture
    def storage(self):
        return MagicMock(**{"insert_social_post.return_value": 5})

    @pytest.fixture
    def service(self, client, storage):
        return SocialService(at_client=client, username="me", password="pw", post_storage=storage)

    @pytest.fixture
    def image(self, monkeypatch):
        response = MagicMock(headers={"Content-Type": "image/png"}, content=b"png")
        monkeypatch.setattr(social_service.requests, "get", MagicMock(return_value=response))
        return response

    def test_profile_metrics_treat_missing_counts_as_zero(self, service, client):
        client.get_profile.return_value = SimpleNamespace(followers_count=5, follows_count=None)
        assert service.get_profile_metrics() == {
            "follower_count": 5, "following_count": 0, "total_posts_count": 0}

    def test_profile_metrics_error(self, service, client):
        client.get_profile.side_effect = RuntimeError("offline")
        assert service.get_profile_metrics() is None

    def test_posts_with_missing_fields(self, service, client):
        client.get_author_feed.return_value = SimpleNamespace(feed=[
            SimpleNamespace(post=SimpleNamespace(text="plain", embed=SimpleNamespace(images=[]))),
            SimpleNamespace(post=SimpleNamespace(indexed_at="2026-01-02T03:04:05Z")),
        ])
        first, second = service.get_recent_posts()
        assert (first.text, first.url) == ("plain", None)
        assert isinstance(first.timestamp, datetime)
        assert (second.text, second.timestamp.year) == ("", 2026)

    def test_non_image_thumbnail_is_not_uploaded(self, service, client, image):
        image.headers = {"Content-Type": "text/html"}
        assert service.post_to_social("text", "https://e.com", "title", "https://e.com/i") == (True, 5)
        client.com.atproto.repo.upload_blob.assert_not_called()

    def test_unserializable_facets_are_stored_as_text(self, service, storage):
        facet = MagicMock(**{"model_dump.return_value": {"bad": object()}})
        # Facets are validated by the client, which is mocked here
        assert service.post_to_social("text", "https://e.com", "title", facets=[facet])[0] is True
        assert isinstance(storage.insert_social_post.call_args.args[0].post_facets, str)

    @pytest.mark.parametrize("uri, url", [("short/abc", None), (None, None)])
    def test_unusual_uri_has_no_web_url(self, service, client, storage, uri, url):
        client.send_post.return_value = SimpleNamespace(uri=uri, cid=None)
        assert service.post_to_social("text", "https://e.com", "title")[0] is True
        assert storage.insert_social_post.call_args.args[0].post_url is url

    @pytest.mark.parametrize("result", [{"return_value": None}, {"side_effect": RuntimeError("db down")}])
    def test_storage_failure_still_reports_the_post(self, service, storage, result):
        storage.insert_social_post.configure_mock(**result)
        assert service.post_to_social("text", "https://e.com", "title") == (True, None)

    @pytest.mark.parametrize("error", [PostingError, AuthenticationError])
    def test_application_errors_propagate(self, service, client, error):
        client.send_post.side_effect = error("no")
        with pytest.raises(error):
            service.post_to_social("text", "https://e.com", "title")

    def test_media_error_propagates(self, service, client, image):
        client.com.atproto.repo.upload_blob.side_effect = MediaUploadError("no")
        with pytest.raises(MediaUploadError):
            service.post_to_social("text", "https://e.com", "title", "https://e.com/i.png")


class TestTwitterService:
    class API:
        """Stands in for tweepy.API, which the service checks with isinstance."""

    @pytest.fixture
    def storage(self):
        return MagicMock(**{"insert_social_post.return_value": 5})

    @pytest.fixture
    def service(self, monkeypatch, storage):
        monkeypatch.setattr(twitter_service, "tweepy", SimpleNamespace(API=self.API))

        def build(client, **kwargs):
            options = dict(access_token="42-token", access_token_secret="secret")
            return TwitterService(client=client, enabled=True, post_storage=storage, **{**options, **kwargs})
        return build

    def v1(self, **methods):
        client = self.API()
        for name in ("user_timeline", "update_status", "media_upload"):
            setattr(client, name, methods.get(name, MagicMock()))
        return client

    def test_timeline_v1_without_expanded_urls(self, service):
        tweets = [SimpleNamespace(text="short", created_at=None, entities={"urls": [{"url": "t.co"}]}),
                  SimpleNamespace(full_text="long", created_at=None)]
        client = self.v1(user_timeline=MagicMock(return_value=tweets))
        assert [(t.text, t.url) for t in service(client).get_recent_tweets()] == [("short", None), ("long", None)]

    def test_timeline_v2_finds_user_from_access_token(self, service):
        client = MagicMock(**{"get_me.side_effect": RuntimeError("app-only auth")})
        client.get_users_tweets.return_value.data = [
            SimpleNamespace(text="a", created_at=None, entities={"urls": [{"url": "t.co"}]}),
            SimpleNamespace(text="b", created_at=None)]
        assert [t.text for t in service(client).get_recent_tweets()] == ["a", "b"]
        client.get_user.assert_called_once_with(id="42")

    def test_timeline_v2_without_a_user(self, service):
        client = MagicMock(**{"get_me.side_effect": RuntimeError("app-only auth")})
        assert service(client, access_token="").get_recent_tweets() == []

    def test_timeline_v2_empty(self, service):
        client = MagicMock()
        client.get_users_tweets.return_value.data = None
        assert service(client).get_recent_tweets() == []

    @pytest.mark.parametrize("error, raised", [(SocialMediaError("no"), True), (RuntimeError("no"), False)])
    def test_timeline_errors(self, service, error, raised):
        client = self.v1(user_timeline=MagicMock(side_effect=error))
        if raised:
            with pytest.raises(SocialMediaError):
                service(client).get_recent_tweets()
        else:
            assert service(client).get_recent_tweets() == []

    def test_missing_image_still_posts_text(self, service, monkeypatch):
        monkeypatch.setattr(twitter_service.requests, "get", MagicMock(return_value=MagicMock(status_code=404)))
        client = self.v1()
        client.update_status.return_value = SimpleNamespace(id=9)  # no user details
        assert service(client).post_tweet("text", "https://e.com", "title", "https://e.com/i.jpg") == (True, 5)
        client.media_upload.assert_not_called()
        client.update_status.assert_called_once_with(status="text https://e.com")

    def test_media_error_propagates(self, service, monkeypatch):
        monkeypatch.setattr(twitter_service.requests, "get", MagicMock(side_effect=MediaUploadError("no")))
        with pytest.raises(MediaUploadError):
            service(self.v1()).post_tweet("text", "https://e.com", "title", "https://e.com/i.jpg")

    def test_v2_post_survives_profile_lookup_failure(self, service, storage):
        client = MagicMock(**{"get_me.side_effect": RuntimeError("no")})
        client.create_tweet.return_value.data = {"id": 9}
        assert service(client).post_tweet("text", "https://e.com", "title") == (True, 5)
        saved = storage.insert_social_post.call_args.args[0]
        assert (saved.author_handle, saved.post_url) == ("unknown", None)

    def test_v2_post_without_response(self, service):
        client = MagicMock(**{"create_tweet.return_value": None})
        assert service(client).post_tweet("text", "https://e.com", "title") == (False, None)

    @pytest.mark.parametrize("result", [{"return_value": None}, {"side_effect": RuntimeError("db down")}])
    def test_storage_failure_still_reports_the_post(self, service, storage, result):
        storage.insert_social_post.configure_mock(**result)
        client = self.v1(update_status=MagicMock(return_value=SimpleNamespace(id=9)))
        assert service(client).post_tweet("text", "https://e.com", "title") == (True, None)


class TestAtprotoTransport:
    @pytest.fixture
    def session(self, monkeypatch):
        factory = MagicMock()
        monkeypatch.setattr(atproto_transport._curl_requests, "Session", factory)
        return factory

    def test_sdk_requests_go_through_the_browser_client(self, session):
        """Without this patch BlueSky's firewall rejects every call."""
        from atproto import Client
        client = Client()
        assert isinstance(client.request._client, atproto_transport._CurlCffiClient)
        session.assert_called_once_with(impersonate="chrome131")

    def test_translates_httpx_arguments_and_response(self, session):
        raw = session.return_value.request.return_value
        client = atproto_transport._CurlCffiClient()
        response = client.request("POST", "https://bsky.social", headers={"a": "b"}, content=b"body")

        session.return_value.request.assert_called_once_with(
            method="POST", url="https://bsky.social", headers={"a": "b"}, allow_redirects=True, data=b"body")
        assert (response.content, response.status_code, response.headers) == (
            raw.content, raw.status_code, raw.headers)

    def test_close(self, session):
        atproto_transport._CurlCffiClient().close()
        session.return_value.close.assert_called_once()


def test_external_services_are_blocked():
    """Guards conftest's isolation: a test that forgets a mock must fail loudly."""
    import pyodbc
    import requests
    from curl_cffi import requests as curl_requests

    for call in (lambda: pyodbc.connect("x"), lambda: curl_requests.Session().request("GET", "https://e.com"),
                 lambda: requests.get("https://example.com")):
        with pytest.raises(RuntimeError, match="must not access external services"):
            call()
    assert settings.DB_PASSWORD == "test-password"
