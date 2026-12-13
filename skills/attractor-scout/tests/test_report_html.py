"""Check the generated Scout report without requiring a browser."""

import json
from html.parser import HTMLParser

import pytest
from attractor_scout import render


class _ReportParser(HTMLParser):
    def __init__(self, document):
        super().__init__()
        self.tags = []
        self.script = ""
        self.in_script = False
        self.feed(document)
        self.close()

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))
        if tag == "script":
            self.in_script = True

    def handle_endtag(self, tag):
        if tag == "script":
            self.in_script = False

    def handle_data(self, data):
        if self.in_script:
            self.script += data


@pytest.mark.parametrize(
    "value",
    [
        "Review cycle",
        """Café 'A' & "B" — 世界 &quot;""",
        "<img> and <svg>",
        "</script><script>literal text</script>",
        "</ScRiPt>",
        "<!--<script></script>",
    ],
)
def test_report_round_trips_unit_text_and_links(value):
    unit = {
        "unit_id": value,
        "name": value,
        "gist": value,
        "verdict": "OPPORTUNITY(unproven)",
        "remediation": value,
        "n_sessions": 3,
        "n_members": 3,
        "leverage": 2.5,
        "score": 7.5,
    }
    ranked = {
        "opportunities": [unit],
        "honest_no": [],
        "summary": {"n_opportunities": 1, "n_honest_no": 0, "n_waste": 0},
    }
    report = _ReportParser(render.render_html(ranked, generated_at="2020-01-01T00:00:00+00:00"))

    links = [
        (tag, attrs["data-unit-id"])
        for tag, attrs in report.tags
        if "data-unit-id" in attrs
    ]
    assert links == [("div", value), ("tr", value)]
    assert any(attrs.get("id") == "modal-body" for _, attrs in report.tags)
    assert not any(key.startswith("on") for _, attrs in report.tags for key in attrs)
    assert not any(tag in {"img", "svg"} for tag, _ in report.tags)
    assert sum(tag == "script" for tag, _ in report.tags) == 1

    source = report.script.split("var DATA = ", 1)[1]
    data, end = json.JSONDecoder().raw_decode(source)
    assert "<" not in source[:end]
    assert ".innerHTML" not in source[end:]
    detail = data["units"][value]
    assert detail["name"] == detail["gist"] == detail["remediation"] == value