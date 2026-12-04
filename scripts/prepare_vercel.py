"""Build a Vercel site containing only the operator manual-registration UI."""

import argparse
import json
import shutil
from pathlib import Path
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parent.parent
SITE = ROOT / 'vercel-human'
ASSETS = ('manual.html', 'manual.js', 'manual.css', 'human.css')


def https_origin(value):
    parsed = urlsplit(value)
    if (parsed.scheme != 'https' or not parsed.netloc or parsed.path not in ('', '/')
            or parsed.query or parsed.fragment or parsed.username or parsed.password):
        raise ValueError('Tunnel 地址须为不带路径的完整 HTTPS 域名。')
    return value.rstrip('/')


def prepare(tunnel_origin):
    tunnel_origin = https_origin(tunnel_origin)
    public = SITE / 'public'
    if public.exists():
        shutil.rmtree(public)
    public.mkdir(parents=True, exist_ok=True)
    for asset in ASSETS:
        shutil.copy2(ROOT / 'web' / asset, public / asset)
    config = {
        '$schema': 'https://openapi.vercel.sh/vercel.json',
        'framework': None,
        'outputDirectory': 'public',
        'redirects': [
            {'source': '/', 'destination': '/manual', 'permanent': False},
            {'source': '/human', 'destination': '/manual', 'permanent': False},
            {'source': '/human/session/:id', 'destination': '/manual', 'permanent': False},
        ],
        'rewrites': [
            {'source': '/manual', 'destination': '/manual.html'},
            {'source': '/api/human/:path*',
             'destination': tunnel_origin + '/api/human/:path*'},
        ],
    }
    (SITE / 'vercel.json').write_text(json.dumps(config, ensure_ascii=False, indent=2) + '\n')
    (SITE / '.vercelignore').write_text('.env.local\n.vercel/\n.gitignore\n')
    return SITE


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tunnel-origin', required=True)
    args = parser.parse_args()
    print(prepare(args.tunnel_origin))
