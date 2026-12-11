"""msgkit_autolike: the pure helpers (no browser)."""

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
