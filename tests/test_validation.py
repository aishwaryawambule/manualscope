"""Tests for the model-independent prose validation gate."""

from manualscope.validation import clean_llm_sections, is_clean


def test_forbidden_phrases_rejected():
    bad = [
        "The crawler explored this screen.",
        "Based on a representative row in the table.",
        "This screenshot shows the inbox.",
        "We sampled one record for demonstration.",
        "An automated agent traversed the menu.",
        "The bot visited each page.",
    ]
    for text in bad:
        assert not is_clean(text), text


def test_clean_text_passes():
    good = [
        "Schedule and manage live classes from this screen.",
        "You can create, search, and review records here.",
        "The list is currently empty.",
        "",  # empty is trivially clean
    ]
    for text in good:
        assert is_clean(text), text


def test_clean_llm_sections_drops_only_offenders():
    sections = {
        "overview": "Manage your live classes here.",          # clean
        "purpose": "This screenshot demonstrates the list.",   # forbidden
        "screen_caption": "Empty list",                        # clean
        "blank": "   ",                                        # dropped (empty)
    }
    out = clean_llm_sections(sections)
    assert set(out) == {"overview", "screen_caption"}
    assert out["overview"] == "Manage your live classes here."


def test_word_boundary_not_overzealous():
    # Domain nouns must pass; only crawler-meta verb forms are caught.
    assert is_clean("Add a new visitor pass for the campus.") is True   # 'visitor' ok
    assert is_clean("Review the sample tests and analysis.") is True    # 'sample' ok
    assert is_clean("Manage marketing tools and banners.") is True
    assert not is_clean("The page was visited and explored.")           # verbs caught
    assert not is_clean("based on a representative row")                 # meta phrase
