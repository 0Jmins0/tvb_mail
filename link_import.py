"""Read account rows from supported user-provided delivery links."""
import json
import re
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen

from core import MAX_ACCOUNTS


def delivery_page_url(value):
    """Accept supported 91kami and weiruan delivery-page URLs."""
    if not isinstance(value, str) or len(value) > 2048:
        return None
    try:
        parts = urlsplit(value.strip())
        if (parts.scheme == 'https' and parts.netloc == 'weiruan.yyccx.me'
                and not parts.query and not parts.fragment
                and re.fullmatch(r'/[a-f0-9]{8}', parts.path)):
            return f'https://weiruan.yyccx.me{parts.path}'
        if parts.scheme != 'https' or parts.netloc != 'mai.91kami.com' or parts.query:
            return None
        direct = re.fullmatch(r'/cpd/([A-Za-z0-9_-]{16,256})\.aspx', parts.path)
        if direct and not parts.fragment:
            return f'https://mai.91kami.com/tq/index.html#/cpd/detail?token={direct.group(1)}'
        route, separator, query = parts.fragment.partition('?')
        params = parse_qs(query, keep_blank_values=True)
        token = params.get('token', [''])[0]
        if (parts.path in ('/tq/', '/tq/index.html') and separator and route == '/cpd/detail'
                and set(params) == {'token'} and len(params['token']) == 1
                and re.fullmatch(r'[A-Za-z0-9_-]{16,256}', token)):
            return f'https://mai.91kami.com/tq/index.html#/cpd/detail?token={token}'
    except ValueError:
        pass
    return None


def valid_delivery_link(value):
    return delivery_page_url(value) is not None


def fetch_delivery_text(url, cdp_endpoint=None, dashboard_url=None):
    """Read the allowed delivery format without starting Chromium."""
    page_url = delivery_page_url(url)
    if page_url is None:
        raise ValueError('请输入受支持的完整提货链接。')
    if urlsplit(page_url).hostname == 'weiruan.yyccx.me':
        try:
            request = Request(page_url, headers={'User-Agent': 'Mozilla/5.0'})
            with urlopen(request, timeout=20) as response:
                raw = response.read(30_000_001)
            if len(raw) > 30_000_000:
                raise ValueError
            html = raw.decode('utf-8')
            assignment = re.search(r'<script(?:\s[^>]*)?>\s*var\s+DATA\s*=\s*', html, re.I)
            if not assignment:
                raise ValueError
            rows, _ = json.JSONDecoder().raw_decode(html[assignment.end():])
            if (not isinstance(rows, list) or not 0 < len(rows) <= MAX_ACCOUNTS
                    or not all(isinstance(row, str) and row.strip() for row in rows)):
                raise ValueError
            return '\n'.join(row.strip() for row in rows)
        except Exception:
            raise ValueError('无法读取提货链接，请检查链接或稍后重试。') from None
    token = parse_qs(urlsplit(page_url).fragment.partition('?')[2])['token'][0]
    request = Request(
        'https://mai.91kami.com/api/Cpd/Detail',
        data=json.dumps({'token': token}).encode('utf-8'),
        headers={
            'Content-Type': 'application/json',
            'Origin': 'https://mai.91kami.com',
            'Referer': 'https://mai.91kami.com/tq/index.html',
        },
    )
    try:
        with urlopen(request, timeout=15) as response:
            raw = response.read(30_000_001)
        if len(raw) > 30_000_000:
            raise ValueError
        result = json.loads(raw)
        if result.get('IsSuccess') is not True:
            raise ValueError
        groups = json.loads(result['Data'])
        if not isinstance(groups, list):
            raise ValueError
        rows = []
        for group in groups:
            for item in group['CardPwdArr']:
                row = item['c']
                if not isinstance(row, str) or not row.strip():
                    raise ValueError
                rows.append(row.strip())
                if len(rows) > MAX_ACCOUNTS:
                    raise ValueError
        if not rows:
            raise ValueError
        return '\n'.join(rows)
    except Exception:
        # Third-party errors may include the token or account contents.
        raise ValueError('无法读取提货链接，请检查链接或稍后重试。') from None
