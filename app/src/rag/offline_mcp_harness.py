"""JSON stdin harness for offline MCP tool tests.

``app/tests`` must not import ``app.src.rag``. Tests drive this module with
``python -m app.src.rag.offline_mcp_harness``.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any


def _prepare_env(payload: dict[str, Any]) -> Path:
    work_root = Path(payload["work_root"])
    work_root.mkdir(parents=True, exist_ok=True)
    os.environ["QAP_RAG_OFFLINE"] = "1"
    os.environ["QAP_RAG_INDEX_ROOT"] = str(work_root.resolve())
    os.environ["QAP_MCP_TENANT"] = str(payload.get("tenant_id") or "default")
    return work_root


def _seed_petpal() -> None:
    from app.src.rag.schemas import DocumentIngestRequest
    from app.src.rag.service import ingest_document

    sample = (
        Path(__file__).resolve().parents[3]
        / "app"
        / "rag_samples"
        / "petpal"
        / "requirements.md"
    )
    text = sample.read_text(encoding="utf-8")
    ingest_document(
        DocumentIngestRequest(
            docId="petpal-requirements-v2",
            sourceName="PetPal Appointments: Requirements v2",
            sourceVersion="v2",
            sourceDate="2026-11-02",
            text=text,
            licenceClass="synthetic",
            docType="requirements",
        ),
        tenant_id="default",
    )


def _seed_reference_standin() -> None:
    from app.src.rag.service import seed_reference_standin

    seed_reference_standin(tenant_id="istqb-reference")


async def _list_and_call(payload: dict[str, Any]) -> dict[str, Any]:
    from mcp.client.client import Client

    from app.src.rag import mcp_server

    async with Client(mcp_server.mcp) as client:
        listed = await client.list_tools()
        tool_names = [tool.name for tool in listed.tools]
        call = await client.call_tool(
            "qap_search_docs",
            {
                "query": payload.get("query", "grooming cancellation window"),
                "topK": int(payload.get("topK", 5)),
            },
        )
    text_blocks = []
    for block in call.content or []:
        text = getattr(block, "text", None)
        if text:
            text_blocks.append(text)
    joined = "\n".join(text_blocks)
    try:
        body = json.loads(joined) if joined else {}
    except json.JSONDecodeError:
        body = {"raw": joined}
    direct = mcp_server.qap_search_docs(
        query=payload.get("query", "grooming cancellation window"),
        topK=int(payload.get("topK", 5)),
    )
    return {
        "tool_names": tool_names,
        "call_is_error": bool(getattr(call, "is_error", False)),
        "call_body": body,
        "direct": direct,
        "tenant_id": mcp_server.MCP_TENANT_ID,
    }


async def _list_and_suggest(payload: dict[str, Any]) -> dict[str, Any]:
    from mcp.client.client import Client

    from app.src.rag import mcp_server

    args: dict[str, Any] = {
        "targetType": payload.get(
            "targetType", "booking form with price bands and date limits"
        ),
        "maxSuggestions": int(payload.get("maxSuggestions", 3)),
    }
    if payload.get("details"):
        args["details"] = payload["details"]

    async with Client(mcp_server.mcp) as client:
        listed = await client.list_tools()
        tool_names = [tool.name for tool in listed.tools]
        call = await client.call_tool("qap_suggest_test_techniques", args)
    text_blocks = []
    for block in call.content or []:
        text = getattr(block, "text", None)
        if text:
            text_blocks.append(text)
    joined = "\n".join(text_blocks)
    try:
        body = json.loads(joined) if joined else {}
    except json.JSONDecodeError:
        body = {"raw": joined}
    direct = mcp_server.qap_suggest_test_techniques(**args)
    return {
        "tool_names": tool_names,
        "call_is_error": bool(getattr(call, "is_error", False)),
        "call_body": body,
        "direct": direct,
        "tenant_id": mcp_server.MCP_TENANT_ID,
    }


def mode_list_and_search(payload: dict[str, Any]) -> dict[str, Any]:
    _prepare_env(payload)
    _seed_petpal()
    return asyncio.run(_list_and_call(payload))


def mode_list_and_suggest(payload: dict[str, Any]) -> dict[str, Any]:
    # Technique suggestions require a reference tenant; default to istqb-reference.
    if not payload.get("tenant_id"):
        payload = {**payload, "tenant_id": "istqb-reference"}
    _prepare_env(payload)
    _seed_reference_standin()
    return asyncio.run(_list_and_suggest(payload))


def main() -> None:
    payload = json.load(sys.stdin)
    mode = payload.get("mode", "list_and_search")
    if mode == "list_and_search":
        result = mode_list_and_search(payload)
    elif mode == "list_and_suggest":
        result = mode_list_and_suggest(payload)
    else:
        raise SystemExit(f"Unknown mode: {mode}")
    json.dump(result, sys.stdout)
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
