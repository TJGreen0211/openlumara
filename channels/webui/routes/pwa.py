"""
PWA routes: the generated service worker, manifest, icons and favicon.

The structure follows upstream channels/webui/routes/pwa.py at c1f5a135, but
the fork keeps its own asset version/asset list on the channel.
"""

import json
import os

import fastapi


def register(app, channel):
    @app.get('/sw.js')
    async def service_worker():
        sw_template_path = os.path.join(channel.path, 'sw.js')
        with open(sw_template_path) as f:
            sw_code = f.read()

        # fork: use the channel's precomputed content hash and precache list,
        # not upstream's mtime scan in generate_cache_version().
        version = channel._sw_version
        file_list = ',\n    '.join(f'"{f}"' for f in channel._sw_assets)
        sw_code = sw_code.replace('{{VERSION}}', version)
        sw_code = sw_code.replace('{{FILE_LIST}}', f'{file_list}\n')

        return fastapi.Response(
            content=sw_code,
            media_type='application/javascript',
            headers={
                'Cache-Control': 'no-cache, no-store, must-revalidate',
                'Pragma': 'no-cache',
                'Expires': '0',
            }
        )

    @app.get('/manifest.json')
    async def manifest():
        """Serve the PWA manifest."""
        with open(os.path.join(channel.path, "manifest.json")) as f:
            manifest_data = json.loads(f.read())
        return manifest_data

    @app.get('/icon-192.png')
    async def icon_192():
        """Serve the 192x192 icon for PWA."""
        return fastapi.responses.FileResponse(os.path.join(channel.path, "icon-192.png"))

    @app.get('/icon-512.png')
    async def icon_512():
        """Serve the 512x512 icon for PWA."""
        return fastapi.responses.FileResponse(os.path.join(channel.path, "icon-512.png"))

    @app.get('/favicon.ico')
    async def favicon():
        """Serve the favicon for the web interface."""
        return fastapi.responses.FileResponse(os.path.join(channel.path, "favicon.ico"))
