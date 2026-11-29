"""Track walkthrough overlays and connected display geometry for Android and Chrome."""
from aiohttp import ClientError, web

import android_access
import endpoint_access
from walkthrough import Walkthrough

ENDPOINT_SCOPE = '/endpoints/{endpoint_id}'
CHROME_TAB_SCOPE = ENDPOINT_SCOPE + '/browser/tabs/{tab_id}'


def endpoint_scope(endpoint_id, tab_id=None):
    if tab_id is None:
        return ENDPOINT_SCOPE.format(endpoint_id=endpoint_id)
    return CHROME_TAB_SCOPE.format(endpoint_id=endpoint_id, tab_id=tab_id)


class DisplayWalkthrough:
    def __init__(self):
        self.overlay = Walkthrough()
        self.displays = {}

    @property
    def geometry(self):
        return next(reversed(self.displays.values()), None)

    def observe(self, viewer, geometry):
        self.forget(viewer)
        self.displays[viewer] = geometry

    def forget(self, viewer):
        self.displays.pop(viewer, None)

    def move(self, x, y, geometry):
        width, height, rotation = geometry
        if min(width, height) <= 0:
            return
        x = max(0, min(1, x / max(1, width - 1)))
        y = max(0, min(1, y / max(1, height - 1)))
        if rotation:
            x, y = ((x, y), (y, 1 - x), (1 - x, 1 - y), (1 - y, x))[rotation % 4]
        self.overlay.move(round(x * 32767), round(y * 32767))


class EndpointWalkthroughs:
    def __init__(self, manager):
        self.manager = manager
        self.endpoints = {}

    def scope(self, endpoint_id, tab_id=None):
        displays = self.endpoints.setdefault(endpoint_id, {})
        if tab_id not in displays:
            displays[tab_id] = DisplayWalkthrough()
        return displays[tab_id]

    async def tabs(self, endpoint_id):
        displays = self.endpoints.get(endpoint_id, {})
        # A tab opened while Chrome answers this request belongs to a later snapshot.
        tracked = dict(displays)
        tabs = await endpoint_access.tabs(self.manager, endpoint_id)
        if not tracked:
            return tabs
        open_tabs = {item['id'] for item in tabs}
        for tab_id in tracked.keys() - open_tabs:
            if displays.get(tab_id) is tracked[tab_id]:
                displays.pop(tab_id).overlay.clear()
        return tabs

    def clear(self):
        for displays in self.endpoints.values():
            for track in displays.values():
                track.overlay.clear()
        self.endpoints.clear()

    async def resolve(self, endpoint_id, tab_id):
        try:
            self.manager.endpoint(endpoint_id, 'android' if tab_id is None else 'browser')
            if tab_id is not None:
                endpoint_access.tab_path(tab_id)
                tabs = await self.tabs(endpoint_id)
                if not any(tab['id'] == tab_id for tab in tabs):
                    raise ValueError('対象のChromeタブが閉じられました')
        except (ValueError, KeyError, OSError, ClientError, TimeoutError) as exc:
            raise web.HTTPNotFound(text=str(exc)) from exc
        return self.scope(endpoint_id, tab_id)

    async def events(self, request):
        track = await self.resolve(request.match_info['endpoint_id'], request.match_info.get('tab_id'))
        return await track.overlay.events(request)

    async def control(self, request):
        track = await self.resolve(request.match_info['endpoint_id'], request.match_info.get('tab_id'))
        if request.match_info['action'] == 'clear':
            track.overlay.clear()
            return web.json_response({'cleared': True})
        try:
            return web.json_response(track.overlay.show(await request.json()))
        except (KeyError, ValueError, TypeError) as exc:
            raise web.HTTPBadRequest(text=str(exc)) from exc

    async def move(self, request):
        # Only the host socket can call this route, after the guest accepted input.
        endpoint_id, tab_id = request.match_info['endpoint_id'], request.match_info.get('tab_id')
        track = self.scope(endpoint_id, tab_id)
        point = await request.json()
        geometry = track.geometry
        if geometry is None:
            geometry = await self.read_geometry(endpoint_id, tab_id)
        track.move(point['x'], point['y'], geometry)
        return web.json_response({'moved': True})

    async def read_geometry(self, endpoint_id, tab_id):
        if tab_id is not None:
            async with endpoint_access.devtools(self.manager, endpoint_id, tab_id) as browser:
                viewport = (await browser.call('Page.getLayoutMetrics', {}))['cssLayoutViewport']
                return viewport['clientWidth'], viewport['clientHeight'], 0
        async with android_access.connect(self.manager, endpoint_id) as device:
            picture = await device.screenshot()
            width, height = sorted((picture.format.width, picture.format.height))
            return width, height, picture.format.rotation.rotation
