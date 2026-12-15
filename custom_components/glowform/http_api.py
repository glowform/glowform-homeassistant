"""The app talks to the hub through Home Assistant's own web server and login: no extra port, nothing to
find on the network, and only people who can sign in to Home Assistant can use it."""

from __future__ import annotations

import json
from http import HTTPStatus
from typing import Any

from aiohttp import web

from homeassistant.components.http import KEY_HASS_USER, HomeAssistantView
from homeassistant.core import HomeAssistant

from .const import DOMAIN, MAX_SHOW_BYTES


def _hub(request: web.Request):
    hass: HomeAssistant = request.app["hass"]
    return hass.data.get(DOMAIN)


def _admin_only(request: web.Request) -> web.Response | None:
    """Saving or deleting a show makes Home Assistant talk to the addresses in it: admins only."""
    user = request.get(KEY_HASS_USER)
    if user is None or not user.is_admin:
        return web.json_response({"error": "Only a Home Assistant admin can change saved shows."},
                                 status=HTTPStatus.FORBIDDEN)
    return None


def _not_set_up() -> web.Response:
    return web.json_response({"error": "Glowform isn't set up. Add it under Settings → Devices & services."},
                             status=HTTPStatus.SERVICE_UNAVAILABLE)


async def _json_body(request: web.Request) -> dict[str, Any] | web.Response:
    if request.content_length and request.content_length > MAX_SHOW_BYTES:
        return web.json_response({"error": "show too large"}, status=HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
    raw = await request.read()
    if not raw:
        return {}
    try:
        body = json.loads(raw)
    except ValueError as exc:
        return web.json_response({"error": f"invalid json: {exc}"}, status=HTTPStatus.BAD_REQUEST)
    if not isinstance(body, dict):
        return web.json_response({"error": "expected a JSON object"}, status=HTTPStatus.BAD_REQUEST)
    return body


class StatusView(HomeAssistantView):
    url = "/api/glowform/status"
    name = "api:glowform:status"

    async def get(self, request: web.Request) -> web.Response:
        hub = _hub(request)
        if hub is None:
            return _not_set_up()
        return web.json_response(hub.status())


class ShowView(HomeAssistantView):
    """Save a show baked by the app (and play it, unless `"play": false`)."""

    url = "/api/glowform/show"
    name = "api:glowform:show"

    async def post(self, request: web.Request) -> web.Response:
        hub = _hub(request)
        if hub is None:
            return _not_set_up()
        if (refused := _admin_only(request)) is not None:
            return refused
        body = await _json_body(request)
        if isinstance(body, web.Response):
            return body
        try:
            await hub.save_show(body, play=bool(body.get("play", True)))
        except (ValueError, KeyError, TypeError) as exc:
            return web.json_response({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
        return web.json_response(hub.status())


class PlayView(HomeAssistantView):
    """Play the current show, or `{"show": "<id>"}`."""

    url = "/api/glowform/play"
    name = "api:glowform:play"

    async def post(self, request: web.Request) -> web.Response:
        hub = _hub(request)
        if hub is None:
            return _not_set_up()
        body = await _json_body(request)
        if isinstance(body, web.Response):
            return body
        try:
            await hub.play(body.get("show"))
        except (ValueError, KeyError, TypeError) as exc:
            return web.json_response({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
        return web.json_response(hub.status())


def _caller(request: web.Request, body: dict[str, Any]) -> str:
    """Who is stopping the show: what the caller says it is ("Glowform app", "Glowform panel"), else its
    browser or client name, with the Home Assistant user it signed in as."""
    source = str(body.get("from") or "").strip()[:40]
    if not source:
        agent = request.headers.get("User-Agent", "")
        source = "Glowform app" if "LumenMap" in agent or "Glowform" in agent else (agent.split(" ")[0][:40] or "Unknown")
    user = request.get(KEY_HASS_USER)
    return f"{source} ({user.name})" if user is not None and user.name else source


class StopView(HomeAssistantView):
    """Stop the show. The body may say why: `{"from": "Glowform app", "reason": "Scanning a light"}`."""

    url = "/api/glowform/stop"
    name = "api:glowform:stop"

    async def post(self, request: web.Request) -> web.Response:
        hub = _hub(request)
        if hub is None:
            return _not_set_up()
        body = await _json_body(request)
        if isinstance(body, web.Response):
            body = {}
        await hub.stop(by=_caller(request, body), reason=str(body.get("reason") or "").strip())
        return web.json_response(hub.status())


class DeleteShowView(HomeAssistantView):
    url = "/api/glowform/shows/{show_id}"
    name = "api:glowform:show_delete"

    async def delete(self, request: web.Request, show_id: str) -> web.Response:
        hub = _hub(request)
        if hub is None:
            return _not_set_up()
        if (refused := _admin_only(request)) is not None:
            return refused
        await hub.delete(show_id, by=_caller(request, {}))
        return web.json_response(hub.status())


def register_views(hass: HomeAssistant) -> None:
    for view in (StatusView, ShowView, PlayView, StopView, DeleteShowView):
        hass.http.register_view(view())
