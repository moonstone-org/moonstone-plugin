"""Device registration behind the dashboard's host-wide authentication gate.

Hermes loads this file separately from the agent plugin. Resolve its *current* profile-scoped
observer on every request, so unload/reload cannot leave a stale delivery worker reachable.
"""

import asyncio
from functools import lru_cache
import importlib.util
import json
import logging
from pathlib import Path
import sqlite3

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


async def body(request, what="registration", limit=64 * 1024, too_large=413):
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw) > limit:
            raise HTTPException(too_large, f"{what.capitalize()} too large")
    try:
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError()
        return value
    except (ValueError, TypeError, RecursionError):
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


@router.post("/people")
async def starters(request: Request):
    """Who started each of these chats (`people.starters`), which Hermes's own list leaves out."""
    service = await asyncio.to_thread(observer)
    value = await body(request, "question", limit=256 * 1024)
    try:
        return {"chats": await asyncio.to_thread(service.starters, value.get("sessions"))}
    except NotImplementedError:
        raise HTTPException(404, "This Hermes doesn't say who started a chat") from None
    except ValueError:
        raise HTTPException(400, "Invalid question") from None
    except Exception:
        LOG.warning("Moonstone could not read who started the chats")
        raise HTTPException(503, "Session store unavailable") from None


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

@lru_cache(maxsize=None)
def sibling(name):
    """The dashboard loads this router outside the agent plugin's package."""
    spec = importlib.util.spec_from_file_location("moonstone_dashboard_" + name, Path(__file__).parent.parent / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def hermes_home():
    from hermes_constants import get_hermes_home
    return get_hermes_home()


@router.get("/calls/record")
async def calls_record(session: str = ""):
    try:
        return await asyncio.to_thread(sibling("calls").Records(hermes_home()).read, session)
    except ValueError:
        raise HTTPException(400, "Invalid call record request") from None
    except OSError:
        raise HTTPException(503, "Call record unavailable") from None


@router.post("/calls/record")
async def calls_file(request: Request):
    value = await body(request, "call record")
    try:
        added = await asyncio.to_thread(sibling("calls").Records(hermes_home()).add, value)
    except ValueError:
        raise HTTPException(400, "Invalid call record") from None
    except OSError:
        raise HTTPException(503, "Call record unavailable") from None
    return {"added": added}


@router.post("/device-tools/{device_id}/pending")
async def pending(device_id: str, request: Request):
    from hermes_constants import profile_name_for_home
    value = await body(request, "device registration", limit=16384)
    home = hermes_home()
    store = sibling("device_writes").Store(home, profile_name_for_home(home) or "custom")
    try:
        return await asyncio.to_thread(store.pending, device_id, value)
    except ValueError:
        raise HTTPException(400, "Invalid device registration") from None
    except (OSError, sqlite3.Error):
        raise HTTPException(503, "Device store unavailable") from None


@router.post("/device-tools/{device_id}/begin/{request_id}")
async def begin(device_id: str, request_id: str):
    writes = sibling("device_writes")
    try:
        await asyncio.to_thread(writes.Store(hermes_home()).begin, device_id, request_id)
    except ValueError:
        raise HTTPException(400, "Invalid device request") from None
    except KeyError:
        raise HTTPException(404, "Unknown device request") from None
    except writes.Conflict:
        raise HTTPException(409, "Device request expired or cancelled") from None
    except (OSError, sqlite3.Error):
        raise HTTPException(503, "Device store unavailable") from None
    return {"ok": True}


@router.post("/device-tools/{device_id}/results/{request_id}")
async def complete(device_id: str, request_id: str, request: Request):
    value = await body(request, "device result", limit=256000, too_large=400)
    writes = sibling("device_writes")
    try:
        await asyncio.to_thread(writes.Store(hermes_home()).complete, device_id, request_id, value)
    except (ValueError, RecursionError):
        raise HTTPException(400, "Invalid device result") from None
    except KeyError:
        raise HTTPException(404, "Unknown device request") from None
    except writes.Conflict:
        raise HTTPException(409, "Device request expired, cancelled or under another lease") from None
    except (OSError, sqlite3.Error):
        raise HTTPException(503, "Device store unavailable") from None
    return {"ok": True}
