"""Unit tests for nav child detection (compute_new_children).

Regression for the bug where a child whose label duplicates another nav item
elsewhere (e.g. a top-level 'Reports' AND a 'Reports' nested under 'Billing',
both with the same text and href="#") was silently dropped because identity
was text/href-only. Identity is now (text, unique CSS path).
"""

from manualscope.crawler import compute_new_children

# CSS-path identities like a real app emits. The top-level 'Reports' and the
# nested one share text + href but have DIFFERENT DOM paths.
TOP_REPORTS = "a:nth-of-type(1) > li:nth-of-type(4)"
CHILD_REPORTS = "a:nth-of-type(1) > li:nth-of-type(2) > ul:nth-of-type(1) > li:nth-of-type(1)"
CHILD_INVOICES = "a:nth-of-type(2) > li:nth-of-type(2) > ul:nth-of-type(1) > li:nth-of-type(1)"


def test_duplicate_label_child_is_detected():
    # Before 'Billing' expands, only the top-level 'Reports' is visible.
    before = [
        ("Billing", "a:nth-of-type(1) > li:nth-of-type(2)"),
        ("Reports", TOP_REPORTS),
        ("Settings", "a:nth-of-type(1) > li:nth-of-type(5)"),
    ]
    # After expanding, the nested Reports + Invoices become visible (new paths).
    after = before + [
        ("Reports", CHILD_REPORTS),
        ("Invoices", CHILD_INVOICES),
    ]
    new = compute_new_children(
        before, after, parent_label="Billing", deny_text_lower=set()
    )
    labels = [t for t, _ in new]
    assert "Invoices" in labels
    assert "Reports" in labels  # the regression: previously missing
    assert ("Reports", CHILD_REPORTS) in new  # the *nested* one


def test_parent_label_and_unchanged_links_excluded():
    before = [("Billing", "p1")]
    after = [("Billing", "p1"), ("Invoices", "p1/invoices")]
    new = compute_new_children(
        before, after, parent_label="Billing", deny_text_lower=set()
    )
    assert new == [("Invoices", "p1/invoices")]


def test_skip_and_deny_labels_filtered():
    before: list[tuple[str, str]] = []
    after = [("Search", "s1"), ("Logout", "s2"), ("Reports", "s3")]
    new = compute_new_children(
        before, after, parent_label="X", deny_text_lower={"logout"}
    )
    assert [t for t, _ in new] == ["Reports"]  # Search→SKIP pattern, Logout→deny


def test_deduplicated_by_label():
    before: list[tuple[str, str]] = []
    after = [("Reports", "path-a"), ("Reports", "path-b")]
    new = compute_new_children(
        before, after, parent_label="X", deny_text_lower=set()
    )
    assert [t for t, _ in new] == ["Reports"]  # only the first kept
