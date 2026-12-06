"""Client for the Enfusion Workbench NET API.

Wire format (one fresh TCP connection per call):
  request:  int32 LE version=1 | str client id | str "JsonRPC" | str JSON payload
  response: str status ("Ok" on success) | str JSON payload
where every str is a 4-byte little-endian byte length followed by UTF-8 bytes.
The JSON payload names the endpoint in "APIFunc", e.g. {"APIFunc": "IsWorkbenchRunning"}.
"""

import asyncio
import json
import struct

PROTOCOL_VERSION = 1
CONTENT_TYPE = "JsonRPC"
CLIENT_ID = "RadioCheck"
MAX_RESPONSE_BYTES = 16 * 1024 * 1024

ENABLE_HINT = (
    "Start Arma Reforger Tools (Workbench) with your mod open, and make sure the NET API "
    "is turned on under File > Options > General > Net API."
)


class WorkbenchError(Exception):
    """Workbench could not be reached or rejected the call."""


def _pack_str(text: str) -> bytes:
    data = text.encode("utf-8")
    return struct.pack("<i", len(data)) + data


def _unpack_str(buf: bytes, offset: int) -> tuple[str, int]:
    if offset + 4 > len(buf):
        raise WorkbenchError("Workbench sent a truncated response.")
    (length,) = struct.unpack_from("<i", buf, offset)
    start, end = offset + 4, offset + 4 + length
    if length < 0 or end > len(buf):
        raise WorkbenchError("Workbench sent a truncated response.")
    return buf[start:end].decode("utf-8", errors="replace"), end


def encode_request(api_func: str, params: dict | None = None) -> bytes:
    payload = json.dumps({**(params or {}), "APIFunc": api_func})
    return (
        struct.pack("<i", PROTOCOL_VERSION)
        + _pack_str(CLIENT_ID)
        + _pack_str(CONTENT_TYPE)
        + _pack_str(payload)
    )


def decode_response(buf: bytes) -> dict:
    status, offset = _unpack_str(buf, 0)
    if status != "Ok":
        raise WorkbenchError(f"Workbench returned an error: {status}")
    if offset >= len(buf):
        return {}
    payload, _ = _unpack_str(buf, offset)
    return json.loads(payload) if payload else {}


class WorkbenchClient:
    def __init__(self, host: str = "127.0.0.1", port: int = 5775, timeout: float = 10.0):
        self.host = host
        self.port = port
        self.timeout = timeout

    async def call(self, api_func: str, params: dict | None = None) -> dict:
        """Send one request to Workbench and return its JSON reply."""
        request = encode_request(api_func, params)
        try:
            async with asyncio.timeout(self.timeout):
                reader, writer = await asyncio.open_connection(self.host, self.port)
                try:
                    writer.write(request)
                    await writer.drain()
                    writer.write_eof()  # Workbench answers once it has the whole request
                    response = b""
                    while chunk := await reader.read(65536):  # Workbench closes when done
                        response += chunk
                        if len(response) > MAX_RESPONSE_BYTES:
                            raise WorkbenchError(f"Workbench response to {api_func} is larger than 16 MB.")
                finally:
                    writer.close()
        except TimeoutError:
            raise WorkbenchError(
                f"Workbench at {self.host}:{self.port} did not answer within {self.timeout:.0f}s. {ENABLE_HINT}"
            ) from None
        except OSError as e:
            raise WorkbenchError(
                f"Can't reach Workbench at {self.host}:{self.port} ({e.strerror or e}). {ENABLE_HINT}"
            ) from None
        if not response:
            raise WorkbenchError(f"Workbench closed the connection without answering {api_func}.")
        return decode_response(response)
