from io import BytesIO

from fpdf import FPDF
from fpdf.enums import XPos, YPos

from quak_search.parser import needs_js_render, parse_document


def test_parse_html_sections_tables_charts_and_dates() -> None:
    html = """
    <html lang="en">
      <head>
        <title>Acme Pricing 2026</title>
        <meta property="article:modified_time" content="2026-04-12T10:00:00Z" />
      </head>
      <body>
        <nav><a href="/home">Home</a><a href="/blog">Blog</a></nav>
        <main>
          <h1>Acme Pricing Overview</h1>
          <p>All plans include automated backups and TLS encryption by default.</p>
          <h2>Plan Comparison</h2>
          <table>
            <thead>
              <tr><th>Plan</th><th>Monthly Price</th><th>Requests</th></tr>
            </thead>
            <tbody>
              <tr><td>Starter</td><td>$0</td><td>100,000</td></tr>
              <tr><td>Pro</td><td>$25</td><td>10,000,000</td></tr>
            </tbody>
          </table>
          <figure class="chart">
            <figcaption>Latency by Region</figcaption>
            <svg><text>US-East 12ms</text><text>EU-West 24ms</text></svg>
          </figure>
        </main>
      </body>
    </html>
    """
    doc = parse_document(
        url="https://example.org/pricing",
        content_bytes=html.encode("utf-8"),
        content_type="text/html; charset=utf-8",
        query="Pro plan monthly price",
    )
    assert doc.date == "2026-04-12"
    kinds = {s.kind for s in doc.slices}
    assert "section" in kinds
    assert "table" in kinds
    assert "chart" in kinds

    table_slice = next(s for s in doc.slices if s.kind == "table")
    assert "| Plan | Monthly Price | Requests |" in table_slice.content
    assert "| Pro | $25 | 10,000,000 |" in table_slice.content
    assert table_slice.tokens > 0

    chart_slice = next(s for s in doc.slices if s.kind == "chart")
    assert "US-East 12ms" in chart_slice.content


def test_parse_html_detects_outdated_and_login_warnings() -> None:
    html = """
    <html><body>
      <div class="banner">Deprecated: This v1 documentation is archived and superseded by v3.</div>
      <p>Please sign in to continue reading the full thread.</p>
      <form action="/login"><input type="password" name="pw" /></form>
    </body></html>
    """
    doc = parse_document(
        url="https://example.org/v1/thread",
        content_bytes=html.encode("utf-8"),
        content_type="text/html",
        query="thread fix",
    )
    codes = {w.code for w in doc.warnings}
    assert "outdated" in codes
    assert "login_required" in codes


def test_needs_js_render_detects_empty_spa_shell() -> None:
    spa = '<html><body><div id="root"></div><script src="/app.js"></script><noscript>Enable JavaScript</noscript></body></html>'
    normal = "<html><body><main><h1>Title</h1><p>" + ("Word " * 80) + "</p></main></body></html>"
    assert needs_js_render(spa) is True
    assert needs_js_render(normal) is False


def test_parse_pdf_extracts_page_slices() -> None:
    pdf = FPDF()
    pdf.add_page()
    pdf.set_font("Helvetica", size=12)
    pdf.cell(0, 10, "Quarterly Balance Sheet", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.cell(0, 10, "Total current assets: 45,200 million", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf_bytes = bytes(pdf.output())

    doc = parse_document(
        url="https://example.org/report.pdf",
        content_bytes=pdf_bytes,
        content_type="application/pdf",
        query="total current assets",
    )
    assert len(doc.slices) >= 1
    assert any("45,200" in s.content for s in doc.slices)


def test_parse_html_ranks_numeric_match_above_generic_heading() -> None:
    html = """
    <html><body><main>
      <h2>To a Proxy</h2>
      <p>Clients talk to a proxy over HTTP.</p>
      <h2>Transformation Applied</h2>
      <p>Warning code 214 indicates a proxy transformed the response.</p>
    </main></body></html>
    """
    doc = parse_document(
        url="https://example.org/rfc",
        content_bytes=html.encode("utf-8"),
        content_type="text/html",
        query="proxy transformed 214",
    )
    assert doc.slices[0].title == "Transformation Applied"
