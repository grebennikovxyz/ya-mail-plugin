"""Run the probe against the actual local transports, with no user account."""

import json
import subprocess
import sys
from pathlib import Path


def test_probe_distinguishes_direct_requests_from_negotiated_protocol():
    script = Path(__file__).resolve().parents[1] / "scripts/check_mcp_protocol.py"
    result = subprocess.run(
        [sys.executable, str(script)], check=False, capture_output=True, timeout=90
    )
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(result.stdout)
    assert report["requested"] == "2026-07-28"
    for transport in ("stdio", "http"):
        checks = report[transport]
        for method in ("server/discover", "tools/list"):
            direct = checks[method]
            assert "error_code" in direct or direct.get("ok") is True
            if transport == "http":
                assert direct["http_status"] in (200, 400)
        legacy = checks["legacy"]
        assert legacy["protocolVersion"]
        assert legacy["tools"] > 0
        assert legacy["accounts"] == 0
    assert report["stdio"]["legacy"] == report["http"]["legacy"]


def test_modern_requests_declare_capabilities_and_omit_error_details():
    from scripts import check_mcp_protocol as probe

    request = probe.modern_request("server/discover")
    assert request["method"] == "server/discover"
    meta = request["params"]["_meta"]
    assert meta["io.modelcontextprotocol/protocolVersion"] == "2026-07-28"
    assert meta["io.modelcontextprotocol/clientCapabilities"] == {}
    assert meta["io.modelcontextprotocol/clientInfo"]["name"]
    error = {"code": -32602, "message": "private", "data": {"token": "private"}}
    assert probe.summarize({"error": error}) == {"error_code": -32602}
