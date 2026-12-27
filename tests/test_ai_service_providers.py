"""Tests for AIService provider setup, fallback and output handling.

These run the real AIService methods with only the Gemini and Arli clients faked.
"""

import json
import sys
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from config import settings
from services.ai_service import AIService, FeedPost, SelectedArticle, SelectedVideo, TweetResponse
from utils.exceptions import AIServiceError


def build_service(models=("models/gemini-2.5-flash-lite",), **kwargs):
    client = MagicMock()
    client.models.list.return_value = [SimpleNamespace(name=name) for name in models]
    with patch("services.ai_service.genai.Client", return_value=client):
        return AIService(**kwargs)


@pytest.fixture
def ai():
    """AIService whose Gemini calls fail until a test sets a response."""
    service = build_service()
    service.client.models.generate_content.side_effect = RuntimeError("503 overloaded")
    return service


def gemini_returns(service, **response):
    service.client.models.generate_content.side_effect = None
    service.client.models.generate_content.return_value = SimpleNamespace(**response)


def arli_returns(service, content):
    if not isinstance(content, (str, type(None))):
        content = json.dumps(content)
    service._arli_model = "arli-model"
    service._arli_client = MagicMock()
    service._arli_client.chat.completions.create.return_value = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))]
    )


def prompt_sent(service):
    return service.client.models.generate_content.call_args.kwargs["contents"]


def article(number, sources=1, **overrides):
    return {"URL": f"https://example.com/{number}", "Title": f"Story {number}",
            "News_Feed_ID": number, "Source_Count": sources, **overrides}


def video(number, **overrides):
    return {"YouTube_Video_ID": number, "Title": f"Video {number}",
            "url": f"https://www.youtube.com/watch?v={number}", **overrides}


def post(title):
    return FeedPost(text="", url=None, title=title, timestamp=datetime(2026, 1, 1))


class TestInitialization:
    def test_missing_api_key(self):
        with pytest.raises(ValueError, match="GOOGLE_AI_API_KEY"):
            build_service(api_key="")

    def test_fallback_chain_follows_preference_order(self):
        service = build_service(models=["models/b", "models/other", "models/a"],
                                model_preferences=["a", "missing", "b"])
        assert service._gemini_models == ["models/a", "models/b"]
        assert service.model_name == "models/a"

    def test_uses_first_available_model_when_none_preferred(self):
        service = build_service(models=["models/x", "models/y"], model_preferences=["z"])
        assert service._gemini_models == ["models/x"]

    def test_no_models_available(self):
        with pytest.raises(AIServiceError, match="No Gemini models available"):
            build_service(models=[])

    @pytest.mark.parametrize("error", [RuntimeError("offline"), AIServiceError("offline")])
    def test_model_listing_failure(self, error):
        client = MagicMock()
        client.models.list.side_effect = error
        with patch("services.ai_service.genai.Client", return_value=client):
            with pytest.raises(AIServiceError, match="offline"):
                AIService()

    def test_arli_is_configured_when_key_present(self, monkeypatch):
        openai = MagicMock()
        monkeypatch.setitem(sys.modules, "openai", openai)
        monkeypatch.setattr(settings, "ARLI_API_KEY", "test-arli-key")
        service = build_service()
        openai.OpenAI.assert_called_once_with(base_url=settings.ARLI_BASE_URL, api_key="test-arli-key")
        assert service._arli_client is openai.OpenAI.return_value

    def test_arli_setup_failure_is_not_fatal(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "openai", None)  # makes the import fail
        monkeypatch.setattr(settings, "ARLI_API_KEY", "test-arli-key")
        assert build_service()._arli_client is None

    def test_unknown_primary_provider_defaults_to_gemini(self, monkeypatch):
        monkeypatch.setattr(settings, "AI_PRIMARY_PROVIDER", "typo")
        assert build_service()._primary_provider == "gemini"


class TestProviderFallback:
    def test_each_gemini_model_is_tried_in_turn(self, ai):
        ai._gemini_models = ["first", "second"]
        call = MagicMock(side_effect=[RuntimeError("down"), "answer"])
        assert ai._try_with_fallback("op", call) == "answer"
        assert [c.args[0] for c in call.call_args_list] == ["first", "second"]

    def test_falsy_result_counts_as_success(self, ai):
        arli_returns(ai, {})
        arli = MagicMock()
        assert ai._try_with_fallback("op", lambda model: False, arli) is False
        arli.assert_not_called()

    def test_last_error_is_raised_when_everything_fails(self, ai):
        arli_returns(ai, {})
        with pytest.raises(ValueError, match="arli down"):
            ai._try_with_fallback("op", MagicMock(side_effect=RuntimeError("gemini down")),
                                  MagicMock(side_effect=ValueError("arli down")))

    def test_no_providers(self, ai):
        ai._gemini_models = []
        with pytest.raises(AIServiceError, match="no providers available"):
            ai._try_with_fallback("op", MagicMock())

    @pytest.mark.parametrize("budget, expected", [(-1, None), (0, 0), (512, 512)])
    def test_thinking_budget(self, ai, monkeypatch, budget, expected):
        monkeypatch.setattr(settings, "GEMINI_THINKING_BUDGET", budget)
        config = ai._gemini_config().thinking_config
        assert (config.thinking_budget if config else None) == expected

    @pytest.mark.parametrize("content", ['{"a": 1}', '```json\n{"a": 1}\n```', '```\n{"a": 1}\n```'])
    def test_arli_json_with_or_without_fences(self, ai, content):
        arli_returns(ai, content)
        assert ai._arli_chat_json("prompt", lambda data: data["a"]) == 1

    @pytest.mark.parametrize("content", [None, "Sorry, I can't", '{"a": '])
    def test_arli_invalid_json_raises(self, ai, content):
        arli_returns(ai, content)
        with pytest.raises(json.JSONDecodeError):
            ai._arli_chat_json("prompt", lambda data: data)


class TestSimilarity:
    def test_matching_titles_skip_the_ai_call(self, ai):
        assert ai.check_content_similarity(
            "Senate passes budget bill", "", [post(None), post("Budget bill passes Senate vote")]
        ) is True
        ai.client.models.generate_content.assert_not_called()

    @pytest.mark.parametrize("verdict, expected", [("similar", True), ("DIFFERENT", False)])
    def test_arli_verdict_used_when_gemini_fails(self, ai, verdict, expected):
        arli_returns(ai, {"verdict": verdict})
        assert ai.check_content_similarity("Volcano erupts", "", [post("Markets rally")]) is expected

    def test_defaults_to_not_similar_when_providers_fail(self, ai):
        assert ai.check_content_similarity("Volcano erupts", "", [post("Markets rally")]) is False

    def test_bad_input_defaults_to_not_similar(self, ai):
        assert ai.check_content_similarity(None, "", []) is False


class TestArticleSelection:
    def test_filters_run_before_the_ai_sees_candidates(self, ai, monkeypatch):
        monkeypatch.setattr(settings, "PR_TITLE_PATTERNS", [r"\bannounces partnership\b"])
        gemini_returns(ai, parsed=[])
        result = ai.select_news_articles([
            article(1, URL="https://www.nasa.gov/news"),
            article(2, URL="https://www.army.mil/news"),
            article(3, URL=f"https://{settings.BLOCKED_DOMAINS[0]}/story"),
            article(4, Title="Acme Announces Partnership With Globex"),
            article(5),
        ], [post("Earlier story"), post(None)])

        assert [item["News_Feed_ID"] for item in result] == [5]
        prompt = prompt_sent(ai)
        assert "- Earlier story" in prompt
        for hidden in ("nasa.gov", "army.mil", settings.BLOCKED_DOMAINS[0], "Globex"):
            assert hidden not in prompt

    def test_breaking_news_leads_but_is_capped_at_half(self, ai, monkeypatch):
        monkeypatch.setattr(settings, "CANDIDATE_SELECTION_LIMIT", 4)
        candidates = [article(1), article(2), article(3), article(10, 2), article(11, 9), article(12, 5)]
        result = ai.select_news_articles(candidates, [], max_count=10)  # AI down: list used as is

        ids = [item["News_Feed_ID"] for item in result]
        assert ids[:2] == [11, 12]
        assert len(ids) == 4 and set(ids[2:]) < {1, 2, 3}

    def test_ai_ranking_is_kept_and_invented_urls_dropped(self, ai):
        gemini_returns(ai, parsed=[
            SelectedArticle(url="https://example.com/2 ", title="Story 2"),
            SelectedArticle(url="https://invented.example/", title="Fake"),
            SelectedArticle(url="https://example.com/1", title="Story 1"),
        ])
        result = ai.select_news_articles([article(1), article(2)], [])
        assert [item["News_Feed_ID"] for item in result] == [2, 1]

    def test_arli_used_when_gemini_returns_nothing(self, ai):
        gemini_returns(ai, parsed=None)
        arli_returns(ai, {"selected": [{"title": "No URL"},
                                       {"url": "https://example.com/2", "title": "Story 2"}]})
        assert ai.select_news_article([article(1), article(2)], [])["News_Feed_ID"] == 2

    def test_no_candidates(self, ai):
        assert ai.select_news_articles([], []) == []
        assert ai.select_news_article([], []) is None

    def test_unexpected_error_falls_back_to_candidates(self, ai):
        broken_posts = [None]
        assert len(ai.select_news_articles([article(1), article(2)], broken_posts, max_count=1)) == 1
        assert ai.select_news_articles([], broken_posts) == []


class TestVideoSelection:
    def test_prompt_formats_engagement(self, ai):
        gemini_returns(ai, parsed=[SelectedVideo(url=video(1)["url"], title="Video 1"),
                                   SelectedVideo(url="https://invented.example/", title="Fake")])
        candidate = video(1, Tier=1, View_Count=1_500_000, Like_Count=2_000, Comment_Count=7,
                          Duration_Seconds=3660, Channel_Name="Reuters")
        short = video(2, Duration_Seconds=120)

        assert ai.select_youtube_videos([candidate, short], [post("Earlier")]) == [candidate]
        prompt = prompt_sent(ai)
        assert "[Tier 1] [Views: 1.5M | Likes: 2.0K | Comments: 7 | 1h1m]" in prompt
        assert "2min" in prompt and "by Reuters" in prompt and "- Earlier" in prompt

    def test_arli_used_when_gemini_returns_nothing(self, ai):
        gemini_returns(ai, parsed=None)
        arli_returns(ai, {"selected": [{"url": video(2)["url"], "title": "Video 2"}]})
        assert ai.select_youtube_videos([video(1), video(2)], []) == [video(2)]

    def test_all_providers_down_falls_back_to_candidates(self, ai):
        candidates = [video(n) for n in range(9)]
        result = ai.select_youtube_videos(candidates, [], max_count=4)
        assert len(result) == 4
        assert result[:3] == candidates[:3]  # top third keeps its engagement order

    def test_unexpected_error_falls_back_to_candidates(self, ai):
        assert ai.select_youtube_videos([video(1), video(2)], [None], max_count=1) == [video(1)]
        assert ai.select_youtube_videos([], [None]) == []


class TestTweetGeneration:
    @pytest.mark.parametrize("text, hashtag", [
        ("Plain ASCII text.", "World"),
        ("Macron\u2019s caf\u00e9 plan \u2014 passed \U0001f1eb\U0001f1f7", "France"),
        ("Elections held.", "M\u00e9xico"),
    ])
    def test_facets_cover_exactly_the_hashtags(self, ai, text, hashtag):
        """BlueSky indexes facets by UTF-8 byte, so slice the encoded text."""
        gemini_returns(ai, parsed=TweetResponse(tweet_text=text, hashtag=hashtag, summary=""))
        result = ai.generate_tweet("body", "title", "https://example.com")

        encoded = result["tweet_text"].encode("utf-8")
        linked = [encoded[f.index.byte_start:f.index.byte_end].decode("utf-8") for f in result["facets"]]
        assert linked == [f"#{hashtag}", "#News"]

    @pytest.mark.parametrize("hashtag", ["", "#", "Two Words", "semi;colon"])
    def test_invalid_hashtag_is_replaced(self, ai, hashtag):
        gemini_returns(ai, parsed=TweetResponse(tweet_text="Text.", hashtag=hashtag, summary=""))
        result = ai.generate_tweet("body", "title", "https://example.com")
        assert result["facets"][0].features[0].tag in {"Update", "Breaking", "Latest", "Report"}

    def test_video_prompt(self, ai):
        gemini_returns(ai, parsed=TweetResponse(tweet_text="Text.", hashtag="World", summary=""))
        ai.generate_tweet("", "title", "https://youtu.be/x", content_type="youtube_video", channel_name="BBC")
        assert "Channel: BBC" in prompt_sent(ai)
        assert "Do NOT mention that this is a video" in prompt_sent(ai)

    def test_arli_used_when_gemini_fails(self, ai):
        arli_returns(ai, {"tweet_text": " From Arli. ", "hashtag": "World", "summary": "Sum"})
        result = ai.generate_tweet("body", "title", "https://example.com")
        assert result["tweet_text"] == "From Arli. #World #News"
        assert result["summary"] == "Sum"

    def test_all_providers_down(self, ai):
        assert ai.generate_tweet("body", "title", "https://example.com") is None

    def test_bad_input_returns_none(self, ai):
        assert ai.generate_tweet(123, "title", "https://example.com") is None
