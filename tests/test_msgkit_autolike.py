"""msgkit_autolike: the pure helpers (no browser)."""

from typing import Any

import pytest

from linkedin_mcp_server.tools import msgkit_autolike as al


def test_search_url_matches_the_extensions_filter_values_and_order():
    assert al.search_url(following=True, first=False).endswith(
        "postedBy=%5B%22following%22%5D"
    )
    assert al.search_url(following=False, first=True).endswith(
        "postedBy=%5B%22first%22%5D"
    )
    # both ticked: the order LinkedIn's own filter writes
    assert al.search_url(following=True, first=True).endswith(
        "postedBy=%5B%22first%22%2C%22following%22%5D"
    )
    assert "sortBy=%5B%22date_posted%22%5D" in al.search_url(True, False)


def test_search_url_needs_someone():
    with pytest.raises(ValueError):
        al.search_url(following=False, first=False)


def test_author_key_is_the_blacklists_form():
    assert (
        al.author_key("https://www.linkedin.com/in/Ada-Lovelace/?x=1")
        == "in/ada-lovelace"
    )
    assert al.author_key("https://www.linkedin.com/company/Acme") == "company/acme"
    assert al.author_key("https://www.linkedin.com/feed/") == ""
    assert al.author_key("") == "" and al.author_key(None) == ""


def test_age_label_in_days():
    assert al.age_days("14h") == pytest.approx(14 / 24)
    assert al.age_days("3d") == 3
    assert al.age_days("1w") == 7
    assert al.age_days("2mo") == 60
    assert al.age_days("1yr") == 365
    assert (
        al.age_days("Edited") is None
        and al.age_days("") is None
        and al.age_days(None) is None
    )


def test_skip_reason_order_and_defaults():
    base = {
        "author_url": "https://www.linkedin.com/in/ada/",
        "text": "Hello World",
        "age_label": "2d",
    }

    def reason(post: dict[str, Any], **changed: Any) -> str:
        options: dict[str, Any] = {
            "like_company_posts": False,
            "like_plain_reposts": False,
            "max_age_days": 0,
            "skip_words": [],
            **changed,
        }
        return al.skip_reason(post, **options)

    assert reason(base) == ""
    company = {**base, "author_url": "https://www.linkedin.com/company/acme/"}
    assert reason(company) == "company"
    assert reason(company, like_company_posts=True) == ""
    assert reason({**base, "repost": "plain"}) == "repost"
    assert reason({**base, "repost": "quote"}) == ""
    assert reason(base, max_age_days=1) == "old"
    assert reason({**base, "age_label": ""}, max_age_days=1) == ""
    assert reason(base, skip_words=["world"]) == "word"
