"""Read the full four-field account list from a user-provided 91kami delivery link."""
import re
from urllib.parse import parse_qs, urlsplit


def delivery_page_url(value):
    """Accept either the direct .aspx link or the site's redirected detail URL."""
    if not isinstance(value, str) or len(value) > 2048:
        return None
    try:
        parts = urlsplit(value.strip())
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
    """Read all rows from the site's full-text view without using the clipboard."""
    page_url = delivery_page_url(url)
    if page_url is None:
        raise ValueError('请输入 91kami 的完整提货链接。')
    from playwright.sync_api import sync_playwright
    with sync_playwright() as playwright:
        browser = None
        context = None
        page = None
        attached = False
        try:
            if cdp_endpoint:
                try:
                    browser = playwright.chromium.connect_over_cdp(cdp_endpoint, timeout=5000)
                    context = browser.contexts[0]
                    attached = True
                except Exception:
                    browser = None
            if not attached:
                browser = playwright.chromium.launch(headless=False)
                context = browser.new_context()
            page = context.new_page()
            page.goto(page_url, wait_until='domcontentloaded', timeout=30000)
            page.get_by_role('button', name='查看文本', exact=True).click(timeout=20000)
            rows = page.locator('.content p.whitespace-pre-line')
            rows.first.wait_for(state='visible', timeout=20000)
            texts = [item.strip() for item in rows.all_text_contents() if item.strip()]
            if not texts or len(texts) > 5000:
                raise ValueError('链接中的邮箱数量不在 1–5,000 范围内。')
            return '\n'.join(texts)
        except ValueError:
            raise
        except Exception:
            # Browser errors may include the token URL or account contents.
            raise ValueError('无法读取提货链接，请检查链接是否有效并重试。') from None
        finally:
            if page is not None and not page.is_closed():
                try:
                    page.evaluate("history.replaceState(null, '', location.pathname)")
                except Exception:
                    pass
                page.close()
            if attached and context is not None:
                try:
                    session = context.new_cdp_session(context.pages[0])
                    session.send('Storage.clearDataForOrigin', {
                        'origin': 'https://mai.91kami.com', 'storageTypes': 'all'})
                    session.detach()
                    base_url = dashboard_url.split('#', 1)[0] if dashboard_url else None
                    dashboard = next((item for item in context.pages if base_url and item.url.startswith(base_url)), None)
                    if dashboard is not None:
                        dashboard.bring_to_front()
                except Exception:
                    pass
            elif browser is not None:
                browser.close()
