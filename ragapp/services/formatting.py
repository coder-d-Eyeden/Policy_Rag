import re
from django.utils.html import escape, mark_safe


def _linkify_single_text(text, citation_data):
    """Escape text, then convert [n] markers into clickable links for
    citations present in citation_data."""
    escaped = escape(text)
    known_ids = {c["id"] for c in citation_data}

    def replace_marker(match):
        num = match.group(1)
        if num in known_ids:
            return f'<a href="#" class="citation-link" data-citation="{num}">[{num}]</a>'
        return f'[{num}]'

    return re.sub(r'\[(\d+)\]', replace_marker, escaped)


def format_answer_html(answer_text, citation_data):
    """
    Converts markdown-style bullets ('* claim' or '- claim') into a proper
    <ul><li> list, or falls back to paragraphs. Citation markers are linkified.
    """
    answer_text = answer_text.strip()

    # Match lines or points starting with * or -
    if re.search(r'(?:^|\s)[*\-•]\s+\S', answer_text):
        parts = re.split(r'(?:^|\s*)[*\-•]\s+', answer_text)
        parts = [p.strip() for p in parts if p.strip()]

        intro = ""
        claims = parts
        if len(parts) > 1 and parts[0].endswith(':'):
            intro = parts[0]
            claims = parts[1:]

        html_parts = []
        if intro:
            html_parts.append(f'<p>{_linkify_single_text(intro, citation_data)}</p>')

        list_items = "".join(
            f'<li>{_linkify_single_text(claim, citation_data)}</li>' for claim in claims
        )
        html_parts.append(f'<ul class="answer-list">{list_items}</ul>')

        return mark_safe("".join(html_parts))

    return mark_safe(f'<p>{_linkify_single_text(answer_text, citation_data)}</p>')
