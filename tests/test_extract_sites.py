"""Site extractors use saved HTML fixtures — no network."""

from pathlib import Path

from fast_parser.rss.extract import PageExtractor, looks_like_antibot

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "fulltext"


def _html(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def test_tass_css_and_json_ld():
    text = PageExtractor().extract(
        _html("tass_gagauzia.html"),
        "https://tass.ru/mezhdunarodnaya-panorama/28368699",
    )
    assert text is not None
    assert len(text) >= 500
    assert "Гагауз" in text or "Санду" in text or "Молдав" in text


def test_tass_next_data():
    text = PageExtractor().extract(_html("tass_next_data.html"), "https://tass.ru/ekonomika/1")
    assert text is not None
    assert len(text) >= 500
    assert "экономик" in text.casefold()


def test_tass_antibot_returns_none():
    html = _html("tass_antibot.html")
    assert looks_like_antibot(html)
    assert PageExtractor().extract(html, "https://tass.ru/x") is None


def test_ria_rg_interfax_kommersant():
    cases = [
        ("ria_sample.html", "https://ria.ru/20261130/x.html", 500),
        ("rg_sample.html", "https://rg.ru/2026/11/30/x.html", 500),
        ("interfax_sample.html", "https://www.interfax.ru/business/1", 500),
        ("kommersant_sample.html", "https://www.kommersant.ru/doc/1", 500),
    ]
    ext = PageExtractor()
    for name, url, minimum in cases:
        text = ext.extract(_html(name), url)
        assert text is not None, name
        assert len(text) >= minimum, f"{name}: {len(text or 0)}"
