"""Client for the socket mounted only into the current instance."""

from http.client import HTTPConnection, HTTPException
import json
import socket

from .core.errors import APIError


_SOCKET = "/run/unitag-instance-profile/profile.sock"


class ProfileConnection(HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(self.timeout)
        self.sock.connect(_SOCKET)


def execute(args):
    is_read = args.profile_action == "get"
    patch = {field: getattr(args, field) for field in ("friendlyName", "iconUrl", "description")
             if hasattr(args, field)}
    for field in args.clear if not is_read else ():
        if field in patch:
            raise APIError("INVALID_ARGUMENT", "Cannot set and clear the same profile field")
        patch[field] = None
    if not is_read and not patch:
        raise APIError("INVALID_ARGUMENT", "Provide at least one profile field")
    connection = ProfileConnection("localhost", timeout=5)
    try:
        connection.request("GET" if is_read else "PATCH", "/v1/instance-profile",
                           body=None if is_read else json.dumps(patch).encode(),
                           headers={} if is_read else {"Content-Type": "application/json"})
        reply = connection.getresponse()
        if reply.status == 400:
            raise APIError("INVALID_ARGUMENT", "Invalid profile fields")
        if reply.status != 200:
            raise APIError("NOT_READY", "Local profile service is unavailable")
        raw = reply.read(32769)
        if len(raw) > 32768:
            raise ValueError("The local profile exceeds the response limit")
        body = json.loads(raw)
        if not isinstance(body, dict) or body.get("ok") is not True or "result" not in body:
            raise ValueError("Invalid profile response")
        return body["result"]
    except (OSError, HTTPException, ValueError) as exc:
        raise APIError("NOT_READY", "Local profile socket is unavailable") from exc
    finally:
        connection.close()
