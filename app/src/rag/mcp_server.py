"""Stdio MCP server exposing read-only ``qap_search_docs``.

Run with ``python -m app.src.rag.mcp_server``. The tenant is fixed at
start-up by ``QAP_MCP_TENANT`` (default ``default``). No model call.
"""

from __future__ import annotations

import logging
from typing import Any

from mcp.server import MCPServer

from app.src.rag.schemas import SearchRequest
from app.src.rag.service import mcp_tenant_from_env, search_documents

logger = logging.getLogger(__name__)

# Resolved once at import/start-up so a host cannot switch tenants per call.
MCP_TENANT_ID = mcp_tenant_from_env()

mcp = MCPServer("qap-rag")


@mcp.tool(
    name="qap_search_docs",
    description=(
        "Search the QAP document library and return matching passages with "
        "citations. Read-only; does not call a language model."
    ),
)
def qap_search_docs(
    query: str,
    topK: int = 5,
    docTypes: list[str] | None = None,
) -> dict[str, Any]:
    """Search the tenant library. Inputs match the design's MCP tool contract."""
    # Reuse the HTTP search schema for bounds and docType validation.
    request = SearchRequest(query=query, topK=topK, docTypes=docTypes)
    payload = search_documents(
        request.query,
        tenant_id=MCP_TENANT_ID,
        top_k=request.topK,
        doc_types=request.docTypes,
    )
    results = []
    for item in payload["results"]:
        results.append(
            {
                "sourceName": item["sourceName"],
                "sourceVersion": item["sourceVersion"],
                "sectionId": item["sectionId"],
                "sectionTitle": item["sectionTitle"],
                "page": item["page"],
                "recordId": item["recordId"],
                "text": item["text"],
                "score": item["score"],
            }
        )
    logger.info(
        "MCP qap_search_docs tenant=%s hits=%s below_threshold=%s",
        MCP_TENANT_ID,
        len(results),
        payload["belowThreshold"],
    )
    return {
        "results": results,
        "bestScore": payload["bestScore"],
        "belowThreshold": payload["belowThreshold"],
        "tenantId": payload["tenantId"],
        "embedder": payload["embedder"],
    }


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    logger.info("Starting QAP RAG MCP server for tenant=%s", MCP_TENANT_ID)
    mcp.run()


if __name__ == "__main__":
    main()
