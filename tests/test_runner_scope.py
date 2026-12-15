import asyncio
import json
from uuid import uuid4

import pytest
from mcp.server.fastmcp.exceptions import ToolError
from ya_mail import accounts, remote


def test_rule_gateway_exposes_only_the_bound_rule(env):
    account, _ = env
    target = str(uuid4())
    app = remote.rule_server(account.email, target)
    names = {t.name for t in asyncio.run(app.list_tools())}
    assert names == {
        "routing_rule_status",
        "run_routing_rule",
        "acknowledge_routing_rule",
    }

    async def check():
        result = await app.call_tool(
            "routing_rule_status", {"account": account.email, "rule_id": target}
        )
        assert json.loads(result[0].text)["rules"] == []
        for name, args in (
            ("routing_rule_status", {"account": account.email}),
            (
                "routing_rule_status",
                {"account": "other@example.org", "rule_id": target},
            ),
            ("run_routing_rule", {"account": account.email, "rule_id": str(uuid4())}),
            (
                "run_routing_rule",
                {
                    "account": account.email,
                    "rule_id": target,
                    "receipt": "a",
                    "decisions": [{"uid": 1, "skip_calendar": True}],
                },
            ),
            (
                "acknowledge_routing_rule",
                {
                    "account": account.email,
                    "rule_id": target,
                    "receipt": "a",
                    "skip_missing_uids": [1],
                },
            ),
        ):
            with pytest.raises(ToolError, match="владельц"):
                await app.call_tool(name, args)

    asyncio.run(check())
    with pytest.raises(accounts.Problem):
        remote.rule_server(account.email, "")
