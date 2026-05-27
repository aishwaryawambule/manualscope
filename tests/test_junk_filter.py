"""Tests for is_junk_label — keeps pagination/numeric noise out of docs."""

from manualscope.crud import is_junk_label


def test_pagination_and_numeric_are_junk():
    for s in ["10", "25", "Next", "Previous", "Prev", "First", "Last",
              "Page 2", "25 per page", "10 / page", "»", "«", "…", "•", "  ", ""]:
        assert is_junk_label(s), repr(s)


def test_real_labels_are_not_junk():
    for s in ["Messages", "View", "First Aid", "Add User", "Reports",
              "Invoices", "Page Builder", "Create", "Search"]:
        assert not is_junk_label(s), repr(s)
