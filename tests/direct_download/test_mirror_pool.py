"""Mirror ordering, ownership and failure text for direct-download search."""

from shelfmark.release_sources.direct_download import mirror_pool


def test_ordered_mirrors_prefers_last_good_mirror(monkeypatch):
    monkeypatch.setattr(mirror_pool, "_last_good_mirror", {})

    assert mirror_pool.ordered_mirrors("provider", ["https://a/", "https://b"]) == [
        "https://a",
        "https://b",
    ]

    mirror_pool.mark_working_mirror("provider", "https://b/")

    assert mirror_pool.ordered_mirrors("provider", ["https://a", "https://b"]) == [
        "https://b",
        "https://a",
    ]
    assert mirror_pool.mirror_for_url("https://b/path", ["https://a", "https://b"]) == "https://b"
    assert mirror_pool.mirror_for_url("https://evil/path", ["https://a", "https://b"]) is None
    assert mirror_pool.mirror_for_url("http://b/path", ["https://a", "https://b"]) is None

    mirror_pool.forget_working_mirror("provider")

    assert mirror_pool.ordered_mirrors("provider", ["https://a", "https://b"]) == [
        "https://a",
        "https://b",
    ]


def test_describe_mirror_failures_names_each_mirror():
    text = mirror_pool.describe_mirror_failures(
        [("https://a.example", "connection refused"), ("https://b.example", "parked page")]
    )

    assert "https://a.example (connection refused)" in text
    assert "https://b.example (parked page)" in text
