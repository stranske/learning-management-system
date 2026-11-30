"""Test helper for persisting the KnowledgeNode rows that scope review-queue reads."""

from __future__ import annotations

from sqlalchemy.orm import Session

from lms.graphs.models import KnowledgeNode


def add_knowledge_nodes(session: Session, *node_ids: str, scope: str = "personal") -> None:
    """Persist any missing knowledge nodes so scoped queue joins can resolve them."""
    for node_id in dict.fromkeys(node_ids):
        if session.get(KnowledgeNode, node_id) is None:
            session.add(
                KnowledgeNode(
                    id=node_id,
                    title=f"Node {node_id}",
                    knowledge_type="conceptual",
                    ownership_scope=scope,
                    status="published",
                )
            )
    session.flush()
