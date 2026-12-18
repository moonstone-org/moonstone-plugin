"""Device registration behind the dashboard's host-wide authentication gate.

Hermes loads this file separately from the agent plugin. Resolve its *current* profile-scoped
observer on every request, so unload/reload cannot leave a stale delivery worker reachable.
"""

import asyncio
import importlib.util
import json
import logging
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request

router = APIRouter()
LOG = logging.getLogger("moonstone.notifications")


def observer():
    from hermes_cli.plugins import discover_plugins, get_plugin_manager
    discover_plugins()
    # Hermes has no public accessor for an agent plugin's instance. This private lookup is
    # checked against the pinned Hermes; never create a second worker with separate health.
    loaded = get_plugin_manager()._plugins.get("moonstone")
    service = getattr(getattr(loaded, "module", None), "_notifications", None)
    if not getattr(loaded, "enabled", False) or service is None or not service.active:
        raise HTTPException(503, "Restart Hermes to load the Moonstone notification observers")
    return service


async def body(request, what="registration", limit=64 * 1024):
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw) > limit:
            raise HTTPException(413, f"{what.capitalize()} too large")
    try:
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError()
        return value
    except (ValueError, TypeError, UnicodeError):
        raise HTTPException(400, f"Invalid {what}") from None


@router.get("/status")
async def status():
    service = await asyncio.to_thread(observer)
    return await asyncio.to_thread(service.status)


@router.post("/devices")
async def add(request: Request):
    service = await asyncio.to_thread(observer)
    value = await body(request, limit=service.max_registration)
    try:
        await asyncio.to_thread(service.devices.change, device=value)
        await asyncio.to_thread(service.activities.sync)
    except (ValueError, TypeError, KeyError):
        raise HTTPException(400, "Invalid registration") from None
    except OSError:
        raise HTTPException(503, "Device file unavailable") from None
    return {"ok": True}


@router.delete("/devices/{device_id}")
async def remove(device_id: str):
    service = await asyncio.to_thread(observer)
    found = next((d for d in await asyncio.to_thread(service.devices.all) if d["id"] == device_id), None)
    if found is not None:
        await asyncio.to_thread(service.devices.change, remove=found)
        await asyncio.to_thread(service.activities.sync)
    return {"removed": found is not None}


@router.post("/devices/{device_id}/test")
async def test(device_id: str, request: Request):
    value = await body(request)
    service = await asyncio.to_thread(observer)
    found = next((d for d in await asyncio.to_thread(service.devices.all) if d["id"] == device_id), None)
    if found is None:
        raise HTTPException(404, "Unknown device")
    alert = {"v": 2, "kind": "reply", "title": "Moonstone notifications",
             "body": "Sealed on your Hermes, opened on this device."}
    if isinstance(value.get("test"), str):
        alert["test"] = value["test"][:64]
    try:
        code = await asyncio.to_thread(service.delivery.send, found, alert)
    except Exception:
        LOG.warning("Moonstone push failed")  # Exception text can contain secrets.
        code = 0
    return {"status": code}


# ── Calls (calls.py) ────────────────────────────────────────────────────────────────────────────
# Each route runs in the requested profile's scope (`?profile=`), on the launch profile's dashboard
# or a sibling's plugin host, so the home and the sign-in are that profile's.

_calls_module = None


def calls():
    """Load the call record alongside the dashboard router."""
    global _calls_module
    if _calls_module is None:
        spec = importlib.util.spec_from_file_location("moonstone_dashboard_calls", Path(__file__).parent.parent / "calls.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _calls_module = module
    return _calls_module


def hermes_home():
    from hermes_constants import get_hermes_home
    return get_hermes_home()


@router.get("/calls/record")
async def calls_record(session: str = ""):
    try:
        return await asyncio.to_thread(calls().Records(hermes_home()).read, session)
    except ValueError:
        raise HTTPException(400, "Invalid call record request") from None
    except OSError:
        raise HTTPException(503, "Call record unavailable") from None


@router.post("/calls/record")
async def calls_file(request: Request):
    value = await body(request, "call record")
    try:
        added = await asyncio.to_thread(calls().Records(hermes_home()).add, value)
    except ValueError:
        raise HTTPException(400, "Invalid call record") from None
    except OSError:
        raise HTTPException(503, "Call record unavailable") from None
    return {"added": added}
