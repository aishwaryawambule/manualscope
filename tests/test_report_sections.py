"""Tests for the deterministic feature-page section builders."""

from manualscope.crawler import FeatureDoc, FormDoc
from manualscope.crud import CrudAction
from manualscope.report import (
    build_how_to_get_here,
    build_related,
    build_sections,
    build_what_you_can_do,
    build_what_you_enter,
    build_whats_shown,
)


def mk(**kw) -> FeatureDoc:
    base = dict(name="X", slug="x", parent=None, url="", title="")
    base.update(kw)
    return FeatureDoc(**base)  # type: ignore[arg-type]


def test_how_to_get_here_uses_breadcrumb():
    s = build_how_to_get_here(mk(name="Reports", breadcrumbs=["Billing", "Reports"]))
    assert "Billing → Reports" in s


def test_what_you_can_do_groups_actions():
    crud = [
        CrudAction(label="Search", crud_class="search", would_modify=False),
        CrudAction(label="View", crud_class="read", would_modify=False),
        CrudAction(label="Add", crud_class="create", would_modify=True),
        CrudAction(label="Delete", crud_class="delete", would_modify=True),
    ]
    s = build_what_you_can_do(mk(crud_inventory=crud))
    assert "Browse / view" in s and "Search" in s and "View" in s
    assert "Add new" in s and "Add" in s
    assert "Manage records" in s and "Delete" in s


def test_what_you_can_do_falls_back_to_actions():
    s = build_what_you_can_do(mk(actions=["Foo", "Bar"]))
    assert "Foo" in s and "Bar" in s


def test_what_you_enter_builds_field_table():
    forms = [FormDoc(name="Create", fields=[
        {"label": "Name", "type": "text", "required": "yes"},
        {"label": "Email", "type": "email", "required": "no"},
    ])]
    s = build_what_you_enter(mk(forms=forms))
    assert "| Name | text | yes |" in s
    assert "| Email | email | no |" in s
    assert build_what_you_enter(mk()) == ""  # no forms -> omitted


def test_whats_shown_empty_table_with_columns_and_tabs():
    f = mk(has_table=True, table_columns=["Name", "Status"], table_row_count=0, tabs=["All", "Active"])
    s = build_whats_shown(f)
    assert "**Name**" in s and "**Status**" in s
    assert "empty" in s.lower()
    assert "All, Active" in s


def test_whats_shown_populated_count():
    s = build_whats_shown(mk(has_table=True, table_columns=["A"], table_row_count=5))
    assert "5 record(s)" in s


def test_related_links_parent_and_siblings_not_self():
    parent = mk(name="Billing", slug="billing")
    a = mk(name="Billing — Reports", slug="billing--reports", parent="Billing")
    b = mk(name="Billing — Invoices", slug="billing--invoices", parent="Billing")
    s = build_related(a, [parent, a, b])
    assert "(billing.md)" in s            # parent
    assert "(billing--invoices.md)" in s  # sibling
    assert "billing--reports.md" not in s  # never self


def test_build_sections_overlays_only_clean_llm():
    f = mk(name="Reports", breadcrumbs=["Billing", "Reports"],
           has_table=True, table_columns=["Name"], table_row_count=0)
    sec = build_sections(f, [f], {"overview": "Manage your reports here."})
    assert sec["overview"] == "Manage your reports here."    # clean LLM overlaid
    assert sec["purpose"]                                    # deterministic fallback
    assert "Billing → Reports" in sec["how_to_get_here"]
    assert "**Name**" in sec["whats_shown"]
