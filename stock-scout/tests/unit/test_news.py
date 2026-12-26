import pytest

from scout.collector.news import FeedProblem, assign, feeds, items, names, simple, when

STOCKS = [{"symbol": "INFY", "name": "INFOSYS"}, {"symbol": "TITAN", "name": "TITAN COMPANY"}, {"symbol": "SBIN", "name": "STATE BANK OF INDIA"},
          {"symbol": "X1", "name": "ACME INDIA"}, {"symbol": "X2", "name": "ACME"}]  # fmt: skip
KNOWN = names(STOCKS, {"INFY": "Infosys Ltd."})
NSE = """<?xml version="1.0"?><rss><channel><item><title>Infosys Limited</title><link>https://nse.example/1.xml</link>
<description>Infosys Limited has informed the Exchange about Resignation of Auditor |SUBJECT: Change</description>
<pubDate>24-Dec-2026 15:51:15</pubDate></item></channel></rss>"""
PAPER = """<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>State Bank of India raises rates; Titan falls &amp; rises</title>
<link href="https://paper.example/a?b=1"/><updated>2026-12-24T10:00:00Z</updated><summary>&lt;b&gt;x&lt;/b&gt;</summary></entry></feed>"""


def test_an_exchange_feed():
    (n,) = assign(items(NSE.encode(), "nse.xml"), KNOWN)
    assert (
        n["symbol"] == "INFY"
        and n["title"] == "Infosys Limited has informed the Exchange about Resignation of Auditor"
    )
    assert n["published"] == "2026-12-24T15:51:15+05:30"


def test_a_newspaper_feed_uses_only_unmistakable_names():
    found = assign(items(PAPER.encode(), "paper"), KNOWN)
    assert [n["symbol"] for n in found] == ["SBIN"]  # "Titan" alone could be anything


def test_a_name_that_fits_two_stocks_is_not_used():
    assert simple("Acme Ltd") == "acme" and "acme" not in KNOWN


@pytest.mark.parametrize(
    "xml",
    [
        "not xml",
        '<!DOCTYPE x [<!ENTITY a "aaaa"><!ENTITY b "&a;&a;">]><rss>&b;</rss>',
        '<!DOCTYPE x [<!ENTITY f SYSTEM "file:///etc/passwd">]><rss>&f;</rss>',
        "<rss>" + " " * 5_000_001 + "</rss>",
    ],
)
def test_broken_and_hostile_files_are_refused(xml):
    with pytest.raises(FeedProblem):
        items(xml.encode(), "x")


def test_links_with_other_schemes_are_dropped():
    assert items(NSE.replace("https://nse.example/1.xml", "javascript:alert(1)").encode(), "x") == []


@pytest.mark.parametrize(
    "text", ["Thu, 24 Dec 2026 10:00:00 GMT", "2026-12-24T10:00:00", "24-Dec-2026 10:00:00"]
)
def test_dates_always_have_a_time_zone(text):
    assert when(text).tzinfo is not None


def test_only_https_addresses_are_read(tmp_path):
    (tmp_path / "feeds.txt").write_text(
        "# comment\nhttps://a.example/rss\nhttp://b.example/rss\nfile:///etc/passwd\n"
    )
    assert feeds(tmp_path / "feeds.txt") == ["https://a.example/rss"] and feeds(tmp_path / "none") == []
